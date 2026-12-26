"""
Public API - no authentication required.
Serves tour listing and detail for the public website.
"""
import html as html_escape
import json
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models.cms import City, Country, Currency, Tour, TourCategory, TourSubcategory
from app.models.website_cms import CountryPage
from app.models.cancellations import RefundRule
from app.models.public_leads import ContactMessage, NewsletterSubscriber
from app.services.cms import _category, _city, _country, _subcategory, _tour
from app.services.website_cms import (
    get_public_destination_guide,
    list_active_country_pages_public,
    list_public_destination_guides,
)
from app.services.reviews import get_review_stats, list_tour_reviews
from app.services.settings import sanitize_public_contact_setting
from app.services.viator import build_generic_affiliate_url, is_configured as is_viator_configured, search_day_trips
from app.schemas.cms import slugify
from app.schemas.validation import normalize_e164_phone
from app.utils.ratelimit import check_rate_limit
from app.models.tours import (
    TourAccommodationExtra,
    TourCalendar,
    TourDatePrice,
    TourExtension,
    TourExclusion,
    TourGalleryImage,
    TourGroupDiscountTier,
    TourHighlight,
    TourInclusion,
    TourItinerary,
    TourOptionalActivity,
    TourOverview,
    TourPricing,
    TourSimilar,
    TourAvailabilityConfig,
)
from app.services.markup import effective_markup_percentage
from app.utils.money import apply_markup

router = APIRouter(tags=["Public"])

PAGE_SIZE = 12


def _public_bookable_slots(departure: TourCalendar, max_group_size: int | None) -> int:
    """Return total seats remaining on a departure.

    ``available_seats`` is the departure capacity. ``max_group_size`` limits
    one reservation and must not reduce the displayed departure capacity.
    """
    del max_group_size  # Kept in the signature for existing callers.
    return max(0, (departure.available_seats or 0) - (departure.booked_seats or 0))


class ContactMessageRequest(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    email: EmailStr
    phone: str = Field(default="", max_length=30)
    audience: str = Field(default="public", pattern="^(public|supplier|agent)$")
    enquiry_type: str = Field(default="General enquiry", max_length=50)
    subject: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=5000)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str):
        return normalize_e164_phone(value) or ""


class PublicPriceQuoteRequest(BaseModel):
    """The small, safe subset of a booking needed to price the public card."""
    travel_date: str = Field(min_length=10, max_length=32)
    adults: int = Field(ge=1, le=99)
    children: int = Field(default=0, ge=0, le=99)
    optional_activity_ids: list[int] = Field(default_factory=list)
    tour_extension_ids: list[int] = Field(default_factory=list)


@router.post("/contact")
def submit_contact_message(request: Request, data: ContactMessageRequest, db: Session = Depends(get_db)):
    check_rate_limit(request, "contact", max_calls=5, window_seconds=300)
    from app.models.settings import AppSetting
    from app.services.notification_delivery import dispatch_lifecycle_email

    message = ContactMessage(
        name=data.name,
        email=str(data.email),
        phone=data.phone or None,
        audience=data.audience,
        enquiry_type=data.enquiry_type,
        subject=data.subject,
        message=data.message,
    )
    db.add(message)
    db.flush()

    setting = db.query(AppSetting).filter(AppSetting.key == "support_email").first()
    support_email = sanitize_public_contact_setting("support_email", setting.value if setting else "")

    esc = html_escape.escape
    body = (
        f"<p><strong>New enquiry from the Tourvaa website contact form</strong></p>"
        f"<p><strong>Name:</strong> {esc(data.name)}</p>"
        f"<p><strong>Email:</strong> {esc(data.email)}</p>"
        f"<p><strong>Phone:</strong> {esc(data.phone) or '-'}</p>"
        f"<p><strong>Contact audience:</strong> {esc(data.audience.title())}</p>"
        f"<p><strong>Enquiry type:</strong> {esc(data.enquiry_type)}</p>"
        f"<p><strong>Subject:</strong> {esc(data.subject)}</p>"
        f"<p><strong>Message:</strong><br/>{esc(data.message).replace(chr(10), '<br/>')}</p>"
    )
    if support_email:
        dispatch_lifecycle_email(
            db, event="contact_enquiry", entity_type="contact_message", entity_id=message.id,
            recipient_type="tourvaa_support", recipient_email=support_email, template_key="contact_enquiry",
            values={"name": data.name, "email": str(data.email), "phone": data.phone or "-", "audience": data.audience,
                    "enquiry_type": data.enquiry_type, "subject": data.subject, "message": data.message},
            fallback_subject=f"New enquiry: {data.subject}", fallback_html=body,
        )
    db.commit()
    return {"status": "success", "message": "Your enquiry has been received."}


class NewsletterSubscribeRequest(BaseModel):
    email: EmailStr


@router.post("/newsletter/subscribe")
def subscribe_newsletter(request: Request, data: NewsletterSubscribeRequest, db: Session = Depends(get_db)):
    check_rate_limit(request, "newsletter-subscribe", max_calls=5, window_seconds=300)
    from app.models.settings import AppSetting
    from app.services.notification_delivery import dispatch_lifecycle_email

    email = str(data.email).strip().lower()
    existing = db.query(NewsletterSubscriber).filter(NewsletterSubscriber.email == email).first()
    if existing:
        if not existing.is_active:
            existing.is_active = True
        subscriber = existing
    else:
        subscriber = NewsletterSubscriber(email=email)
        db.add(subscriber)
    db.flush()

    setting = db.query(AppSetting).filter(AppSetting.key == "support_email").first()
    support_email = sanitize_public_contact_setting("support_email", setting.value if setting else "")

    esc = html_escape.escape
    body = f"<p><strong>New newsletter signup from the Tourvaa website</strong></p><p><strong>Email:</strong> {esc(email)}</p>"
    if support_email:
        dispatch_lifecycle_email(
            db, event="newsletter_signup", entity_type="newsletter_subscriber", entity_id=subscriber.id,
            recipient_type="tourvaa_support", recipient_email=support_email, template_key="newsletter_signup",
            values={"email": email}, fallback_subject="New newsletter signup", fallback_html=body,
            event_version=str(subscriber.created_at or subscriber.id),
        )
    db.commit()
    return {"status": "success", "message": "You're subscribed! Watch your inbox for travel inspiration."}


def _safe_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _ser_overview(o: TourOverview):
    return {
        "duration_text": o.duration_text,
        "start_location": o.start_location,
        "end_location": o.end_location,
        "group_size": o.group_size,
        "tour_type": o.tour_type,
        "vehicle_style": o.vehicle_style or "",
        "guide_style": o.guide_style or "",
        "physical_rating": o.physical_rating,
        "why_choose_this_tour": o.why_choose_this_tour,
        "ideal_for": o.ideal_for,
        "best_season": o.best_season,
        "tour_pace": o.tour_pace,
        "transportation_summary": o.transportation_summary,
        "accommodation_summary": o.accommodation_summary,
        "meal_summary": o.meal_summary,
    }


def _advertised_discount_percent(supplier_pct: float, tourvaa_pct: float) -> float:
    """Show the Tourvaa promotion when present, otherwise supplier offer."""
    pct = tourvaa_pct if tourvaa_pct else supplier_pct
    return round(max(0.0, min(100.0, float(pct or 0))), 2)


def _active_discount_map(db: Session, tours: list[Tour], effective_at: datetime | None = None) -> dict[int, dict]:
    """Best active discount stack for public display.

    Fixed-amount discounts depend on the eventual booking subtotal, so the
    public tour list cannot truthfully turn them into a per-person price or
    percentage. Those offers are flagged for a generic callout and applied
    against the actual booking quote.
    """
    from app.services.discounts import find_active_discount_stack
    best: dict[int, dict] = {}
    for tour in tours:
        stack = find_active_discount_stack(db, tour, effective_at=effective_at)
        supplier_row, tourvaa_row = stack["supplier"], stack["tourvaa"]
        if not supplier_row and not tourvaa_row:
            continue
        base_price = float(tour.price_start_per_person or 0)
        if base_price <= 0:
            continue
        has_fixed_discount = any(
            row is not None and row.discount_type != "percentage"
            for row in (supplier_row, tourvaa_row)
        )
        supplier_pct = float(supplier_row.discount_value) if supplier_row and supplier_row.discount_type == "percentage" else 0
        tourvaa_pct = float(tourvaa_row.discount_value) if tourvaa_row and tourvaa_row.discount_type == "percentage" else 0
        if has_fixed_discount:
            best[tour.id] = {
                "has_fixed_discount": True,
                "discount_percentage": None,
                "supplier_discount_percentage": None,
                "tourvaa_discount_percentage": None,
                "supplier_discount_name": supplier_row.discount_name if supplier_row else None,
                "tourvaa_discount_name": tourvaa_row.discount_name if tourvaa_row else None,
                "storefront_original_price_per_person": None,
                "supplier_discounted_price_per_person": None,
                "original_price_per_person": None,
                "discounted_price_per_person": None,
            }
            continue
        display_pct = _advertised_discount_percent(supplier_pct, tourvaa_pct)
        if display_pct <= 0:
            continue
        best[tour.id] = {
            "has_fixed_discount": False,
            "discount_percentage": display_pct,
            "supplier_discount_percentage": supplier_pct or None,
            "tourvaa_discount_percentage": tourvaa_pct or None,
            "supplier_discount_name": supplier_row.discount_name if supplier_row else None,
            "tourvaa_discount_name": tourvaa_row.discount_name if tourvaa_row else None,
            # Supplier savings reduce the original storefront base before
            # markup (equivalent percentage on storefront); Tourvaa's offer
            # then applies to that intermediate price.
            "storefront_original_price_per_person": base_price,
            "supplier_discounted_price_per_person": round(base_price * (1 - supplier_pct / 100), 2),
            "original_price_per_person": round(base_price * (1 - supplier_pct / 100), 2),
            "discounted_price_per_person": round(base_price * (1 - supplier_pct / 100) * (1 - tourvaa_pct / 100), 2),
        }
    return best


def _public_pricing_rows(
    pricing: list[TourPricing],
    tiers: list[TourGroupDiscountTier],
    discount_info: dict | None = None,
    discount_percentage: float = 0.0,
    *,
    db: Session | None = None,
    date_override: TourDatePrice | None = None,
    max_group_size: int | None = None,
) -> list[dict]:
    """A tour can have several independently-priced pax-range TourPricing
    slabs (see services.tours._apply_pricing_computation) -- when it does,
    each slab already IS a row of the public price ladder, so this just
    emits one row per active slab using its own storefront price (what
    _price_booking actually charges for a booking in that range).

    A tour left with exactly one slab instead uses that single price as a
    base and expands it via TourGroupDiscountTier, unchanged from before -
    tiers are a simpler alternative to adding more slabs, not a second
    layer on top of them, so they're only consulted when there's just the
    one slab."""
    if not pricing:
        return []

    def _storefront(slab: TourPricing) -> tuple[float, float]:
        # Customer price = supplier price + Tourvaa markup (slab > tour >
        # default), stored on the slab by services/markup.apply_storefront --
        # exactly what _price_booking charges. Never the raw adult_price/
        # child_price: those are the supplier's prices.
        # A departure-specific rate replaces the supplier rate, then receives
        # the same slab markup as checkout. Without this branch the public
        # selector showed the default slab price until the customer reached
        # checkout, even though the admin had set a price for that date.
        if db is not None:
            from app.services.markup import storefront_price
            supplier_adult = date_override.adult_price if date_override is not None else slab.adult_price
            supplier_child = date_override.child_price if date_override is not None else slab.child_price
            adult = storefront_price(db, slab, supplier_adult)
            child = storefront_price(db, slab, supplier_child)
        else:
            adult = slab.storefront_adult_price if slab.storefront_adult_price is not None else slab.adult_price
            child = slab.storefront_child_price if slab.storefront_child_price is not None else (slab.child_price or 0)
        return float(adult), float(child)

    if len(pricing) > 1:
        rows = []
        for slab in pricing:
            adult, child = _storefront(slab)
            rows.append({
                "persons_from": slab.passenger_from,
                "persons_to": slab.passenger_to,
                "price_per_person": adult,
                "child_price_per_person": child,
                "currency": slab.currency,
            })
    else:
        base = pricing[0]
        base_adult, base_child = _storefront(base)
        rows = []
        solo_upper = (tiers[0].min_pax - 1) if tiers else base.passenger_to
        rows.append({"persons_from": base.passenger_from, "persons_to": solo_upper, "price_per_person": base_adult, "child_price_per_person": base_child, "currency": base.currency})
        for tier in tiers:
            if tier.discount_type == "percentage":
                price = base_adult * (1 - float(tier.discount_value) / 100)
                child_price = base_child * (1 - float(tier.discount_value) / 100)
            else:
                price = base_adult - float(tier.discount_value)
                child_price = base_child - float(tier.discount_value)
            rows.append({
                "persons_from": tier.min_pax, "persons_to": tier.max_pax,
                "price_per_person": round(max(0.0, price), 2),
                "child_price_per_person": round(max(0.0, child_price), 2),
                "currency": base.currency,
            })

    # Supplier discount is applied to the marked-up storefront equivalent;
    # Tourvaa's promotional discount is then applied to that intermediate.
    if (discount_info or {}).get("has_fixed_discount"):
        del max_group_size
        return rows

    supplier_pct = float((discount_info or {}).get("supplier_discount_percentage") or 0)
    if discount_info is not None and "tourvaa_discount_percentage" in discount_info:
        tourvaa_pct = float(discount_info.get("tourvaa_discount_percentage") or 0)
    else:
        tourvaa_pct = float(discount_percentage or 0)
    if supplier_pct or tourvaa_pct:
        for row in rows:
            raw_adult = row["price_per_person"]
            raw_child = row["child_price_per_person"]
            # Preserve each stage so a client never has to reverse-engineer
            # a percentage (which can lose cents with fixed-value offers).
            row["storefront_original_price_per_person"] = round(raw_adult, 2)
            row["storefront_original_child_price_per_person"] = round(raw_child, 2)
            supplier_adult = max(0.0, raw_adult * (1 - supplier_pct / 100))
            supplier_child = max(0.0, raw_child * (1 - supplier_pct / 100))
            row["supplier_discounted_price_per_person"] = round(supplier_adult, 2)
            row["supplier_discounted_child_price_per_person"] = round(supplier_child, 2)
            row["original_price_per_person"] = round(supplier_adult, 2)
            row["original_child_price_per_person"] = round(supplier_child, 2)
            row["price_per_person"] = round(max(0.0, supplier_adult * (1 - tourvaa_pct / 100)), 2)
            row["child_price_per_person"] = round(max(0.0, supplier_child * (1 - tourvaa_pct / 100)), 2)
    # ``max_group_size`` is a vehicle/allocation grouping. Do not hide price
    # tiers above it: a customer or agent may reserve the departure's full
    # remaining calendar capacity and operations can allocate multiple
    # vehicles.
    del max_group_size
    return rows


def _public_tour(item: Tour, departures: list[TourCalendar] | None = None, review_stats: dict[int, dict] | None = None, overview: TourOverview | None = None, discount_map: dict[int, dict] | None = None):
    country_name = item.country.country_name if item.country else ""
    country_slug = slugify(country_name or "worldwide")
    stats = (review_stats or {}).get(item.id)
    discount_info = (discount_map or {}).get(item.id)
    return {
        "id": item.id,
        "tour_code": item.tour_code,
        "supplier_name": item.supplier.supplier_name if item.supplier else "",
        "title": item.title,
        "slug": item.slug,
        "subtitle": item.subtitle,
        "price_start_per_person": item.price_start_per_person,
        "currency": item.currency,
        "discount_percentage": discount_info["discount_percentage"] if discount_info else None,
        "has_fixed_discount": bool(discount_info and discount_info.get("has_fixed_discount")),
        "supplier_discount_percentage": discount_info["supplier_discount_percentage"] if discount_info else None,
        "tourvaa_discount_percentage": discount_info["tourvaa_discount_percentage"] if discount_info else None,
        "supplier_discount_name": discount_info.get("supplier_discount_name") if discount_info else None,
        "tourvaa_discount_name": discount_info.get("tourvaa_discount_name") if discount_info else None,
        "storefront_original_price_per_person": discount_info.get("storefront_original_price_per_person") if discount_info else None,
        "supplier_discounted_price_per_person": discount_info.get("supplier_discounted_price_per_person") if discount_info else None,
        "original_price_per_person": discount_info["original_price_per_person"] if discount_info else None,
        "discounted_price_per_person": discount_info["discounted_price_per_person"] if discount_info else None,
        "country_name": country_name,
        "country_slug": country_slug,
        "country_flag": item.country.flag_emoji if item.country else "",
        "city_name": item.city.city_name if item.city else "",
        "category_name": item.category.category_name if item.category else "",
        "number_of_days": item.number_of_days,
        "number_of_hours": item.number_of_hours,
        "short_description": item.short_description,
        "banner_image": item.banner_image,
        "status": item.status,
        "canonical_path": f"/tours/{country_slug}/{item.slug}",
        "departures": [
            {
                "id": departure.id,
                "date": str(departure.tour_date.date()),
                "slots": _public_bookable_slots(departure, item.max_group_size),
                "status": departure.status,
            }
            for departure in (departures or [])
        ],
        "rating_average": stats["average"] if stats else None,
        "rating_count": stats["count"] if stats else 0,
        "start_location": overview.start_location if overview and overview.start_location else None,
        "end_location": overview.end_location if overview and overview.end_location else None,
        "group_size": overview.group_size if overview and overview.group_size else None,
        # Per-tour specs the listing cards show; without these the cards fall
        # back to invented values rather than the tour's real limits.
        "suitable_age_range": item.suitable_age_range or None,
        "max_group_size": item.max_group_size,
    }


@router.get("/tours")
def public_tours(
    db: Session = Depends(get_db),
    search: str = Query(default=""),
    country: str = Query(default=""),
    city: str = Query(default=""),
    destination: str = Query(default=""),
    min_rating: float | None = Query(default=None, ge=0, le=5),
    category: str = Query(default=""),
    subcategory: str = Query(default=""),
    min_days: str = Query(default=""),
    max_days: str = Query(default=""),
    min_price: str = Query(default=""),
    max_price: str = Query(default=""),
    departure_month: str = Query(default="", pattern=r"^$|^\d{4}-\d{2}$"),
    party_size: int | None = Query(default=None, ge=1, le=99),
    available_only: bool = Query(default=False),
    sort: str = Query(default="newest", pattern="^(newest|price_asc|price_desc|duration_asc)$"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=PAGE_SIZE, ge=1, le=100),
):
    query = db.query(Tour).filter(Tour.status == "published")
    if search:
        term = search.strip()
        if term:
            pat = f"%{term}%"
            itinerary_tour_ids = db.query(TourItinerary.tour_id).filter(
                or_(
                    TourItinerary.day_title.ilike(pat),
                    TourItinerary.location_name.ilike(pat),
                    TourItinerary.short_description.ilike(pat),
                    TourItinerary.long_description.ilike(pat),
                    TourItinerary.activities.ilike(pat),
                    TourItinerary.optional_activities.ilike(pat),
                )
            )
            query = query.filter(
                or_(
                    Tour.title.ilike(pat),
                    Tour.tour_code.ilike(pat),
                    Tour.slug.ilike(pat),
                    Tour.short_description.ilike(pat),
                    Tour.long_description.ilike(pat),
                    Tour.start_location.ilike(pat),
                    Tour.finish_location.ilike(pat),
                    Tour.country.has(Country.country_name.ilike(pat)),
                    Tour.city.has(City.city_name.ilike(pat)),
                    Tour.category.has(TourCategory.category_name.ilike(pat)),
                    Tour.id.in_(itinerary_tour_ids),
                )
            )
    if country:
        c = db.query(Country).filter(Country.country_name.ilike(country)).first()
        if not c:
            c = next((item for item in db.query(Country).all() if slugify(item.country_name) == slugify(country)), None)
        if c:
            query = query.filter(Tour.country_id == c.id)
        else:
            query = query.filter(Tour.id == -1)
    if city:
        ci = db.query(City).filter(City.city_name.ilike(city)).first()
        if ci:
            query = query.filter(Tour.city_id == ci.id)
    if destination:
        term = destination.strip()
        if term:
            pat = f"%{term}%"
            query = query.filter(or_(
                Tour.country.has(Country.country_name.ilike(pat)),
                Tour.city.has(City.city_name.ilike(pat)),
                Tour.start_location.ilike(pat),
                Tour.finish_location.ilike(pat),
            ))
    if min_rating is not None:
        from app.models.reviews import TourReview
        rated_tours = (
            db.query(TourReview.tour_id)
            .group_by(TourReview.tour_id)
            .having(func.avg(TourReview.rating) >= min_rating)
        )
        query = query.filter(Tour.id.in_(rated_tours))
    if category:
        cat = db.query(TourCategory).filter(
            or_(TourCategory.slug == category, TourCategory.category_name.ilike(category))
        ).first()
        if cat:
            query = query.filter(Tour.category_id == cat.id)
        else:
            query = query.filter(Tour.id == -1)
    if subcategory:
        sub = db.query(TourSubcategory).filter(
            or_(TourSubcategory.slug == subcategory, TourSubcategory.subcategory_name.ilike(subcategory))
        ).first()
        if sub:
            from app.models.cms import TourSubcategoryMap
            tour_ids = [m.tour_id for m in db.query(TourSubcategoryMap).filter(TourSubcategoryMap.subcategory_id == sub.id).all()]
            query = query.filter(Tour.id.in_(tour_ids))
        else:
            query = query.filter(Tour.id == -1)
    if min_days:
        try:
            query = query.filter(Tour.number_of_days >= int(min_days))
        except ValueError:
            raise HTTPException(status_code=400, detail="min_days must be a number")
    if max_days:
        try:
            query = query.filter(Tour.number_of_days <= int(max_days))
        except ValueError:
            raise HTTPException(status_code=400, detail="max_days must be a number")
    if min_price:
        try:
            query = query.filter(Tour.price_start_per_person >= float(min_price))
        except ValueError:
            raise HTTPException(status_code=400, detail="min_price must be a number")
    if max_price:
        try:
            query = query.filter(Tour.price_start_per_person <= float(max_price))
        except ValueError:
            raise HTTPException(status_code=400, detail="max_price must be a number")

    calendar_query = db.query(TourCalendar.tour_id).filter(
        TourCalendar.status == "available",
        TourCalendar.available_seats > TourCalendar.booked_seats,
        TourCalendar.tour_date >= datetime.now(timezone.utc),
    )
    if party_size is not None:
        calendar_query = calendar_query.filter(
            TourCalendar.available_seats - TourCalendar.booked_seats >= party_size
        )
    if departure_month:
        month_start = datetime.strptime(f"{departure_month}-01", "%Y-%m-%d").replace(tzinfo=timezone.utc)
        next_month = datetime(month_start.year + (month_start.month == 12), (month_start.month % 12) + 1, 1, tzinfo=timezone.utc)
        calendar_query = calendar_query.filter(TourCalendar.tour_date >= month_start, TourCalendar.tour_date < next_month)
        query = query.filter(Tour.id.in_(calendar_query))
    elif available_only:
        query = query.filter(Tour.id.in_(calendar_query))

    total = query.count()
    if sort == "price_asc":
        query = query.order_by(Tour.price_start_per_person.asc(), Tour.id.desc())
    elif sort == "price_desc":
        query = query.order_by(Tour.price_start_per_person.desc(), Tour.id.desc())
    elif sort == "duration_asc":
        query = query.order_by(Tour.number_of_days.asc(), Tour.id.desc())
    else:
        query = query.order_by(Tour.id.desc())
    tours = query.offset((page - 1) * limit).limit(limit).all()
    tour_ids = [tour.id for tour in tours]
    departure_map: dict[int, list[TourCalendar]] = {tour_id: [] for tour_id in tour_ids}
    if tour_ids:
        advance_days_by_tour = {
            row.tour_id: max(0, row.min_advance_booking_days or 0)
            for row in db.query(TourAvailabilityConfig).filter(TourAvailabilityConfig.tour_id.in_(tour_ids)).all()
        }
        upcoming = db.query(TourCalendar).filter(
            TourCalendar.tour_id.in_(tour_ids),
            TourCalendar.status == "available",
            TourCalendar.available_seats > TourCalendar.booked_seats,
            TourCalendar.tour_date >= datetime.now(timezone.utc),
        )
        if party_size is not None:
            upcoming = upcoming.filter(
                TourCalendar.available_seats - TourCalendar.booked_seats >= party_size
            )
        if departure_month:
            upcoming = upcoming.filter(
                TourCalendar.tour_date >= month_start,
                TourCalendar.tour_date < next_month,
            )
        upcoming = upcoming.order_by(TourCalendar.tour_date.asc()).all()
        for departure in upcoming:
            # Listing-card dates must match the same advance-booking rule
            # enforced when the reservation is created. Otherwise country and
            # search results advertise departures agents/customers cannot book.
            earliest_bookable = date.today() + timedelta(days=advance_days_by_tour.get(departure.tour_id, 0))
            if departure.tour_date and departure.tour_date.date() < earliest_bookable:
                continue
            # One extra date tells a month-filtered card whether +More is needed.
            if len(departure_map[departure.tour_id]) < (4 if departure_month else 3):
                departure_map[departure.tour_id].append(departure)
    review_stats = get_review_stats(db, tour_ids)
    overview_map = {o.tour_id: o for o in db.query(TourOverview).filter(TourOverview.tour_id.in_(tour_ids))} if tour_ids else {}
    discount_map = _active_discount_map(db, tours)
    return {
        "status": "success",
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": max(1, (total + limit - 1) // limit),
        "items": [_public_tour(t, departure_map.get(t.id), review_stats, overview_map.get(t.id), discount_map) for t in tours],
        "filters_applied": {
            "search": search,
            "country": country,
            "city": city,
            "destination": destination,
            "min_rating": min_rating,
            "category": category,
            "subcategory": subcategory,
            "min_days": min_days,
            "max_days": max_days,
            "min_price": min_price,
            "max_price": max_price,
            "departure_month": departure_month,
            "party_size": party_size,
            "available_only": available_only,
            "sort": sort,
        },
    }


@router.get("/tours/featured")
def featured_tours(db: Session = Depends(get_db), limit: int = Query(default=6, le=20)):
    # Tours an admin actually marked Featured come first; if there aren't
    # enough of those yet, fill the rest with the most recently published
    # tours so this section (and the homepage sections built from it)
    # isn't empty before any admin has used the Featured toggle.
    featured = (
        db.query(Tour)
        .filter(Tour.status == "published", Tour.featured == True)  # noqa: E712
        .order_by(Tour.id.desc())
        .limit(limit)
        .all()
    )
    tours = featured
    if len(tours) < limit:
        exclude_ids = [t.id for t in tours]
        fallback_query = db.query(Tour).filter(Tour.status == "published")
        if exclude_ids:
            fallback_query = fallback_query.filter(Tour.id.notin_(exclude_ids))
        tours = tours + fallback_query.order_by(Tour.id.desc()).limit(limit - len(tours)).all()
    tour_ids = [t.id for t in tours]
    review_stats = get_review_stats(db, tour_ids)
    overview_map = {o.tour_id: o for o in db.query(TourOverview).filter(TourOverview.tour_id.in_(tour_ids))} if tour_ids else {}
    discount_map = _active_discount_map(db, tours)
    return {"status": "success", "items": [_public_tour(t, review_stats=review_stats, overview=overview_map.get(t.id), discount_map=discount_map) for t in tours]}


@router.get("/tours/{tour_id}/deposit-options")
def public_tour_deposit_options(tour_id: int, travel_date: str = Query(...), db: Session = Depends(get_db)):
    """Whether 'pay a deposit now, balance later' can be offered for this
    tour/travel date, for both the customer (Secure with a Deposit) and
    agent (Reserve Now) booking flows - checked before booking creation so
    the checkout page can show/hide the option rather than let the customer
    pick it and then get rejected at booking-creation time (booking creation
    itself still enforces this same rule server-side as the source of truth,
    see services.bookings.create_booking)."""
    from app.services.tour_availability import agent_reserve_eligibility, customer_deposit_eligibility

    tour = db.query(Tour).filter(Tour.id == tour_id, Tour.status == "published").first()
    if not tour:
        raise HTTPException(status_code=404, detail="Tour not found")
    try:
        parsed_date = datetime.fromisoformat(travel_date).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="travel_date must be an ISO date (YYYY-MM-DD)")

    return {
        "status": "success",
        "data": {
            "customer": customer_deposit_eligibility(db, tour_id, parsed_date),
            "agent": agent_reserve_eligibility(db, tour_id, parsed_date),
        },
    }


@router.post("/tours/{tour_id}/price-quote")
def public_tour_price_quote(
    tour_id: int,
    payload: PublicPriceQuoteRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Server-authoritative total for the public date/traveller selector.

    This deliberately calls the checkout calculator rather than duplicating
    pricing rules in the browser. It keeps date overrides, fixed discounts,
    group tiers, taxes, service fees, and gateway fees in lockstep with the
    amount that will be charged later.
    """
    check_rate_limit(request, "public-price-quote", max_calls=180, window_seconds=60)
    tour = db.query(Tour).filter(Tour.id == tour_id, Tour.status == "published").first()
    if not tour:
        raise HTTPException(status_code=404, detail="Tour not found")
    try:
        travel_date = datetime.fromisoformat(payload.travel_date).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="travel_date must be an ISO date (YYYY-MM-DD)")
    calendar = (
        db.query(TourCalendar)
        .filter(TourCalendar.tour_id == tour_id, func.date(TourCalendar.tour_date) == travel_date)
        .first()
    )
    if not calendar:
        raise HTTPException(status_code=400, detail="Selected tour date is unavailable")

    from app.schemas.bookings import BookingAddonPayload, BookingCreate
    from app.services.bookings import calculate_booking_price

    quote = calculate_booking_price(db, BookingCreate(
        customer_id=0,
        tour_id=tour_id,
        tour_calendar_id=calendar.id,
        tour_date=travel_date.isoformat(),
        tour_start_date=travel_date.isoformat(),
        no_of_adults=payload.adults,
        no_of_children=payload.children,
        adults_count=payload.adults,
        children_count=payload.children,
        currency=tour.currency or "USD",
        optional_activities=[BookingAddonPayload(id=item_id, quantity=1) for item_id in payload.optional_activity_ids],
        extensions=[BookingAddonPayload(id=item_id, quantity=1) for item_id in payload.tour_extension_ids],
    ))
    return {"status": "success", "data": quote}


def _public_brochure_download_url(source: str) -> str:
    """Resolve an admin-provided public brochure without signing arbitrary URLs."""
    value = source.strip()
    parsed = urlparse(value)

    # Legacy local-storage brochures are already delivered by our application.
    if value.startswith("/storage/"):
        return value

    if parsed.scheme not in {"http", "https"} or parsed.hostname != "res.cloudinary.com":
        raise HTTPException(status_code=404, detail="Brochure is unavailable")

    parts = [part for part in parsed.path.split("/") if part]
    # Cloudinary delivery URLs include the cloud name as the first path
    # segment: /<cloud-name>/raw/upload/...
    if len(parts) >= 3 and parts[1] == "raw" and parts[2] == "upload":
        parts = parts[1:]
    if len(parts) < 4 or parts[0] != "raw" or parts[1] != "upload":
        raise HTTPException(status_code=404, detail="Brochure is unavailable")

    delivery_parts = parts[2:]
    if delivery_parts and re.fullmatch(r"v\d+", delivery_parts[0]):
        delivery_parts = delivery_parts[1:]
    public_id = "/".join(delivery_parts)
    public_root = settings.CLOUDINARY_PUBLIC_ROOT.strip("/") or "tourvaa_demo/public"
    allowed_document_prefixes = (
        "tourvaa/admin-assets/documents/",  # existing public tour PDFs
        f"{public_root}/tour/documents/",   # new public-only tour structure
    )
    if not (public_id.startswith(allowed_document_prefixes) and public_id.lower().endswith(".pdf")):
        raise HTTPException(status_code=404, detail="Brochure is unavailable")

    from app.utils.cloudinary_client import get_signed_download_url

    return get_signed_download_url(public_id)


@router.get("/tours/{tour_id}/brochure")
def public_tour_brochure_download(tour_id: str, inline: bool = Query(default=False), db: Session = Depends(get_db)):
    """Download a published tour's brochure as a PDF attachment, never JSON."""
    lookup = Tour.id == int(tour_id) if tour_id.isdigit() else Tour.slug == tour_id
    tour = db.query(Tour).filter(lookup, Tour.status == "published").first()
    if not tour or not tour.brochure_pdf:
        raise HTTPException(status_code=404, detail="Brochure is unavailable")

    try:
        response = httpx.get(_public_brochure_download_url(tour.brochure_pdf), timeout=30.0)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Brochure download is temporarily unavailable") from exc

    if not response.content or "pdf" not in response.headers.get("content-type", "").lower():
        raise HTTPException(status_code=502, detail="Brochure download did not return a PDF")

    filename_base = re.sub(r"[^A-Za-z0-9._-]+", "-", (tour.slug or f"tour-{tour.id}")).strip("-.")
    filename = f"{filename_base or f'tour-{tour.id}'}-trip-notes.pdf"
    return StreamingResponse(
        iter([response.content]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{filename}"',
            "Content-Length": str(len(response.content)),
            "Cache-Control": "no-store",
        },
    )


@router.get("/tours/{tour_id}/itinerary")
def public_tour_itinerary(tour_id: str, download: bool = Query(default=False), db: Session = Depends(get_db)):
    """Open or download a published tour's supplier-authored itinerary PDF."""
    lookup = Tour.id == int(tour_id) if tour_id.isdigit() else Tour.slug == tour_id
    tour = db.query(Tour).filter(lookup, Tour.status == "published").first()
    if not tour:
        raise HTTPException(status_code=404, detail="Tour not found")
    from app.services.itinerary import build_public_tour_itinerary_pdf

    content, filename = build_public_tour_itinerary_pdf(db, tour)
    disposition = "attachment" if download else "inline"
    return StreamingResponse(
        iter([content]), media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"', "Content-Length": str(len(content)), "Cache-Control": "no-store"},
    )


# These concrete PDF routes must be registered before the canonical two-part
# route below. Otherwise FastAPI treats `/tours/3/brochure` as
# `{country_slug=3}/{tour_slug=brochure}` and the public PDF can never open.
@router.get("/tours/{country_slug}/{tour_slug}")
def public_tour_detail_by_slug(country_slug: str, tour_slug: str, travel_date: str = Query(default=""), db: Session = Depends(get_db)):
    """Resolve the canonical public tour URL and reject mismatched countries."""
    from fastapi import HTTPException

    tour = db.query(Tour).filter(Tour.slug == tour_slug, Tour.status == "published").first()
    if not tour:
        raise HTTPException(status_code=404, detail="Tour not found")
    expected_country = slugify(tour.country.country_name if tour.country else "worldwide")
    if country_slug != expected_country:
        raise HTTPException(
            status_code=404,
            detail={"message": "Tour not found for this country", "canonical_path": f"/tours/{expected_country}/{tour.slug}"},
        )
    return public_tour_detail(tour.slug, travel_date, db)


@router.get("/tours/{tour_id}")
def public_tour_detail(tour_id: str, travel_date: str = Query(default=""), db: Session = Depends(get_db)):
    from fastapi import HTTPException
    lookup = Tour.id == int(tour_id) if tour_id.isdigit() else Tour.slug == tour_id
    tour = db.query(Tour).filter(lookup, Tour.status == "published").first()
    if not tour:
        raise HTTPException(status_code=404, detail="Tour not found")

    tour_id = tour.id
    effective_at = None
    if travel_date:
        try:
            effective_at = datetime.fromisoformat(travel_date).replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=400, detail="travel_date must be an ISO date (YYYY-MM-DD)")

    # The public page selects the first available departure as soon as its
    # calendar arrives.  Use that same date for an initial detail request so
    # seasonal prices do not briefly reflect today's offers before the client
    # sends its follow-up request with the selected departure.
    calendar = (
        db.query(TourCalendar)
        .filter(
            TourCalendar.tour_id == tour_id,
            TourCalendar.tour_date >= datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0),
            TourCalendar.status.notin_(("unavailable", "cancelled")),
        )
        .order_by(TourCalendar.tour_date.asc())
        .all()
    )
    if effective_at is None and calendar:
        first_departure = calendar[0].tour_date
        effective_at = first_departure if first_departure.tzinfo else first_departure.replace(tzinfo=timezone.utc)

    date_override = None
    if effective_at is not None:
        date_override = (
            db.query(TourDatePrice)
            .filter(
                TourDatePrice.tour_id == tour_id,
                TourDatePrice.price_date == effective_at.date(),
                TourDatePrice.status == "active",
            )
            .first()
        )

    overview = db.query(TourOverview).filter(TourOverview.tour_id == tour_id).first()
    itineraries = db.query(TourItinerary).filter(TourItinerary.tour_id == tour_id, TourItinerary.status == "active").order_by(TourItinerary.day_number.asc()).all()
    highlights = db.query(TourHighlight).filter(TourHighlight.tour_id == tour_id, TourHighlight.status == "active").all()
    inclusions = db.query(TourInclusion).filter(TourInclusion.tour_id == tour_id, TourInclusion.status == "active").all()
    exclusions = db.query(TourExclusion).filter(TourExclusion.tour_id == tour_id, TourExclusion.status == "active").all()
    gallery = db.query(TourGalleryImage).filter(TourGalleryImage.tour_id == tour_id, TourGalleryImage.status == "active").order_by(TourGalleryImage.display_order.asc()).all()
    pricing = db.query(TourPricing).filter(TourPricing.tour_id == tour_id, TourPricing.status == "active").all()
    group_discount_tiers = (
        db.query(TourGroupDiscountTier)
        .filter(TourGroupDiscountTier.tour_id == tour_id, TourGroupDiscountTier.status == "active")
        .order_by(TourGroupDiscountTier.min_pax.asc())
        .all()
    )
    activities = db.query(TourOptionalActivity).filter(TourOptionalActivity.tour_id == tour_id, TourOptionalActivity.status == "active").all()
    accommodations = db.query(TourAccommodationExtra).filter(TourAccommodationExtra.tour_id == tour_id, TourAccommodationExtra.status == "active").all()
    extensions = db.query(TourExtension).filter(TourExtension.tour_id == tour_id, TourExtension.status == "active").all()
    # Automatic offers use booking time; visible manual codes use only an
    # actual calendar departure matching the selected day.
    from app.services.discounts import list_public_offers
    offer_departure_day = next(
        (row.tour_date_day or row.tour_date.date() for row in calendar
         if effective_at and (row.tour_date_day or row.tour_date.date()) == effective_at.date()),
        None,
    )
    discounts = list_public_offers(db, tour, departure_date=offer_departure_day)
    from app.models.tours import TourAvailabilityConfig
    availability_config = db.query(TourAvailabilityConfig).filter(TourAvailabilityConfig.tour_id == tour_id).first()
    similar_links = db.query(TourSimilar).filter(TourSimilar.tour_id == tour_id).all()
    tour_refund_rules = (
        db.query(RefundRule)
        .filter(RefundRule.tour_id == tour_id)
        .order_by(RefundRule.days_before_tour_min.desc())
        .all()
    )
    refund_rules = tour_refund_rules or (
        db.query(RefundRule)
        .filter(RefundRule.tour_id.is_(None))
        .order_by(RefundRule.days_before_tour_min.desc())
        .all()
    )
    review_stats = get_review_stats(db, [tour_id])
    reviews = list_tour_reviews(db, tour_id)

    similar_tour_ids = [link.similar_tour_id for link in similar_links]
    similar_tours_by_id = {
        st.id: st
        for st in db.query(Tour).filter(Tour.id.in_(similar_tour_ids), Tour.status == "published").all()
    } if similar_tour_ids else {}
    similar_tour_rows = [
        similar_tours_by_id[tid] for tid in similar_tour_ids if tid in similar_tours_by_id
    ]
    similar_discount_map = _active_discount_map(db, similar_tour_rows)
    similar_tours = [_public_tour(st, discount_map=similar_discount_map) for st in similar_tour_rows]
    own_discount_map = _active_discount_map(db, [tour], effective_at=effective_at)

    return {
        "status": "success",
        "data": {
            **_public_tour(tour, departures=calendar, review_stats=review_stats, overview=overview, discount_map=own_discount_map),
            "long_description": tour.long_description,
            "start_location": tour.start_location,
            "finish_location": tour.finish_location,
            "number_of_nights": tour.number_of_nights,
            "max_group_size": tour.max_group_size,
            "min_booking_size": tour.min_booking_size,
            "tour_language": tour.tour_language,
            "suitable_age_range": tour.suitable_age_range,
            "pricing_type": tour.pricing_type,
            "offer_price": tour.offer_price,
            "infant_price": tour.infant_price,
            "single_supplement": tour.single_supplement,
            "map_image": tour.map_image,
            "mobile_cover_image": tour.mobile_cover_image,
            "image_alt_text": tour.image_alt_text,
            "seo_title": tour.seo_title,
            "seo_description": tour.seo_description,
            "seo_keywords": tour.seo_keywords,
            "focus_keyword": tour.focus_keyword,
            "canonical_url": tour.canonical_url,
            "open_graph_image": tour.open_graph_image,
            "search_visibility": tour.search_visibility,
            "booking_deposit": tour.booking_deposit or None,
            "deposit_type": tour.deposit_type,
            "deposit_percentage": tour.deposit_percentage,
            "deposit_cutoff_days": tour.deposit_cutoff_days,
            "balance_payment_deadline_days": tour.balance_payment_deadline_days,
            "tax_percentage": tour.tax_percentage or 0,
            "service_fee": tour.service_fee or 0,
            "tour_video_url": tour.tour_video_url or None,
            "brochure_pdf": tour.brochure_pdf or None,
            "overview": _ser_overview(overview) if overview else None,
            "itineraries": [
                {
                    "day": i.day_number,
                    "title": i.day_title,
                    "short_description": i.short_description or "",
                    "long_description": i.long_description or "",
                    "description": i.long_description or i.short_description or "",
                    "location": i.location_name or "",
                    "accommodation": i.accommodation or "",
                    "meals": i.meals_included or "",
                    "transport": i.transport_type or "",
                    "start_time": i.start_time or "",
                    "end_time": i.end_time or "",
                    "travel_distance": i.travel_distance or "",
                    "travel_duration": i.travel_duration or "",
                    "important_notes": i.important_notes or "",
                    "activities": i.activities or "",
                    "optional_activities": i.optional_activities or "",
                    "image": i.image or None,
                    "image_alt_text": i.image_alt_text or "",
                    "images": _safe_json_list(i.images),
                    "day_type": i.day_type or "standard",
                }
                for i in itineraries
            ],
            "highlights": [{"text": h.title, "title": h.title, "image": h.image or None, "description": h.short_description or ""} for h in highlights],
            "inclusions": [{"text": i.title, "description": i.description or "", "icon": i.icon or None} for i in inclusions],
            "exclusions": [{"text": e.title, "description": e.description or "", "icon": e.icon or None} for e in exclusions],
            "gallery": [{"image_url": g.image_path, "alt_text": g.image_alt_text, "title": g.image_title or "", "caption": g.image_caption or "", "is_banner": g.image_type == "banner"} for g in gallery],
            # price_per_person must match what _price_booking (bookings.py)
            # actually charges at checkout - see _public_pricing_rows for
            # how the base price + group discount tiers are expanded into
            # these traveller-count rows.
            "pricing": _public_pricing_rows(
                pricing,
                group_discount_tiers,
                own_discount_map.get(tour_id),
                db=db,
                date_override=date_override,
                max_group_size=tour.max_group_size,
            ),
            "optional_activities": [{"id": a.id, "name": a.activity_name, "description": a.description or "", "price": float(a.price_per_person) if a.price_per_person else None, "child_price": float(a.child_price_per_person) if a.child_price_per_person else None, "infant_price": float(a.infant_price_per_person) if a.infant_price_per_person else None, "pricing_mode": a.pricing_mode or "flat", "currency": tour.currency or "USD", "category": a.category or "other", "image": a.image or None} for a in activities],
            "accommodations": [{"id": a.id, "name": a.accommodation_name, "description": a.description or "", "price": float(a.extra_price) if a.extra_price else None, "category": a.category or "room_upgrade", "image": a.image or None} for a in accommodations],
            "extensions": [{"id": e.id, "title": e.extension_title, "description": e.extension_note or "", "duration_days": None, "price": float(e.extra_price) if e.extra_price else None, "category": e.category or "other", "image": (e.extension_tour.banner_image or None) if e.extension_tour else None} for e in extensions],
            # requires_code=False -> applied automatically; True -> the
            # customer applies discount_code at checkout.
            "discounts": discounts,
            "calendar": [{"id": c.id, "date": str(c.tour_date.date() if c.tour_date else ""), "slots": _public_bookable_slots(c, tour.max_group_size), "status": c.status} for c in calendar],
            "min_advance_booking_days": availability_config.min_advance_booking_days if availability_config else 0,
            "agent_no_deposit_buffer_weeks": availability_config.agent_no_deposit_buffer_weeks if availability_config else 4,
            "availability_end_date": str(availability_config.availability_end_date.date()) if availability_config and availability_config.availability_end_date else None,
            "similar_tours": similar_tours,
            "cancellation_policy_source": "tour" if tour_refund_rules else "global" if refund_rules else "none",
            "cancellation_policy": [
                {
                    "days_before_min": r.days_before_tour_min,
                    "days_before_max": r.days_before_tour_max,
                    "refund_percentage": float(r.refund_percentage),
                    "description": r.description or "",
                }
                for r in refund_rules
            ],
            "reviews": reviews,
        },
    }


@router.get("/categories")
def public_categories(db: Session = Depends(get_db), country: str = Query(default="")):
    """Categories with at least one published tour -- scoped to `country`
    when given (same country-resolution and "published" definition as
    /tours, so a category only ever appears where it's actually bookable).
    Empty categories are dropped entirely rather than shown with a 0 count,
    per the client's "hide empty categories" requirement."""
    tour_count_query = db.query(Tour.category_id, func.count(Tour.id).label("count")).filter(Tour.status == "published")
    if country:
        c = db.query(Country).filter(Country.country_name.ilike(country)).first()
        if not c:
            c = next((item for item in db.query(Country).all() if slugify(item.country_name) == slugify(country)), None)
        tour_count_query = tour_count_query.filter(Tour.country_id == (c.id if c else -1))
    counts = dict(tour_count_query.group_by(Tour.category_id).all())
    if not counts:
        return {"status": "success", "items": []}

    cats = (
        db.query(TourCategory)
        .filter(TourCategory.status == "active", TourCategory.id.in_(counts.keys()))
        .order_by(TourCategory.category_name.asc())
        .all()
    )
    items = [{**_category(c), "tour_count": counts.get(c.id, 0)} for c in cats]
    items.sort(key=lambda item: (-item["tour_count"], item["category_name"]))
    return {"status": "success", "items": items}


@router.get("/subcategories")
def public_subcategories(db: Session = Depends(get_db), category: str = Query(default="")):
    q = db.query(TourSubcategory).filter(TourSubcategory.status == "active")
    if category:
        cat = db.query(TourCategory).filter(
            or_(TourCategory.slug == category, TourCategory.id == (int(category) if category.isdigit() else -1))
        ).first()
        if cat:
            q = q.filter(TourSubcategory.category_id == cat.id)
    subs = q.order_by(TourSubcategory.subcategory_name.asc()).all()
    return {"status": "success", "items": [_subcategory(s) for s in subs]}


@router.get("/countries")
def public_countries(
    include_inactive: bool = Query(default=False),
    db: Session = Depends(get_db),
    currency_selector: bool = False,
):
    countries_query = db.query(Country)
    if currency_selector:
        enabled = db.query(Currency.code).filter(Currency.status == "active")
        countries_query = countries_query.filter(Country.status == "active", Country.currency_code.in_(enabled))
    elif not include_inactive:
        countries_query = countries_query.filter(Country.status == "active")
    countries = countries_query.order_by(Country.country_name.asc()).all()
    counts = dict(
        db.query(Tour.country_id, func.count(Tour.id))
        .filter(Tour.status == "published")
        .group_by(Tour.country_id)
        .all()
    )
    items = [{**_country(c), "tour_count": counts.get(c.id, 0)} for c in countries]
    items.sort(key=lambda item: (-item["tour_count"], item["country_name"]))
    return {"status": "success", "items": items}


@router.get("/country-pages")
def public_country_pages(db: Session = Depends(get_db)):
    # Admin-authored per-country landing page content (hero/showcase copy +
    # SEO overrides) for /tours/{country} - see CountryPage in
    # app/models/website_cms.py. Only active rows, joined with the
    # country's name so the frontend can match it against the slug in the
    # URL the same way it already resolves /public/countries.
    return {"status": "success", "items": list_active_country_pages_public(db)}


@router.get("/country-pages/{slug}")
def public_country_page_by_slug(slug: str, db: Session = Depends(get_db)):
    """Return only the active public fields for one canonical country slug."""
    row = (
        db.query(CountryPage, Country)
        .join(Country, Country.id == CountryPage.country_id)
        .filter(Country.slug == slugify(slug), CountryPage.is_active == True, Country.status == "active")  # noqa: E712
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Country page not found")
    page, country = row
    return {"status": "success", "data": {
        "id": page.id, "country_id": page.country_id, "country_name": country.country_name,
        "country_slug": country.slug, "hero_title": page.hero_title,
        "hero_description": page.hero_description, "hero_image": page.hero_image,
        "showcase_title": page.showcase_title, "showcase_description": page.showcase_description,
        "showcase_image": page.showcase_image, "seo_title": page.seo_title,
        "seo_description": page.seo_description,
    }}


@router.get("/destination-guides")
def public_destination_guides(db: Session = Depends(get_db)):
    """List destination guides that have been explicitly published in CMS."""
    return {"status": "success", "items": list_public_destination_guides(db)}


@router.get("/destination-guides/{slug}")
def public_destination_guide(slug: str, db: Session = Depends(get_db)):
    guide = get_public_destination_guide(db, slug)
    if not guide:
        raise HTTPException(status_code=404, detail="Destination guide not found")
    return {"status": "success", "data": guide}


@router.get("/cities")
def public_cities(
    db: Session = Depends(get_db),
    country: str = Query(default=""),
    limit: int | None = Query(default=None, ge=1, le=1000),
):
    """Return active cities, ranked by published-tour count.

    Public location selectors may still request the complete active set.  Pages
    that only need a discovery directory can pass ``limit`` so the endpoint
    does not serialize the full geographic catalogue (which can contain tens
    of thousands of cities).
    """
    tour_counts = (
        db.query(
            Tour.city_id.label("city_id"),
            func.count(Tour.id).label("tour_count"),
        )
        .filter(Tour.status == "published", Tour.city_id.isnot(None))
        .group_by(Tour.city_id)
        .subquery()
    )
    tour_count = func.coalesce(tour_counts.c.tour_count, 0)
    q = (
        db.query(City, tour_count.label("tour_count"))
        .outerjoin(tour_counts, tour_counts.c.city_id == City.id)
        .filter(City.status == "active")
    )
    if country:
        c = db.query(Country).filter(Country.country_name.ilike(country)).first()
        if c:
            q = q.filter(City.country_id == c.id)
    q = q.order_by(tour_count.desc(), City.city_name.asc())
    if limit is not None:
        q = q.limit(limit)
    items = [{**_city(city), "tour_count": count} for city, count in q.all()]
    return {"status": "success", "items": items}


@router.get("/external-day-trips")
def public_external_day_trips(db: Session = Depends(get_db)):
    """Viator-sourced day trips - see app/services/viator.py. Always returns
    200 with a (possibly empty) list; never fails the page on a Viator
    outage or a missing API key."""
    result = search_day_trips(db)
    return {
        "status": "success",
        "configured": is_viator_configured(db),
        "destination_name": result["destination_name"],
        "stale": result["stale"],
        "items": result["products"],
    }


@router.get("/viator/redirect-url")
def public_viator_redirect_url(db: Session = Depends(get_db)):
    """Affiliate-tagged link straight to viator.com, for hand-offs not tied
    to one product (see services.viator.build_generic_affiliate_url). The
    affiliate PID alone is enough to attribute the click even without a
    Partner API key configured."""
    from app.services.viator import _credentials

    _api_key, affiliate_pid = _credentials(db)
    return {"status": "success", "url": build_generic_affiliate_url(affiliate_pid)}

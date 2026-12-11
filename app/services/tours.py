import json
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException, Request
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.services.audit import log_audit
from app.models.cms import Tour
from app.models.customers import Customer
from app.utils.money import apply_markup
from app.utils.operations import get_or_404
from app.models.tours import (
    TourAccommodationExtra,
    TourCalendar,
    TourDatePrice,
    TourDiscount,
    TourDiscountHistory,
    TourDiscountRedemption,
    TourExclusion,
    TourExtension,
    TourGalleryImage,
    TourGroupDiscountTier,
    TourHighlight,
    TourInclusion,
    TourItinerary,
    TourOptionalActivity,
    TourOverview,
    TourPricing,
    TourSimilar,
    TourUnavailableDate,
)
from app.schemas.tours import (
    AccommodationExtraPayload,
    CalendarPayload,
    DatePricePayload,
    DiscountAmendment,
    DiscountPayload,
    ExtensionPayload,
    GalleryImagePayload,
    GlobalDiscountPayload,
    GroupDiscountTierPayload,
    HighlightPayload,
    InclusionPayload,
    ItineraryPayload,
    OptionalActivityPayload,
    PriceCalculationRequest,
    PricingPayload,
    ReorderPayload,
    SimilarTourPayload,
    TourOverviewPayload,
    TourGroupSizePayload,
)
from app.models.users import User
from app.services.tour_versions import mark_repricing_required, maybe_resubmit_for_review


# helpers
def _require_tour(db: Session, tour_id: int) -> Tour:
    return get_or_404(db, Tour, tour_id, "Tour")


def _child_or_404(db: Session, model, record_id: int, tour_id: int, label: str):
    obj = db.query(model).filter(model.id == record_id, model.tour_id == tour_id).first()
    if not obj:
        raise HTTPException(status_code=404, detail=f"{label} not found")
    return obj


# overview
def _ser_overview(o: TourOverview) -> dict:
    return {
        "id": o.id, "tour_id": o.tour_id,
        "duration_text": o.duration_text, "start_location": o.start_location,
        "end_location": o.end_location, "group_size": o.group_size,
        "tour_type": o.tour_type, "vehicle_style": o.vehicle_style or "",
        "guide_style": o.guide_style or "", "physical_rating": o.physical_rating,
        "overview_icon_data": o.overview_icon_data,
        "why_choose_this_tour": o.why_choose_this_tour or "", "ideal_for": o.ideal_for or "",
        "best_season": o.best_season or "", "tour_pace": o.tour_pace or "",
        "transportation_summary": o.transportation_summary or "",
        "accommodation_summary": o.accommodation_summary or "", "meal_summary": o.meal_summary or "",
        "created_at": o.created_at, "updated_at": o.updated_at,
    }


def get_overview(db: Session, tour_id: int) -> dict | None:
    _require_tour(db, tour_id)
    o = db.query(TourOverview).filter(TourOverview.tour_id == tour_id).first()
    return _ser_overview(o) if o else None


def save_overview(db: Session, tour_id: int, data: TourOverviewPayload, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    o = db.query(TourOverview).filter(TourOverview.tour_id == tour_id).first()
    if not o:
        o = TourOverview(tour_id=tour_id)
        db.add(o)
    payload = data.model_dump()
    for key, value in payload.items():
        setattr(o, key, value)
    log_audit(db, actor=actor, action="save_tour_overview", entity_type="tour", entity_id=tour_id, request=request)
    db.commit()
    db.refresh(o)
    return _ser_overview(o)


def save_tour_group_size(db: Session, tour_id: int, data: TourGroupSizePayload, actor: User, request: Request | None = None) -> dict:
    tour = _require_tour(db, tour_id)
    tour.min_booking_size = data.min_booking_size
    tour.max_group_size = data.max_group_size
    log_audit(db, actor=actor, action="save_tour_group_size", entity_type="tour", entity_id=tour_id, request=request)
    db.commit()
    return {"min_booking_size": tour.min_booking_size, "max_group_size": tour.max_group_size}


# itinerary
def _ser_itinerary(i: TourItinerary) -> dict:
    try:
        images = json.loads(i.images) if i.images else []
    except (TypeError, ValueError):
        images = []
    return {
        "id": i.id, "tour_id": i.tour_id, "day_number": i.day_number,
        "day_title": i.day_title, "location_name": i.location_name,
        "short_description": i.short_description, "long_description": i.long_description,
        "activities": i.activities, "optional_activities": i.optional_activities, "accommodation": i.accommodation,
        "start_time": i.start_time, "end_time": i.end_time,
        "travel_distance": i.travel_distance, "travel_duration": i.travel_duration,
        "transport_type": i.transport_type, "meals_included": i.meals_included,
        "important_notes": i.important_notes,
        "image": i.image, "image_alt_text": i.image_alt_text, "images": images,
        "display_order": i.display_order, "status": i.status,
        "day_type": i.day_type or "standard",
        "created_at": i.created_at, "updated_at": i.updated_at,
    }


def list_itineraries(db: Session, tour_id: int, *, active_only: bool = False) -> list[dict]:
    _require_tour(db, tour_id)
    query = db.query(TourItinerary).filter(TourItinerary.tour_id == tour_id)
    if active_only:
        query = query.filter(TourItinerary.status == "active")
    return [_ser_itinerary(i) for i in query.order_by(TourItinerary.day_number, TourItinerary.id).all()]


def _itinerary_fields(data: ItineraryPayload, *, exclude_unset: bool = False) -> dict:
    payload = data.model_dump(exclude_unset=exclude_unset)
    if "images" in payload:
        payload["images"] = json.dumps(payload["images"] or [])
    return payload


def create_itinerary(db: Session, tour_id: int, data: ItineraryPayload, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    fields = _itinerary_fields(data)
    if "display_order" not in data.model_fields_set:
        fields["display_order"] = data.day_number
    if fields["image"] and not fields["image_alt_text"].strip():
        fields["image_alt_text"] = " - ".join(filter(None, (data.day_title.strip(), data.location_name.strip())))[:180]
    o = TourItinerary(tour_id=tour_id, **fields)
    db.add(o)
    log_audit(db, actor=actor, action="create_itinerary", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_itinerary(o)


def update_itinerary(db: Session, tour_id: int, itinerary_id: int, data: ItineraryPayload, actor: User, request: Request | None = None) -> dict:
    o = _child_or_404(db, TourItinerary, itinerary_id, tour_id, "Itinerary")
    fields = _itinerary_fields(data, exclude_unset=True)
    if fields.get("image") and not (fields.get("image_alt_text", o.image_alt_text) or "").strip():
        fields["image_alt_text"] = " - ".join(filter(None, ((fields.get("day_title", o.day_title) or "").strip(), (fields.get("location_name", o.location_name) or "").strip())))[:180]
    for key, value in fields.items():
        setattr(o, key, value)
    log_audit(db, actor=actor, action="update_itinerary", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_itinerary(o)


def delete_itinerary(db: Session, tour_id: int, itinerary_id: int, actor: User, request: Request | None = None):
    o = _child_or_404(db, TourItinerary, itinerary_id, tour_id, "Itinerary")
    log_audit(db, actor=actor, action="delete_itinerary", entity_type="tour", entity_id=tour_id, request=request)
    db.delete(o)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()


def reorder_itineraries(db: Session, tour_id: int, data: ReorderPayload, actor: User, request: Request | None = None):
    _require_tour(db, tour_id)
    for order, record_id in enumerate(data.ordered_ids):
        db.query(TourItinerary).filter(TourItinerary.id == record_id, TourItinerary.tour_id == tour_id).update({"display_order": order})
    log_audit(db, actor=actor, action="reorder_itineraries", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()


# generic list/create/update/delete for simple child models
def _simple_crud(Model, serializer, versioned: bool = False):
    def list_fn(db: Session, tour_id: int) -> list[dict]:
        _require_tour(db, tour_id)
        q = db.query(Model).filter(Model.tour_id == tour_id)
        if hasattr(Model, "display_order"):
            q = q.order_by(Model.display_order)
        return [serializer(o) for o in q.all()]

    def create_fn(db: Session, tour_id: int, data, actor: User, action: str, request: Request | None = None) -> dict:
        _require_tour(db, tour_id)
        o = Model(tour_id=tour_id, **data.model_dump())
        db.add(o)
        log_audit(db, actor=actor, action=action, entity_type="tour", entity_id=tour_id, request=request)
        if versioned:
            maybe_resubmit_for_review(db, tour_id, actor)
        db.commit()
        db.refresh(o)
        return serializer(o)

    def update_fn(db: Session, tour_id: int, record_id: int, data, actor: User, action: str, label: str, request: Request | None = None) -> dict:
        o = _child_or_404(db, Model, record_id, tour_id, label)
        for key, value in data.model_dump().items():
            setattr(o, key, value)
        log_audit(db, actor=actor, action=action, entity_type="tour", entity_id=tour_id, request=request)
        if versioned:
            maybe_resubmit_for_review(db, tour_id, actor)
        db.commit()
        db.refresh(o)
        return serializer(o)

    def delete_fn(db: Session, tour_id: int, record_id: int, actor: User, action: str, label: str, request: Request | None = None):
        o = _child_or_404(db, Model, record_id, tour_id, label)
        log_audit(db, actor=actor, action=action, entity_type="tour", entity_id=tour_id, request=request)
        db.delete(o)
        if versioned:
            maybe_resubmit_for_review(db, tour_id, actor)
        db.commit()

    return list_fn, create_fn, update_fn, delete_fn


# inclusion
def _ser_inclusion(o: TourInclusion) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "icon": o.icon, "title": o.title, "description": o.description, "display_order": o.display_order, "status": o.status, "created_at": o.created_at, "updated_at": o.updated_at}

_list_inclusions_fn, _create_inclusion_fn, _update_inclusion_fn, _delete_inclusion_fn = _simple_crud(TourInclusion, _ser_inclusion, versioned=True)

def list_inclusions(db, tour_id): return _list_inclusions_fn(db, tour_id)
def create_inclusion(db, tour_id, data, actor, request=None): return _create_inclusion_fn(db, tour_id, data, actor, "create_inclusion", request)
def update_inclusion(db, tour_id, rid, data, actor, request=None): return _update_inclusion_fn(db, tour_id, rid, data, actor, "update_inclusion", "Inclusion", request)
def delete_inclusion(db, tour_id, rid, actor, request=None): return _delete_inclusion_fn(db, tour_id, rid, actor, "delete_inclusion", "Inclusion", request)


# exclusion
def _ser_exclusion(o: TourExclusion) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "icon": o.icon, "title": o.title, "description": o.description, "display_order": o.display_order, "status": o.status, "created_at": o.created_at, "updated_at": o.updated_at}

_list_exclusions_fn, _create_exclusion_fn, _update_exclusion_fn, _delete_exclusion_fn = _simple_crud(TourExclusion, _ser_exclusion, versioned=True)

def list_exclusions(db, tour_id): return _list_exclusions_fn(db, tour_id)
def create_exclusion(db, tour_id, data, actor, request=None): return _create_exclusion_fn(db, tour_id, data, actor, "create_exclusion", request)
def update_exclusion(db, tour_id, rid, data, actor, request=None): return _update_exclusion_fn(db, tour_id, rid, data, actor, "update_exclusion", "Exclusion", request)
def delete_exclusion(db, tour_id, rid, actor, request=None): return _delete_exclusion_fn(db, tour_id, rid, actor, "delete_exclusion", "Exclusion", request)


# highlight
def _ser_highlight(o: TourHighlight) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "image": o.image, "title": o.title, "short_description": o.short_description, "display_order": o.display_order, "status": o.status, "created_at": o.created_at, "updated_at": o.updated_at}

_list_highlights_fn, _create_highlight_fn, _update_highlight_fn, _delete_highlight_fn = _simple_crud(TourHighlight, _ser_highlight, versioned=True)

def list_highlights(db, tour_id): return _list_highlights_fn(db, tour_id)
def create_highlight(db, tour_id, data, actor, request=None): return _create_highlight_fn(db, tour_id, data, actor, "create_highlight", request)
def update_highlight(db, tour_id, rid, data, actor, request=None): return _update_highlight_fn(db, tour_id, rid, data, actor, "update_highlight", "Highlight", request)
def delete_highlight(db, tour_id, rid, actor, request=None): return _delete_highlight_fn(db, tour_id, rid, actor, "delete_highlight", "Highlight", request)


# gallery
def _ser_gallery(o: TourGalleryImage) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "image_path": o.image_path, "image_title": o.image_title, "image_alt_text": o.image_alt_text, "image_caption": o.image_caption, "image_type": o.image_type, "display_order": o.display_order, "status": o.status, "created_at": o.created_at, "updated_at": o.updated_at}

_list_gallery_fn, _create_gallery_fn, _update_gallery_fn, _delete_gallery_fn = _simple_crud(TourGalleryImage, _ser_gallery, versioned=True)

def list_gallery(db, tour_id): return _list_gallery_fn(db, tour_id)
def create_gallery_image(db, tour_id, data, actor, request=None): return _create_gallery_fn(db, tour_id, data, actor, "create_gallery_image", request)
def update_gallery_image(db, tour_id, rid, data, actor, request=None): return _update_gallery_fn(db, tour_id, rid, data, actor, "update_gallery_image", "Gallery image", request)
def delete_gallery_image(db, tour_id, rid, actor, request=None): return _delete_gallery_fn(db, tour_id, rid, actor, "delete_gallery_image", "Gallery image", request)


# similar tours
def _ser_similar(o: TourSimilar) -> dict:
    return {
        "id": o.id, "tour_id": o.tour_id, "similar_tour_id": o.similar_tour_id,
        "similar_tour_title": o.similar_tour.title if o.similar_tour else "",
        "similar_tour_code": o.similar_tour.tour_code if o.similar_tour else "",
        "display_order": o.display_order, "status": o.status, "created_at": o.created_at,
    }


def list_similar_tours(db: Session, tour_id: int) -> list[dict]:
    _require_tour(db, tour_id)
    return [_ser_similar(o) for o in db.query(TourSimilar).filter(TourSimilar.tour_id == tour_id).order_by(TourSimilar.display_order).all()]


def add_similar_tour(db: Session, tour_id: int, data: SimilarTourPayload, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    if data.similar_tour_id == tour_id:
        raise HTTPException(status_code=400, detail="A tour cannot be similar to itself")
    _require_tour(db, data.similar_tour_id)
    existing = db.query(TourSimilar).filter(TourSimilar.tour_id == tour_id, TourSimilar.similar_tour_id == data.similar_tour_id).first()
    if existing:
        raise HTTPException(status_code=409, detail="This similar tour mapping already exists")
    o = TourSimilar(tour_id=tour_id, similar_tour_id=data.similar_tour_id, display_order=data.display_order)
    db.add(o)
    log_audit(db, actor=actor, action="add_similar_tour", entity_type="tour", entity_id=tour_id, request=request)
    db.commit()
    db.refresh(o)
    return _ser_similar(o)


def delete_similar_tour(db: Session, tour_id: int, similar_id: int, actor: User, request: Request | None = None):
    o = _child_or_404(db, TourSimilar, similar_id, tour_id, "Similar tour")
    log_audit(db, actor=actor, action="delete_similar_tour", entity_type="tour", entity_id=tour_id, request=request)
    db.delete(o)
    db.commit()


# extension
def _ser_extension(o: TourExtension) -> dict:
    return {
        "id": o.id, "tour_id": o.tour_id, "extension_tour_id": o.extension_tour_id,
        "extension_tour_title": o.extension_tour.title if o.extension_tour else "",
        "extension_title": o.extension_title, "extension_note": o.extension_note,
        "extra_price": o.extra_price, "price_type": o.price_type, "category": o.category, "display_order": o.display_order, "status": o.status,
        "commissionable": o.commissionable,
        "supplier_cost": o.supplier_cost,
        "created_at": o.created_at, "updated_at": o.updated_at,
    }


def list_extensions(db: Session, tour_id: int) -> list[dict]:
    _require_tour(db, tour_id)
    return [_ser_extension(o) for o in db.query(TourExtension).filter(TourExtension.tour_id == tour_id).order_by(TourExtension.display_order).all()]


def create_extension(db: Session, tour_id: int, data: ExtensionPayload, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    _require_tour(db, data.extension_tour_id)
    o = TourExtension(tour_id=tour_id, **data.model_dump())
    db.add(o)
    log_audit(db, actor=actor, action="create_extension", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_extension(o)


def update_extension(db: Session, tour_id: int, ext_id: int, data: ExtensionPayload, actor: User, request: Request | None = None) -> dict:
    o = _child_or_404(db, TourExtension, ext_id, tour_id, "Extension")
    for key, value in data.model_dump().items():
        setattr(o, key, value)
    log_audit(db, actor=actor, action="update_extension", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_extension(o)


def delete_extension(db: Session, tour_id: int, ext_id: int, actor: User, request: Request | None = None):
    o = _child_or_404(db, TourExtension, ext_id, tour_id, "Extension")
    log_audit(db, actor=actor, action="delete_extension", entity_type="tour", entity_id=tour_id, request=request)
    db.delete(o)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()


# pricing
def _ser_pricing(o: TourPricing) -> dict:
    return {
        "id": o.id, "tour_id": o.tour_id,
        "passenger_from": o.passenger_from, "passenger_to": o.passenger_to,
        "adult_price": o.adult_price, "child_price": o.child_price,
        "commission_percentage": o.commission_percentage,
        "supplier_price": o.supplier_price, "final_price": o.final_price,
        "supplier_final_adult_price": o.supplier_final_adult_price,
        "supplier_final_child_price": o.supplier_final_child_price,
        # Admin-only (stripped for suppliers in routers.tours._for_actor):
        # Tourvaa's markup % and the resulting customer-facing price.
        "admin_markup_type": o.admin_markup_type or "percentage",
        # None = no slab markup: inherits the tour markup, else the platform
        # default (see services/markup.py); the storefront prices below
        # already include whichever applies.
        "admin_markup_value": o.admin_markup_value,
        "markup_follows_default": o.admin_markup_value is None,
        "storefront_adult_price": o.storefront_adult_price if o.storefront_adult_price is not None else o.adult_price,
        "storefront_child_price": o.storefront_child_price if o.storefront_child_price is not None else o.child_price,
        "currency": o.currency, "status": o.status,
        "created_at": o.created_at, "updated_at": o.updated_at,
    }


def _apply_pricing_computation(db: Session, tour_id: int, o: TourPricing, data: PricingPayload, actor: User, is_update: bool = False) -> None:
    """Compute the supplier payout and customer-facing price from the
    supplier's adult_price/child_price:
      storefront_*_price     = *_price * (1 + admin markup%)   (customer pays)
      supplier_final_*_price = *_price * (1 - commission%)     (supplier gets)
    The markup is admin-only: an admin payload sets it (None = follow the
    platform default, services/markup.py); a supplier payload never can --
    an edited slab keeps its markup and a new supplier slab follows the
    default.
    Commission is floor-enforced against
    resolve_effective_commission_percentage: Tour > Supplier > platform
    default), deducted from that same price to produce
    supplier_final_*_price ("Supplier Receives"). Only admins set a slab's
    commission_percentage (never below the floor); a supplier's payload
    value is ignored -- a new slab gets the floor and an edited slab keeps
    its existing rate (raised to the floor if that has since gone up), so
    suppliers accept Tourvaa's commission rather than configure it.
    A supplier's price change takes effect immediately, like any other
    content edit (see maybe_resubmit_for_review) -- mark_repricing_required
    (called by create_pricing/update_pricing right after this) still records
    a version and notifies admins for visibility, it just no longer
    withholds anything while that review is pending.
    """
    from app.services.bookings import resolve_effective_commission_percentage
    from app.services.markup import apply_storefront
    from app.services.supplier_scope import is_supplier_user

    tour = db.query(Tour).filter(Tour.id == tour_id).first()
    floor = resolve_effective_commission_percentage(db, tour=tour, supplier=tour.supplier if tour else None)
    if is_supplier_user(actor):
        # Suppliers can't choose the commission or the markup: keep the
        # admin-set values on an existing slab; a new slab gets the floor
        # commission and follows the platform default markup (NULL).
        requested = o.commission_percentage if is_update else None
        markup = o.admin_markup_value if is_update else None
    else:
        requested = data.commission_percentage
        markup = data.admin_markup_value  # None = follow the platform default
    commission = max(float(requested), float(floor)) if requested is not None else float(floor)
    o.commission_percentage = commission
    o.supplier_final_adult_price = round(max(0.0, float(o.adult_price) * (1 - commission / 100)), 2)
    o.supplier_final_child_price = round(max(0.0, float(o.child_price) * (1 - commission / 100)), 2)

    o.admin_markup_type = "percentage"
    o.admin_markup_value = markup
    apply_storefront(db, o)


_list_pricing_fn, _, _, _ = _simple_crud(TourPricing, _ser_pricing, versioned=True)

def list_pricing(db, tour_id): return _list_pricing_fn(db, tour_id)

# Only these are ever taken verbatim from the client payload -- final_price,
# every supplier_final_*/storefront_* field and the admin markup are
# exclusively computed/decided in _apply_pricing_computation (markup only
# from an admin actor), so a supplier (or a crafted request) can never
# smuggle in a markup or a hand-picked final price.
_PRICING_CLIENT_FIELDS = ("passenger_from", "passenger_to", "adult_price", "child_price", "supplier_price", "currency", "status")
_PRICING_AUDIT_FIELDS = _PRICING_CLIENT_FIELDS + ("single_supplement", "commission_percentage", "admin_markup_value", "storefront_adult_price", "storefront_child_price")


def _apply_tour_currency(db: Session, tour_id: int, o: TourPricing) -> None:
    """Keep every slab in the parent tour's commercial currency.

    Supplier-entered values are already denominated in that operating
    currency, so changing their numeric value here would corrupt the price.
    """
    tour = _require_tour(db, tour_id)
    o.currency = (tour.currency or "USD").strip().upper()


def _actor_role_slug(actor: User) -> str:
    return actor.role.slug if getattr(actor, "role", None) and actor.role.slug else "unknown"


def _pricing_field_diff(before: dict, o: TourPricing, actor: User, change_reason: str) -> tuple[dict, dict]:
    """Per-field old/new values for the audit trail (section 34.B), instead
    of a single opaque new_values=whole-payload blob."""
    after = {field: getattr(o, field, None) for field in _PRICING_AUDIT_FIELDS if hasattr(o, field)}
    changed_fields = [f for f in after if before.get(f) != after.get(f)]
    old_values = {"changed_fields": changed_fields, **{f: before.get(f) for f in changed_fields}}
    new_values = {
        "changed_fields": changed_fields,
        "changed_by_role": _actor_role_slug(actor),
        "change_reason": change_reason or None,
        **{f: after.get(f) for f in changed_fields},
    }
    return old_values, new_values


def recalculate_price_start(db: Session, tour_id: int) -> None:
    """Price From (Tour.price_start_per_person) is never client-editable --
    it's always the lowest currently active, approved (storefront) adult
    selling price -- including Tourvaa's markup -- recomputed here whenever
    pricing changes or is approved."""
    from app.services.markup import storefront_price

    tour = db.query(Tour).filter(Tour.id == tour_id).first()
    if not tour:
        return
    slabs = db.query(TourPricing).filter(TourPricing.tour_id == tour_id, TourPricing.status == "active").all()
    prices = [
        s.storefront_adult_price if s.storefront_adult_price is not None else storefront_price(db, s, s.adult_price)
        for s in slabs
    ]
    tour.price_start_per_person = min(prices) if prices else 0.0


def _assert_no_pricing_overlap(db: Session, tour_id: int, passenger_from: int, passenger_to: int, exclude_id: int | None = None):
    """bookings.py::_price_booking resolves the slab for a traveller count
    with an unordered `.first()` query, so two active slabs whose
    passenger_from/passenger_to ranges overlap make pricing
    non-deterministic for any count inside the overlap - same reasoning as
    _assert_no_tier_overlap for TourGroupDiscountTier."""
    query = db.query(TourPricing).filter(
        TourPricing.tour_id == tour_id,
        TourPricing.status == "active",
        TourPricing.passenger_from <= passenger_to,
        TourPricing.passenger_to >= passenger_from,
    )
    if exclude_id is not None:
        query = query.filter(TourPricing.id != exclude_id)
    if query.first():
        raise HTTPException(status_code=409, detail="This traveller-count range overlaps an existing active pricing slab for this tour")


def create_pricing(db: Session, tour_id: int, data: PricingPayload, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    if data.status == "active":
        _assert_no_pricing_overlap(db, tour_id, data.passenger_from, data.passenger_to)
    o = TourPricing(tour_id=tour_id, **{key: getattr(data, key) for key in _PRICING_CLIENT_FIELDS})
    _apply_tour_currency(db, tour_id, o)
    _apply_pricing_computation(db, tour_id, o, data, actor, is_update=False)
    db.add(o)
    db.flush()
    recalculate_price_start(db, tour_id)
    log_audit(
        db, actor=actor, action="create_pricing", entity_type="tour_pricing", entity_id=o.id,
        new_values={"tour_id": tour_id, "changed_by_role": _actor_role_slug(actor), **{f: getattr(o, f, None) for f in _PRICING_AUDIT_FIELDS}},
        request=request,
    )
    mark_repricing_required(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_pricing(o)


def update_pricing(db: Session, tour_id: int, rid: int, data: PricingPayload, actor: User, request: Request | None = None) -> dict:
    o = _child_or_404(db, TourPricing, rid, tour_id, "Pricing slab")
    if data.status == "active":
        _assert_no_pricing_overlap(db, tour_id, data.passenger_from, data.passenger_to, exclude_id=rid)
    before = {field: getattr(o, field, None) for field in _PRICING_AUDIT_FIELDS if hasattr(o, field)}
    for key in _PRICING_CLIENT_FIELDS:
        setattr(o, key, getattr(data, key))
    _apply_tour_currency(db, tour_id, o)
    _apply_pricing_computation(db, tour_id, o, data, actor, is_update=True)
    recalculate_price_start(db, tour_id)
    old_values, new_values = _pricing_field_diff(before, o, actor, data.change_reason)
    log_audit(db, actor=actor, action="update_pricing", entity_type="tour_pricing", entity_id=o.id, old_values=old_values, new_values=new_values, request=request)
    mark_repricing_required(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_pricing(o)


def delete_pricing(db: Session, tour_id: int, rid: int, actor: User, request: Request | None = None) -> None:
    o = _child_or_404(db, TourPricing, rid, tour_id, "Pricing slab")
    old_values = {f: getattr(o, f, None) for f in _PRICING_AUDIT_FIELDS if hasattr(o, f)}
    log_audit(db, actor=actor, action="delete_pricing", entity_type="tour_pricing", entity_id=o.id, old_values=old_values, new_values={"changed_by_role": _actor_role_slug(actor)}, request=request)
    db.delete(o)
    recalculate_price_start(db, tour_id)
    mark_repricing_required(db, tour_id, actor)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        from app.models.bookings import Booking
        booking_count = db.query(Booking).filter(Booking.pricing_slab_id == rid).count()
        raise HTTPException(
            status_code=400,
            detail=f"This pricing slab can't be deleted: it's referenced by {booking_count} existing booking{'s' if booking_count != 1 else ''}. "
            "Bookings keep a permanent record of the price they were made at, so the slab must stay in place.",
        )


# seasonal/peak per-date price override (see models.tours.TourDatePrice)
def _ser_date_price(o: TourDatePrice) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "price_date": o.price_date, "adult_price": o.adult_price, "child_price": o.child_price, "status": o.status, "created_at": o.created_at, "updated_at": o.updated_at}

_list_date_prices_fn, _, _, _ = _simple_crud(TourDatePrice, _ser_date_price)

def list_date_prices(db, tour_id): return _list_date_prices_fn(db, tour_id)


def _date_price_values(o: TourDatePrice | None) -> dict | None:
    if o is None:
        return None
    return {"price_date": str(o.price_date), "adult_price": str(o.adult_price), "child_price": str(o.child_price), "status": o.status}


def _record_date_price_change(db: Session, tour_id: int, actor: User, action: str, old: dict | None, new: dict | None, reason: str | None, request: Request | None) -> None:
    """Date prices are the supplier's selling price for that departure, so
    they drive the supplier's payout. A supplier's own change goes through
    the normal tour review (maybe_resubmit_for_review). An admin override
    must give a reason; it's audited with before/after values and the
    supplier is notified."""
    from app.services.supplier_scope import is_supplier_user

    is_supplier = is_supplier_user(actor)
    if not is_supplier and not (reason or "").strip():
        raise HTTPException(status_code=400, detail="A reason is required when an admin changes a tour's date price, because it changes the supplier's selling price and payout.")
    new_values = {**(new or {}), **({"reason": reason.strip()} if reason and reason.strip() else {})}
    log_audit(db, actor=actor, action=action, entity_type="tour", entity_id=tour_id, old_values=old, new_values=new_values or None, request=request)
    if is_supplier:
        maybe_resubmit_for_review(db, tour_id, actor)
        return
    tour = db.query(Tour).filter(Tour.id == tour_id).first()
    supplier_user_id = tour.supplier.user_id if tour and tour.supplier else None
    if supplier_user_id:
        from app.services.notifications import enqueue_notification
        date_label = (new or old or {}).get("price_date", "")
        enqueue_notification(
            db, user_id=supplier_user_id, notification_type="tour_date_price_changed",
            title="Date price changed by Tourvaa",
            message=f"Tourvaa changed the price for {date_label} on '{tour.title}'. Reason: {reason.strip()}",
            entity_type="tour", entity_id=tour_id,
        )


def create_date_price(db, tour_id, data, actor, request=None):
    _require_tour(db, tour_id)
    o = TourDatePrice(tour_id=tour_id, **data.model_dump(exclude={"reason"}))
    db.add(o)
    _record_date_price_change(db, tour_id, actor, "create_date_price", None, _date_price_values(o), data.reason, request)
    db.commit()
    db.refresh(o)
    return _ser_date_price(o)


def update_date_price(db, tour_id, rid, data, actor, request=None):
    o = _child_or_404(db, TourDatePrice, rid, tour_id, "Date price")
    old = _date_price_values(o)
    for key, value in data.model_dump(exclude={"reason"}).items():
        setattr(o, key, value)
    _record_date_price_change(db, tour_id, actor, "update_date_price", old, _date_price_values(o), data.reason, request)
    db.commit()
    db.refresh(o)
    return _ser_date_price(o)


def delete_date_price(db, tour_id, rid, actor, request=None, reason: str | None = None):
    o = _child_or_404(db, TourDatePrice, rid, tour_id, "Date price")
    _record_date_price_change(db, tour_id, actor, "delete_date_price", _date_price_values(o), None, reason, request)
    db.delete(o)
    db.commit()


# optional activity
def _ser_activity(o: TourOptionalActivity) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "activity_name": o.activity_name, "description": o.description, "price_per_person": o.price_per_person, "child_price_per_person": o.child_price_per_person, "infant_price_per_person": o.infant_price_per_person, "pricing_mode": o.pricing_mode, "image": o.image, "category": o.category, "status": o.status, "commissionable": o.commissionable, "supplier_cost": o.supplier_cost, "created_at": o.created_at, "updated_at": o.updated_at}

_list_activities_fn, _create_activity_fn, _update_activity_fn, _delete_activity_fn = _simple_crud(TourOptionalActivity, _ser_activity)

def list_activities(db, tour_id): return _list_activities_fn(db, tour_id)
def create_activity(db, tour_id, data, actor, request=None): return _create_activity_fn(db, tour_id, data, actor, "create_optional_activity", request)
def update_activity(db, tour_id, rid, data, actor, request=None): return _update_activity_fn(db, tour_id, rid, data, actor, "update_optional_activity", "Activity", request)
def delete_activity(db, tour_id, rid, actor, request=None): return _delete_activity_fn(db, tour_id, rid, actor, "delete_optional_activity", "Activity", request)


# accommodation extra
def _ser_accommodation(o: TourAccommodationExtra) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "accommodation_name": o.accommodation_name, "description": o.description, "extra_price": o.extra_price, "price_type": o.price_type, "image": o.image or "", "category": o.category, "is_default": bool(o.is_default), "status": o.status, "commissionable": o.commissionable, "supplier_cost": o.supplier_cost, "created_at": o.created_at, "updated_at": o.updated_at}


def list_accommodations(db: Session, tour_id: int) -> list[dict]:
    _require_tour(db, tour_id)
    return [_ser_accommodation(o) for o in db.query(TourAccommodationExtra).filter(TourAccommodationExtra.tour_id == tour_id).all()]


def create_accommodation(db: Session, tour_id: int, data: AccommodationExtraPayload, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    payload = data.model_dump()
    payload["is_default"] = 1 if payload.pop("is_default") else 0
    o = TourAccommodationExtra(tour_id=tour_id, **payload)
    db.add(o)
    log_audit(db, actor=actor, action="create_accommodation_extra", entity_type="tour", entity_id=tour_id, request=request)
    db.commit()
    db.refresh(o)
    return _ser_accommodation(o)


def update_accommodation(db: Session, tour_id: int, extra_id: int, data: AccommodationExtraPayload, actor: User, request: Request | None = None) -> dict:
    o = _child_or_404(db, TourAccommodationExtra, extra_id, tour_id, "Accommodation extra")
    payload = data.model_dump()
    payload["is_default"] = 1 if payload.pop("is_default") else 0
    for key, value in payload.items():
        setattr(o, key, value)
    log_audit(db, actor=actor, action="update_accommodation_extra", entity_type="tour", entity_id=tour_id, request=request)
    db.commit()
    db.refresh(o)
    return _ser_accommodation(o)


def delete_accommodation(db: Session, tour_id: int, extra_id: int, actor: User, request: Request | None = None):
    o = _child_or_404(db, TourAccommodationExtra, extra_id, tour_id, "Accommodation extra")
    log_audit(db, actor=actor, action="delete_accommodation_extra", entity_type="tour", entity_id=tour_id, request=request)
    db.delete(o)
    db.commit()


# calendar
def _ser_calendar(o: TourCalendar) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "tour_date": o.tour_date, "start_date": o.start_date, "end_date": o.end_date, "available_seats": o.available_seats, "booked_seats": o.booked_seats, "status": o.status, "created_at": o.created_at, "updated_at": o.updated_at}


def list_calendar(db: Session, tour_id: int) -> list[dict]:
    _require_tour(db, tour_id)
    return [_ser_calendar(o) for o in db.query(TourCalendar).filter(TourCalendar.tour_id == tour_id).order_by(TourCalendar.tour_date).all()]


def _assert_calendar_date_is_unique(
    db: Session,
    tour_id: int,
    tour_date: datetime,
    *,
    exclude_calendar_id: int | None = None,
) -> None:
    """Keep one departure per tour and calendar day.

    The customer and admin booking flows select a departure by ``YYYY-MM-DD``.
    Allowing two TourCalendar rows for that same day makes a reschedule select
    an arbitrary row and makes the displayed capacity ambiguous. ``start_date``
    remains available for the departure's time of day.
    """
    query = db.query(TourCalendar).filter(
        TourCalendar.tour_id == tour_id,
        TourCalendar.tour_date_day == tour_date.date(),
    )
    if exclude_calendar_id is not None:
        query = query.filter(TourCalendar.id != exclude_calendar_id)
    if query.first():
        raise HTTPException(status_code=409, detail="A departure already exists for this tour on that date")


def create_calendar_entry(db: Session, tour_id: int, data: CalendarPayload, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    _assert_calendar_date_is_unique(db, tour_id, data.tour_date)
    o = TourCalendar(tour_id=tour_id, tour_date_day=data.tour_date.date(), **data.model_dump())
    db.add(o)
    log_audit(db, actor=actor, action="create_calendar_entry", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_calendar(o)


def update_calendar_entry(db: Session, tour_id: int, cal_id: int, data: CalendarPayload, actor: User, request: Request | None = None) -> dict:
    o = _child_or_404(db, TourCalendar, cal_id, tour_id, "Calendar entry")
    _assert_calendar_date_is_unique(db, tour_id, data.tour_date, exclude_calendar_id=cal_id)
    for key, value in data.model_dump().items():
        setattr(o, key, value)
    o.tour_date_day = data.tour_date.date()
    log_audit(db, actor=actor, action="update_calendar_entry", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_calendar(o)


def delete_calendar_entry(db: Session, tour_id: int, cal_id: int, actor: User, request: Request | None = None):
    o = _child_or_404(db, TourCalendar, cal_id, tour_id, "Calendar entry")
    log_audit(db, actor=actor, action="delete_calendar_entry", entity_type="tour", entity_id=tour_id, request=request)
    db.delete(o)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()


# unavailable dates
def _ser_unavailable(o: TourUnavailableDate) -> dict:
    return {"id": o.id, "tour_id": o.tour_id, "unavailable_date": o.unavailable_date, "reason": o.reason, "created_at": o.created_at, "updated_at": o.updated_at}


def list_unavailable_dates(db: Session, tour_id: int) -> list[dict]:
    _require_tour(db, tour_id)
    return [_ser_unavailable(o) for o in db.query(TourUnavailableDate).filter(TourUnavailableDate.tour_id == tour_id).order_by(TourUnavailableDate.unavailable_date).all()]


def create_unavailable_date(db: Session, tour_id: int, data, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    o = TourUnavailableDate(tour_id=tour_id, **data.model_dump())
    db.add(o)
    log_audit(db, actor=actor, action="create_unavailable_date", entity_type="tour", entity_id=tour_id, request=request)
    db.commit()
    db.refresh(o)
    return _ser_unavailable(o)


def delete_unavailable_date(db: Session, tour_id: int, date_id: int, actor: User, request: Request | None = None):
    o = _child_or_404(db, TourUnavailableDate, date_id, tour_id, "Unavailable date")
    log_audit(db, actor=actor, action="delete_unavailable_date", entity_type="tour", entity_id=tour_id, request=request)
    db.delete(o)
    db.commit()


# discounts
def _ser_discount(o: TourDiscount) -> dict:
    return {
        "id": o.id, "tour_id": o.tour_id, "category_id": o.category_id, "country_id": o.country_id,
        "tour_title": o.tour.title if o.tour else None,
        "category_name": o.category.category_name if o.category else None,
        "country_name": o.country.country_name if o.country else None,
        "discount_name": o.discount_name, "discount_code": o.discount_code,
        "assigned_customer_id": o.assigned_customer_id,
        "discount_type": o.discount_type, "discount_value": o.discount_value,
        "discount_scope": o.discount_scope, "start_date": o.start_date, "end_date": o.end_date,
        "usage_limit": o.usage_limit, "used_count": o.used_count,
        "minimum_booking_amount": o.minimum_booking_amount, "status": o.status,
        "funded_by": o.funded_by,
        "show_on_website": bool(o.show_on_website) if o.show_on_website is not None else True,
        "created_at": o.created_at, "updated_at": o.updated_at,
    }


def _validate_discount_assignee(db: Session, payload: dict) -> None:
    customer_id = payload.get("assigned_customer_id")
    if customer_id is None:
        return
    if not payload.get("discount_code"):
        raise HTTPException(status_code=422, detail="Customer assignment is only supported for manual promo codes")
    customer = db.query(Customer).filter(
        Customer.id == customer_id,
        Customer.user_id.isnot(None),
        Customer.status == "active",
        Customer.is_blocked.is_(False),
    ).first()
    if not customer:
        raise HTTPException(status_code=422, detail="Promo codes can only be assigned to an active customer account")


def _is_supplier_owned_discount(db: Session, discount: TourDiscount) -> bool:
    """Whether a discount belongs in the supplier's private workspace.

    The initial history author is authoritative because old admin-created
    discounts were sometimes persisted with ``funded_by=SUPPLIER``.  For
    imported rows without history, retain the legacy funded_by fallback.
    """
    from app.services.supplier_scope import is_supplier_user

    first = (
        db.query(TourDiscountHistory)
        .filter(
            TourDiscountHistory.discount_id == discount.id,
            TourDiscountHistory.version_number == 1,
        )
        .first()
    )
    if first and first.changed_by_user:
        return is_supplier_user(first.changed_by_user)
    return (discount.funded_by or "SUPPLIER").upper() != "TOURVAA"


def _discount_dates_overlap(
    start_date: datetime | None,
    end_date: datetime | None,
    other_start_date: datetime | None,
    other_end_date: datetime | None,
) -> bool:
    """Whether two inclusive validity windows overlap.

    A missing start/end date represents an open-ended window.  This is kept
    separate from the database query so the rule is identical for automatic
    discounts and promo codes, and is straightforward to test.
    """
    return (
        (start_date is None or other_end_date is None or start_date <= other_end_date)
        and (end_date is None or other_start_date is None or end_date >= other_start_date)
    )


def _discount_applies_to_tour(discount: TourDiscount, tour: Tour) -> bool:
    """Return whether a persisted discount can apply to ``tour``."""
    if discount.tour_id == tour.id or discount.discount_scope == "all_tours":
        return True
    if discount.discount_scope == "category":
        return bool(tour.category_id and discount.category_id == tour.category_id)
    if discount.discount_scope == "country":
        return bool(tour.country_id and discount.country_id == tour.country_id)
    return False


def _candidate_discount_applies_to_tour(
    *, scope: str, tour_id: int | None, category_id: int | None, country_id: int | None, tour: Tour
) -> bool:
    if tour_id == tour.id or scope == "all_tours":
        return True
    if scope == "category":
        return bool(tour.category_id and category_id == tour.category_id)
    if scope == "country":
        return bool(tour.country_id and country_id == tour.country_id)
    return False


def _discount_scopes_overlap(
    db: Session,
    *,
    scope: str,
    tour_id: int | None,
    category_id: int | None,
    country_id: int | None,
    existing: TourDiscount,
) -> bool:
    """Whether the candidate and an existing offer can affect one tour."""
    if scope == "all_tours" or existing.discount_scope == "all_tours":
        return True
    if tour_id:
        return _discount_applies_to_tour(existing, _require_tour(db, tour_id))
    if existing.tour_id:
        return _candidate_discount_applies_to_tour(
            scope=scope,
            tour_id=tour_id,
            category_id=category_id,
            country_id=country_id,
            tour=_require_tour(db, existing.tour_id),
        )
    if scope == existing.discount_scope == "category":
        return category_id == existing.category_id
    if scope == existing.discount_scope == "country":
        return country_id == existing.country_id
    # A category offer and a country offer overlap only when there is a tour
    # matching both targets.  Ask the database rather than rejecting two
    # otherwise unrelated campaigns.
    if {scope, existing.discount_scope} == {"category", "country"}:
        category = category_id if scope == "category" else existing.category_id
        country = country_id if scope == "country" else existing.country_id
        return bool(
            db.query(Tour.id)
            .filter(Tour.category_id == category, Tour.country_id == country)
            .first()
        )
    return False


def _assert_no_discount_overlap(
    db: Session,
    *,
    start_date: datetime | None,
    end_date: datetime | None,
    discount_code: str | None = None,
    scope: str,
    tour_id: int | None,
    category_id: int | None,
    country_id: int | None,
    funded_by: str,
    exclude_discount_id: int | None = None,
    exact_tour_only: bool = False,
    creator_user_id: int | None = None,
) -> None:
    """Prevent concurrent discounts of the same mode and commercial owner.

    Supplier and TourVaa offers remain separate intentional pricing stages:
    supplier discount -> markup -> TourVaa discount.  A portal user's
    duplicate check is further limited to offers originally created by that
    same user on that exact tour; ``funded_by`` alone is not authorship.
    Manual codes and automatic offers can overlap because checkout applies
    one entered code after the eligible automatic offers.
    """
    source = (funded_by or "SUPPLIER").upper()
    query = db.query(TourDiscount).filter(TourDiscount.status == "active")
    # A supplier manages offers for one of their own tours.  Do not reject
    # that offer because an unrelated supplier's tour/category/country offer
    # happens to use the same dates.  A tour belongs to one supplier, so the
    # exact tour ID also establishes the same-supplier boundary.
    if exact_tour_only:
        query = query.filter(TourDiscount.tour_id == tour_id)
    active_discounts = query.all()
    for existing in active_discounts:
        if exclude_discount_id is not None and existing.id == exclude_discount_id:
            continue
        if bool(existing.discount_code) != bool(discount_code):
            continue
        # Keep the business boundary explicit even when this helper is used
        # with a test/different query implementation.
        if exact_tour_only and existing.tour_id != tour_id:
            continue
        if exact_tour_only and creator_user_id is not None:
            first_history = (
                db.query(TourDiscountHistory)
                .filter(
                    TourDiscountHistory.discount_id == existing.id,
                    TourDiscountHistory.version_number == 1,
                )
                .first()
            )
            # An offer funded by a particular party is not necessarily
            # authored by the current portal user. Imported legacy rows
            # without a first-history author likewise cannot be attributed
            # to that user, so neither should block this new offer.
            if not first_history or first_history.changed_by != creator_user_id:
                continue
        if (existing.funded_by or "SUPPLIER").upper() != source:
            continue
        if not _discount_dates_overlap(start_date, end_date, existing.start_date, existing.end_date):
            continue
        if exact_tour_only or _discount_scopes_overlap(
            db,
            scope=scope,
            tour_id=tour_id,
            category_id=category_id,
            country_id=country_id,
            existing=existing,
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f'This discount overlaps the active discount "{existing.discount_name}" that you created for this tour. '
                    if exact_tour_only
                    else "This discount overlaps an active discount for the same tour or audience. "
                ) + (
                    "Choose a different date range."
                ),
            )


def list_discounts(db: Session, tour_id: int, supplier_only: bool = False) -> list[dict]:
    """Tour-scoped discounts, each tagged with added_by ("supplier"/"admin",
    or None for legacy rows with no creation history) from its version-1
    TourDiscountHistory row -- so the view-only Discount History table can
    show who added each discount."""
    from app.services.supplier_scope import is_supplier_user

    _require_tour(db, tour_id)
    discounts = db.query(TourDiscount).filter(TourDiscount.tour_id == tour_id).all()
    first_versions = {
        h.discount_id: h
        for h in db.query(TourDiscountHistory).filter(
            TourDiscountHistory.discount_id.in_([d.id for d in discounts] or [0]),
            TourDiscountHistory.version_number == 1,
        )
    }
    result = []
    for o in discounts:
        creator = first_versions[o.id].changed_by_user if o.id in first_versions else None
        added_by = None if creator is None else ("supplier" if is_supplier_user(creator) else "admin")
        # Supplier accounts may manage and audit only their own offers. A
        # TourVaa storefront offer is commercial/admin-only information and
        # never belongs in this list, even for legacy rows with the wrong
        # funded_by value.
        is_supplier_owned = added_by == "supplier" if added_by is not None else (o.funded_by or "SUPPLIER").upper() != "TOURVAA"
        if supplier_only and not is_supplier_owned:
            continue
        result.append({**_ser_discount(o), "added_by": added_by})
    return result


def _ser_discount_history(o: TourDiscountHistory) -> dict:
    return {
        "id": o.id, "discount_id": o.discount_id, "version_number": o.version_number,
        "change_type": o.change_type, "discount_type": o.discount_type, "discount_value": o.discount_value,
        "start_date": o.start_date, "end_date": o.end_date,
        "reason": o.reason,
        "changed_by": o.changed_by, "changed_by_name": o.changed_by_user.name if o.changed_by_user else None,
        "created_at": o.created_at,
    }


def _record_discount_version(db: Session, discount: TourDiscount, change_type: str, actor: User | None, reason: str | None = None) -> None:
    """Append-only history row snapshotting the discount's state right after
    a create/amend. The live TourDiscount row is still the one every pricing
    and display code path reads (_active_discount, storefront pricing, etc)
    -- this table exists so no change silently overwrites the prior state
    without a record of what it was and who changed it."""
    last_version = (
        db.query(TourDiscountHistory.version_number)
        .filter(TourDiscountHistory.discount_id == discount.id)
        .order_by(TourDiscountHistory.version_number.desc())
        .first()
    )
    db.add(TourDiscountHistory(
        discount_id=discount.id,
        version_number=(last_version[0] + 1) if last_version else 1,
        change_type=change_type,
        discount_name=discount.discount_name,
        discount_type=discount.discount_type,
        discount_value=discount.discount_value,
        start_date=discount.start_date,
        end_date=discount.end_date,
        reason=reason,
        changed_by=actor.id if actor else None,
    ))


def _amendment_change_type(change_kinds: list[str]) -> str:
    """Return a history label that always fits TourDiscountHistory.change_type.

    Joining both legacy labels produces
    ``validity_extended_percentage_changed`` (36 characters), while the
    persisted column is intentionally VARCHAR(30). Keep the individual audit
    labels for single-field amendments and use a concise combined label when
    both fields change in one request.
    """
    if len(change_kinds) > 1:
        return "validity_and_value_changed"
    return change_kinds[0] if change_kinds else "amended"


def list_discount_history(db: Session, disc_id: int) -> list[dict]:
    return [
        _ser_discount_history(o) for o in
        db.query(TourDiscountHistory)
        .filter(TourDiscountHistory.discount_id == disc_id)
        .order_by(TourDiscountHistory.version_number.desc())
        .all()
    ]


def list_discount_usage(db: Session, disc_id: int) -> dict:
    """Return booked redemptions for the admin audit view.

    Older discounts only have an aggregate ``used_count``.  We expose the
    difference explicitly instead of guessing who used those historical
    redemptions from mutable booking fields.
    """
    discount = db.query(TourDiscount).filter(TourDiscount.id == disc_id).first()
    if not discount:
        raise HTTPException(status_code=404, detail="Discount not found")

    redemptions = (
        db.query(TourDiscountRedemption)
        .options(joinedload(TourDiscountRedemption.booking))
        .filter(TourDiscountRedemption.discount_id == disc_id)
        .order_by(TourDiscountRedemption.applied_at.desc(), TourDiscountRedemption.id.desc())
        .all()
    )
    items = []
    for redemption in redemptions:
        booking = redemption.booking
        if not booking:
            continue
        customer_name = booking.customer.full_name if booking.customer else None
        agent_name = booking.agent.agent_name if booking.agent else None
        items.append({
            "id": redemption.id,
            "booking_id": booking.id,
            "booking_code": booking.booking_code,
            "booking_source": booking.booking_source,
            "customer_name": customer_name,
            "agent_name": agent_name,
            "discount_amount": redemption.discount_amount,
            "currency": redemption.currency,
            "applied_at": redemption.applied_at,
            "booking_status": booking.booking_status,
        })
    tracked_count = len(items)
    return {
        "items": items,
        "tracked_count": tracked_count,
        "used_count": discount.used_count or 0,
        "unattributed_historical_count": max(0, (discount.used_count or 0) - tracked_count),
    }


def create_discount(db: Session, tour_id: int, data: DiscountPayload, actor: User, request: Request | None = None) -> dict:
    _require_tour(db, tour_id)
    data.discount_code = data.discount_code.strip().upper() if data.discount_code else None
    if data.discount_code:
        existing = db.query(TourDiscount).filter(func.upper(TourDiscount.discount_code) == data.discount_code).first()
        if existing:
            raise HTTPException(status_code=409, detail="Discount code already exists")
    payload = data.model_dump()
    _validate_discount_assignee(db, payload)
    from app.services.supplier_scope import is_supplier_user
    # Ownership determines the calculation stage; never trust the hidden
    # client field (the UI historically sent SUPPLIER for admin discounts).
    payload["funded_by"] = "SUPPLIER" if is_supplier_user(actor) else "TOURVAA"
    if data.status == "active":
        _assert_no_discount_overlap(
            db,
            start_date=data.start_date,
            end_date=data.end_date,
            discount_code=data.discount_code,
            scope=data.discount_scope,
            tour_id=tour_id,
            category_id=data.category_id,
            country_id=data.country_id,
            funded_by=payload["funded_by"],
            exact_tour_only=True,
            creator_user_id=actor.id,
        )
    o = TourDiscount(tour_id=tour_id, **payload)
    db.add(o)
    db.flush()
    _record_discount_version(db, o, "created", actor)
    log_audit(db, actor=actor, action="create_discount", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_discount(o)


def update_discount(db: Session, tour_id: int, disc_id: int, data: DiscountPayload, actor: User, request: Request | None = None) -> dict:
    """Full edit of every field (name, code, type, value, dates, min amount,
    status -- including reactivating an inactive discount by setting status
    back to "active"), same as every other tour sub-resource's update
    endpoint. Still recorded as a new TourDiscountHistory version so the
    audit trail (list_discount_history) keeps showing what changed and when,
    it's just no longer restricted to only value/end-date like amend_discount
    below (kept for any existing callers, but the UI now uses this instead)."""
    o = _child_or_404(db, TourDiscount, disc_id, tour_id, "Discount")
    data.discount_code = data.discount_code.strip().upper() if data.discount_code else None
    if data.discount_code and data.discount_code != o.discount_code:
        existing = db.query(TourDiscount).filter(func.upper(TourDiscount.discount_code) == data.discount_code, TourDiscount.id != disc_id).first()
        if existing:
            raise HTTPException(status_code=409, detail="Discount code already exists")
    original_funded_by = o.funded_by
    if data.status == "active":
        from app.services.supplier_scope import is_supplier_user
        _assert_no_discount_overlap(
            db,
            start_date=data.start_date,
            end_date=data.end_date,
            discount_code=data.discount_code,
            scope=data.discount_scope,
            tour_id=tour_id,
            category_id=data.category_id,
            country_id=data.country_id,
            funded_by=original_funded_by,
            exclude_discount_id=disc_id,
            exact_tour_only=True,
            creator_user_id=actor.id,
        )
    payload = data.model_dump()
    if "assigned_customer_id" not in data.model_fields_set:
        payload["assigned_customer_id"] = o.assigned_customer_id
    _validate_discount_assignee(db, payload)
    for key, value in payload.items():
        setattr(o, key, value)
    # Editing a discount cannot silently transfer it between the supplier
    # and Tourvaa calculation stages.
    o.funded_by = original_funded_by
    _record_discount_version(db, o, "edited", actor)
    log_audit(db, actor=actor, action="update_discount", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_discount(o)


def amend_discount(db: Session, tour_id: int, disc_id: int, data: DiscountAmendment, actor: User, request: Request | None = None) -> dict:
    """Superseded by update_discount above for the admin/supplier UI, kept
    for any existing callers -- only a percentage/value change and/or a
    later end date are allowed here, and every amendment is recorded as a
    new TourDiscountHistory version (see _record_discount_version) rather
    than silently overwriting the original record."""
    o = _child_or_404(db, TourDiscount, disc_id, tour_id, "Discount")
    change_kinds = []
    if data.new_end_date is not None:
        if o.end_date is not None and data.new_end_date < o.end_date:
            raise HTTPException(status_code=400, detail="New end date must be later than the current end date")
        if o.end_date is None or data.new_end_date > o.end_date:
            o.end_date = data.new_end_date
            change_kinds.append("validity_extended")
    if data.new_discount_value is not None:
        if o.discount_type == "percentage" and data.new_discount_value > 100:
            raise HTTPException(status_code=400, detail="A percentage discount_value cannot exceed 100")
        if float(o.discount_value) != data.new_discount_value:
            o.discount_value = data.new_discount_value
            change_kinds.append("percentage_changed")
    if not change_kinds:
        raise HTTPException(status_code=400, detail="Change the discount value or extend the end date")
    if o.status == "active":
        from app.services.supplier_scope import is_supplier_user
        _assert_no_discount_overlap(
            db,
            start_date=o.start_date,
            end_date=data.new_end_date if data.new_end_date is not None else o.end_date,
            discount_code=o.discount_code,
            scope=o.discount_scope,
            tour_id=tour_id,
            category_id=o.category_id,
            country_id=o.country_id,
            funded_by=o.funded_by,
            exclude_discount_id=disc_id,
            exact_tour_only=True,
            creator_user_id=actor.id,
        )
    _record_discount_version(db, o, _amendment_change_type(change_kinds), actor, reason=data.reason)
    log_audit(db, actor=actor, action="amend_discount", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_discount(o)


def deactivate_discount(db: Session, tour_id: int, disc_id: int, actor: User, reason: str | None = None, request: Request | None = None) -> dict:
    """Soft-delete: flips status to inactive so it stops applying to new
    bookings, without touching the row or its history -- a discount that has
    already been used (TourDiscount.used_count > 0, or referenced by a real
    booking's discount_amount) must keep existing so past bookings' price
    breakdowns still resolve correctly. Re-activation is handled through the
    normal audited update endpoint."""
    o = _child_or_404(db, TourDiscount, disc_id, tour_id, "Discount")
    if o.status == "inactive":
        raise HTTPException(status_code=409, detail="This discount is already inactive")
    o.status = "inactive"
    _record_discount_version(db, o, "deactivated", actor, reason=reason)
    log_audit(db, actor=actor, action="deactivate_discount", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_discount(o)


# group-size discount tiers (supplier-defined, scoped to the whole Tour --
# see models.tours.TourGroupDiscountTier and services.bookings._resolve_group_discount)
def _ser_group_discount_tier(o: TourGroupDiscountTier) -> dict:
    return {
        "id": o.id, "tour_id": o.tour_id, "min_pax": o.min_pax, "max_pax": o.max_pax,
        "discount_type": o.discount_type, "discount_value": o.discount_value, "status": o.status,
        "funded_by": o.funded_by,
        "created_at": o.created_at, "updated_at": o.updated_at,
    }


def _assert_no_tier_overlap(db: Session, tour_id: int, min_pax: int, max_pax: int, exclude_id: int | None = None):
    query = db.query(TourGroupDiscountTier).filter(
        TourGroupDiscountTier.tour_id == tour_id,
        TourGroupDiscountTier.status == "active",
        TourGroupDiscountTier.min_pax <= max_pax,
        TourGroupDiscountTier.max_pax >= min_pax,
    )
    if exclude_id is not None:
        query = query.filter(TourGroupDiscountTier.id != exclude_id)
    if query.first():
        raise HTTPException(status_code=409, detail="This traveller-count range overlaps an existing group discount tier for this tour")


def list_group_discount_tiers(db: Session, tour_id: int) -> list[dict]:
    _require_tour(db, tour_id)
    return [_ser_group_discount_tier(o) for o in db.query(TourGroupDiscountTier).filter(TourGroupDiscountTier.tour_id == tour_id).order_by(TourGroupDiscountTier.min_pax.asc()).all()]


def create_group_discount_tier(db: Session, tour_id: int, data: GroupDiscountTierPayload, actor: User, request: Request | None = None) -> dict:
    # Group Discount is discontinued -- existing tiers on already-configured
    # tours keep working (see services.bookings._resolve_group_discount) so
    # historical pricing/commission math is untouched, but no new tier may
    # be created.
    raise HTTPException(status_code=410, detail="Group discount is no longer available. Use a tour discount instead.")


def update_group_discount_tier(db: Session, tour_id: int, tier_id: int, data: GroupDiscountTierPayload, actor: User, request: Request | None = None) -> dict:
    o = _child_or_404(db, TourGroupDiscountTier, tier_id, tour_id, "Group discount tier")
    if data.status == "active":
        _assert_no_tier_overlap(db, tour_id, data.min_pax, data.max_pax, exclude_id=tier_id)
    for key, value in data.model_dump().items():
        setattr(o, key, value)
    log_audit(db, actor=actor, action="update_group_discount_tier", entity_type="tour", entity_id=tour_id, request=request)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()
    db.refresh(o)
    return _ser_group_discount_tier(o)


def delete_group_discount_tier(db: Session, tour_id: int, tier_id: int, actor: User, request: Request | None = None):
    o = _child_or_404(db, TourGroupDiscountTier, tier_id, tour_id, "Group discount tier")
    log_audit(db, actor=actor, action="delete_group_discount_tier", entity_type="tour", entity_id=tour_id, request=request)
    db.delete(o)
    maybe_resubmit_for_review(db, tour_id, actor)
    db.commit()


# global discounts (all scopes: tour / category / country / all_tours)
def _validate_discount_scope(data) -> None:
    if data.discount_scope == "tour" and not data.tour_id:
        raise HTTPException(status_code=400, detail="tour_id is required for a tour-scoped discount")
    if data.discount_scope == "category" and not data.category_id:
        raise HTTPException(status_code=400, detail="category_id is required for a category-scoped discount")
    if data.discount_scope == "country" and not data.country_id:
        raise HTTPException(status_code=400, detail="country_id is required for a country-scoped discount")


def list_all_discounts(db: Session, scope: str = "", search: str = "") -> list[dict]:
    query = db.query(TourDiscount).options(
        joinedload(TourDiscount.tour),
        joinedload(TourDiscount.category),
        joinedload(TourDiscount.country),
    )
    if scope:
        query = query.filter(TourDiscount.discount_scope == scope)
    if search:
        pattern = f"%{search.strip()}%"
        query = query.filter(
            or_(TourDiscount.discount_name.ilike(pattern), TourDiscount.discount_code.ilike(pattern))
        )
    return [_ser_discount(o) for o in query.order_by(TourDiscount.id.desc()).all()]


def create_global_discount(db: Session, data, actor: User, request: Request | None = None) -> dict:
    _validate_discount_scope(data)
    data.discount_code = data.discount_code.strip().upper() if data.discount_code else None
    if data.tour_id:
        _require_tour(db, data.tour_id)
    if data.discount_code:
        existing = db.query(TourDiscount).filter(func.upper(TourDiscount.discount_code) == data.discount_code).first()
        if existing:
            raise HTTPException(status_code=409, detail="Discount code already exists")
    payload = data.model_dump()
    _validate_discount_assignee(db, payload)
    payload["funded_by"] = "TOURVAA"
    if data.status == "active":
        _assert_no_discount_overlap(
            db,
            start_date=data.start_date,
            end_date=data.end_date,
            discount_code=data.discount_code,
            scope=data.discount_scope,
            tour_id=data.tour_id,
            category_id=data.category_id,
            country_id=data.country_id,
            funded_by=payload["funded_by"],
        )
    o = TourDiscount(**payload)
    db.add(o)
    db.flush()
    _record_discount_version(db, o, "created", actor)
    log_audit(db, actor=actor, action="create_discount", entity_type="discount", entity_id=0, request=request)
    db.commit()
    db.refresh(o)
    return _ser_discount(o)


def amend_global_discount(db: Session, discount_id: int, data: DiscountAmendment, actor: User, request: Request | None = None) -> dict:
    o = db.query(TourDiscount).filter(TourDiscount.id == discount_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Discount not found")
    change_kinds = []
    if data.new_end_date is not None:
        if o.end_date is not None and data.new_end_date < o.end_date:
            raise HTTPException(status_code=400, detail="New end date must be later than the current end date")
        if o.end_date is None or data.new_end_date > o.end_date:
            o.end_date = data.new_end_date
            change_kinds.append("validity_extended")
    if data.new_discount_value is not None:
        if o.discount_type == "percentage" and data.new_discount_value > 100:
            raise HTTPException(status_code=400, detail="A percentage discount_value cannot exceed 100")
        if float(o.discount_value) != data.new_discount_value:
            o.discount_value = data.new_discount_value
            change_kinds.append("percentage_changed")
    if not change_kinds:
        raise HTTPException(status_code=400, detail="Change the discount value or extend the end date")
    if o.status == "active":
        _assert_no_discount_overlap(
            db,
            start_date=o.start_date,
            end_date=data.new_end_date if data.new_end_date is not None else o.end_date,
            discount_code=o.discount_code,
            scope=o.discount_scope,
            tour_id=o.tour_id,
            category_id=o.category_id,
            country_id=o.country_id,
            funded_by=o.funded_by,
            exclude_discount_id=discount_id,
        )
    _record_discount_version(db, o, _amendment_change_type(change_kinds), actor, reason=data.reason)
    log_audit(db, actor=actor, action="amend_discount", entity_type="discount", entity_id=discount_id, request=request)
    db.commit()
    db.refresh(o)
    return _ser_discount(o)


def update_global_discount(db: Session, discount_id: int, data: GlobalDiscountPayload, actor: User, request: Request | None = None) -> dict:
    """Full edit counterpart to update_discount (tour-scoped) for the
    top-level /admin/discounts page -- every field including scope/status,
    same "still recorded as a history version, no longer restricted to
    value/end-date only" reasoning."""
    o = db.query(TourDiscount).filter(TourDiscount.id == discount_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Discount not found")
    _validate_discount_scope(data)
    data.discount_code = data.discount_code.strip().upper() if data.discount_code else None
    if data.tour_id:
        _require_tour(db, data.tour_id)
    if data.discount_code and data.discount_code != o.discount_code:
        existing = db.query(TourDiscount).filter(func.upper(TourDiscount.discount_code) == data.discount_code, TourDiscount.id != discount_id).first()
        if existing:
            raise HTTPException(status_code=409, detail="Discount code already exists")
    original_funded_by = o.funded_by
    if data.status == "active":
        _assert_no_discount_overlap(
            db,
            start_date=data.start_date,
            end_date=data.end_date,
            discount_code=data.discount_code,
            scope=data.discount_scope,
            tour_id=data.tour_id,
            category_id=data.category_id,
            country_id=data.country_id,
            funded_by=original_funded_by,
            exclude_discount_id=discount_id,
        )
    payload = data.model_dump()
    if "assigned_customer_id" not in data.model_fields_set:
        payload["assigned_customer_id"] = o.assigned_customer_id
    _validate_discount_assignee(db, payload)
    for key, value in payload.items():
        setattr(o, key, value)
    o.funded_by = original_funded_by
    _record_discount_version(db, o, "edited", actor)
    log_audit(db, actor=actor, action="update_discount", entity_type="discount", entity_id=discount_id, request=request)
    db.commit()
    db.refresh(o)
    return _ser_discount(o)


def deactivate_global_discount(db: Session, discount_id: int, actor: User, reason: str | None = None, request: Request | None = None) -> dict:
    """Soft-delete counterpart to deactivate_discount (tour-scoped) for the
    top-level /admin/discounts page."""
    o = db.query(TourDiscount).filter(TourDiscount.id == discount_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Discount not found")
    if o.status == "inactive":
        raise HTTPException(status_code=409, detail="This discount is already inactive")
    o.status = "inactive"
    _record_discount_version(db, o, "deactivated", actor, reason=reason)
    log_audit(db, actor=actor, action="deactivate_discount", entity_type="discount", entity_id=discount_id, request=request)
    db.commit()
    db.refresh(o)
    return _ser_discount(o)


# price calculation
def calculate_price(db: Session, tour_id: int, req: PriceCalculationRequest) -> dict:
    """Tour-detail/tour-builder price preview -- a thin wrapper around
    services.bookings._price_booking, the SAME calculator real checkout uses,
    so this preview can never again show a different total than what a
    customer is actually charged. This function used to independently
    reimplement the same math and had drifted: it was missing group
    discounts, date-price overrides, infant pricing, the single-traveller
    supplement, per-passenger-type activity pricing, the cost-plus/
    non-commissionable addon distinction, and the gateway fee (it only ever
    added tax + a flat service_fee). The response shape below is kept
    IDENTICAL to that old implementation's so no caller needs to change --
    only the numbers backing it are now guaranteed correct.

    Accommodation extras are intentionally NOT forwarded to _price_booking:
    booking-time accommodation selection is out of scope for launch and
    _price_booking hard-rejects any accommodations payload (see
    services.bookings._price_booking) -- previewing a price for something
    that can't actually be booked would be misleading, so
    accommodation_extra_ids is accepted for API compatibility but ignored.
    """
    from app.models.tours import TourDiscount as _TourDiscount
    from app.schemas.bookings import BookingAddonPayload, BookingCreate
    from app.services.bookings import _price_booking
    from app.services.discounts import find_best_discount_row

    tour = _require_tour(db, tour_id)

    booking_data = BookingCreate(
        customer_id=0,  # preview only -- _price_booking never reads customer_id
        tour_id=tour_id,
        tour_date=req.tour_date.isoformat() if req.tour_date else "",
        tour_start_date=req.tour_date.isoformat() if req.tour_date else None,
        tour_end_date=req.tour_end_date.isoformat() if req.tour_end_date else None,
        adults_count=req.adults_count,
        children_count=req.children_count,
        no_of_adults=req.adults_count,
        no_of_children=req.children_count,
        no_of_infants=req.no_of_infants,
        no_of_rooms=req.no_of_rooms,
        promo_code=req.promo_code,
        optional_activities=[BookingAddonPayload(id=i, quantity=1) for i in req.optional_activity_ids],
        extensions=[BookingAddonPayload(id=i, quantity=1) for i in req.tour_extension_ids],
    )
    pricing_details: dict = {}
    (
        _tour, _calendar, adults, children, _total_travellers, currency, base_amount,
        activity_total, accommodation_total, extension_total, discount_amount, tax, surcharge,
        final, activity_rows, accommodation_rows, extension_rows, slab, _group_tier,
        _group_discount_amount, _group_discount_funded_by, _promo_discount_funded_by,
        service_fee, gateway_fee, _non_commissionable_addon_total, _cost_plus_customer_total,
        _cost_plus_supplier_total,
    ) = _price_booking(db, booking_data, pricing_details=pricing_details)

    # Customer unit prices exactly as charged (markup and any date override
    # included), straight from _price_booking.
    adult_unit = float(pricing_details["adult_unit_price"])
    child_unit = float(pricing_details["child_unit_price"])

    # Display-only discount metadata (name/code/type/value) -- purely
    # descriptive, doesn't affect discount_amount above, which already came
    # from _price_booking's single authoritative calculation.
    discount_info = None
    if float(discount_amount) > 0:
        row: _TourDiscount | None = None
        if req.promo_code and req.promo_code.strip():
            row = db.query(_TourDiscount).filter(func.upper(_TourDiscount.discount_code) == req.promo_code.strip().upper(), _TourDiscount.status == "active").first()
        else:
            row = find_best_discount_row(db, tour)
        if row:
            discount_info = {
                "id": row.id,
                "name": row.discount_name,
                "code": row.discount_code,
                "type": row.discount_type,
                "value": float(row.discount_value),
                "amount": float(discount_amount),
            }

    subtotal = float(base_amount + activity_total + accommodation_total + extension_total)
    return {
        "currency": currency,
        "adults_count": adults,
        "children_count": children,
        "adult_unit_price": adult_unit,
        "child_unit_price": child_unit,
        "adult_price": adult_unit * adults,
        "child_price": child_unit * children,
        "base_price": float(base_amount),
        "optional_activity_total": float(activity_total),
        "accommodation_extra_total": float(accommodation_total),
        "tour_extension_total": float(extension_total),
        "subtotal": subtotal,
        "discount_amount": float(discount_amount),
        "discount": discount_info,
        "tax_amount": float(tax),
        "service_fee": float(service_fee),
        "final_total": float(final),
        "price_breakdown": {
            "activities": [{"id": row.id, "name": row.activity_name, "amount": float(total)} for row, _qty, _unit, total in activity_rows],
            "accommodations": [{"id": row.id, "name": row.accommodation_name, "amount": float(total)} for row, _qty, _unit, total in accommodation_rows],
            "extensions": [{"id": row.id, "title": row.extension_title, "amount": float(total)} for row, _qty, _unit, total in extension_rows],
        },
    }

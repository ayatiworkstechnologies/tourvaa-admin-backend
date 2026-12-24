import secrets
from datetime import datetime
from datetime import timedelta
from typing import Optional

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.models.checkout import CheckoutSession
from app.schemas.checkout import CheckoutConfirm, CheckoutStart, CheckoutUpdate
from app.utils.money import as_aware_utc, money, money_str, utcnow
from app.models.users import User

SESSION_TTL_HOURS = 24


def _key() -> str:
    return secrets.token_urlsafe(40)


def _ensure_session_owner(s: CheckoutSession, current_user: Optional[User]) -> None:
    """Once a checkout session is claimed by a user, only that same user may view/mutate/confirm it."""
    if s.user_id and (not current_user or current_user.id != s.user_id):
        raise HTTPException(status_code=403, detail="Checkout session access denied")


def _ensure_session_not_expired(s: CheckoutSession) -> None:
    """Reject an expired session before it can be resumed or mutated."""
    if s.expires_at and as_aware_utc(s.expires_at) <= utcnow():
        raise HTTPException(status_code=410, detail="Checkout session has expired")


def _bind_session_identity(db: Session, s: CheckoutSession, current_user: Optional[User]) -> None:
    """Attach an authenticated owner and their Customer record together."""
    if not current_user:
        return
    if not s.user_id:
        s.user_id = current_user.id
    if s.user_id == current_user.id and not s.customer_id:
        from app.models.customers import Customer
        customer = db.query(Customer).filter(Customer.user_id == current_user.id).first()
        if customer:
            s.customer_id = customer.id


def _serialize(s: CheckoutSession) -> dict:
    return {
        "id": s.id,
        "session_key": s.session_key,
        "user_id": s.user_id,
        "customer_id": s.customer_id,
        "tour_id": s.tour_id,
        "tour_calendar_id": s.tour_calendar_id,
        "step": s.step,
        "status": s.status,
        "data": s.data,
        "booking_id": s.booking_id,
        "expires_at": s.expires_at,
        "created_at": s.created_at,
        "updated_at": s.updated_at,
    }


def _confirmation_promo_code(body: CheckoutConfirm, session_data: dict) -> str | None:
    """Honor an explicit removal instead of reviving a code saved earlier."""
    if "promo_code" in body.model_fields_set:
        return body.promo_code
    return session_data.get("promo_code")


def list_sessions(db: Session, page: int = 1, limit: int = 20, status: str = "") -> dict:
    from math import ceil

    query = db.query(CheckoutSession)
    if status:
        query = query.filter(CheckoutSession.status == status)
    query = query.order_by(CheckoutSession.id.desc())
    total = query.count()
    rows = query.offset((page - 1) * limit).limit(limit).all()
    items = [
        {
            "id": row.id,
            "session_key": row.session_key,
            "user_id": row.user_id,
            "customer_id": row.customer_id,
            "tour_id": row.tour_id,
            "step": row.step,
            "status": row.status,
            "booking_id": row.booking_id,
            "expires_at": row.expires_at,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
        for row in rows
    ]
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": max(1, ceil(total / limit))}


def start_session(db: Session, body: CheckoutStart, current_user: Optional[User]) -> dict:
    # If a session_key was provided (guest resumed after login), reuse that session
    if body.session_key:
        existing = db.query(CheckoutSession).filter(CheckoutSession.session_key == body.session_key).first()
        if existing and existing.status == "active":
            _ensure_session_not_expired(existing)
            _ensure_session_owner(existing, current_user)
            if body.tour_id != existing.tour_id:
                raise HTTPException(status_code=409, detail="Checkout session belongs to a different tour")
            _bind_session_identity(db, existing, current_user)
            db.commit()
            db.refresh(existing)
            return _serialize(existing)

    session = CheckoutSession(
        session_key=_key(),
        tour_id=body.tour_id,
        tour_calendar_id=body.tour_calendar_id,
        step="travellers",
        status="active",
        data={"travel_date": body.travel_date} if body.travel_date else {},
        expires_at=utcnow() + timedelta(hours=SESSION_TTL_HOURS),
    )
    if current_user:
        session.user_id = current_user.id
        from app.models.customers import Customer
        customer = db.query(Customer).filter(Customer.user_id == current_user.id).first()
        if customer:
            session.customer_id = customer.id

    db.add(session)
    db.commit()
    db.refresh(session)
    return _serialize(session)


def get_session(db: Session, session_key: str, current_user: Optional[User]) -> dict:
    s = db.query(CheckoutSession).filter(CheckoutSession.session_key == session_key).first()
    if not s:
        raise HTTPException(status_code=404, detail="Checkout session not found")
    if s.status == "abandoned":
        raise HTTPException(status_code=410, detail="Checkout session has been abandoned")
    _ensure_session_not_expired(s)
    _ensure_session_owner(s, current_user)
    # Attach user to session if they just logged in
    _bind_session_identity(db, s, current_user)
    db.commit()
    db.refresh(s)
    return _serialize(s)


def update_session(db: Session, session_key: str, body: CheckoutUpdate, current_user: Optional[User]) -> dict:
    s = db.query(CheckoutSession).filter(CheckoutSession.session_key == session_key).first()
    if not s or s.status != "active":
        raise HTTPException(status_code=404, detail="Active checkout session not found")
    _ensure_session_not_expired(s)
    _ensure_session_owner(s, current_user)

    if body.step:
        s.step = body.step
    if body.data is not None:
        # Always build a fresh dict (never mutate s.data in place): when
        # s.data is already non-empty, `s.data or {}` returns that same
        # object, so `s.data = existing` re-assigns the identical object and
        # SQLAlchemy's change tracking on the JSON column never sees a
        # difference - the update silently never gets persisted.
        incoming = dict(body.data)
        # The departure can change after the session was started (the customer
        # picks/changes the date on step 1); keep the session column in sync so
        # confirm_session books the date actually chosen, not the initial one.
        if "tour_calendar_id" in incoming:
            calendar_id = incoming.pop("tour_calendar_id")
            if calendar_id in (None, ""):
                s.tour_calendar_id = None
            else:
                try:
                    s.tour_calendar_id = int(calendar_id)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=422, detail="tour_calendar_id must be an integer")
                from app.models.tours import TourCalendar
                departure = db.query(TourCalendar).filter(TourCalendar.id == s.tour_calendar_id).first()
                if not departure or departure.tour_id != s.tour_id:
                    raise HTTPException(status_code=422, detail="tour_calendar_id does not belong to this tour")
        existing = dict(s.data or {})
        existing.update(incoming)
        s.data = existing
    _bind_session_identity(db, s, current_user)

    db.commit()
    db.refresh(s)
    return _serialize(s)


def confirm_session(db: Session, session_key: str, body: CheckoutConfirm, current_user: User, request=None) -> dict:
    s = db.query(CheckoutSession).filter(CheckoutSession.session_key == session_key).with_for_update().first()
    if not s:
        raise HTTPException(status_code=404, detail="Active checkout session not found")
    if s.status == "completed" and s.booking_id:
        raise HTTPException(status_code=409, detail="Checkout session has already been confirmed")
    if s.status != "active":
        raise HTTPException(status_code=409, detail="Checkout session confirmation is already in progress")
    _ensure_session_not_expired(s)
    _ensure_session_owner(s, current_user)
    if not s.tour_id:
        raise HTTPException(status_code=400, detail="No tour selected in this checkout session")
    if not s.customer_id:
        raise HTTPException(status_code=400, detail="Customer identity not resolved - please log in first")

    from app.services.bookings import create_booking
    from app.schemas.bookings import BookingAddonPayload, BookingCreate, BookingTravellerPayload

    payload = s.data or {}
    travellers_raw = payload.get("travellers", [])
    try:
        travellers = [BookingTravellerPayload(**t) for t in travellers_raw]
    except ValidationError as exc:
        message = next(
            (error["msg"] for error in exc.errors() if error["loc"] == ("landline",)),
            "Check the saved traveller details and try again.",
        )
        raise HTTPException(status_code=422, detail=message.removeprefix("Value error, ")) from exc
    adults = int(payload.get("adults") or 1)
    children = int(payload.get("children") or 0)

    if body.payment_type == "partial":
        travel_date = payload.get("travel_date")
        try:
            selected_date = datetime.fromisoformat(str(travel_date)).date()
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Choose a valid travel date before paying a deposit")
        from app.services.tour_availability import customer_deposit_eligibility
        deposit = customer_deposit_eligibility(db, s.tour_id, selected_date)
        if not deposit["eligible"] or not (
            deposit.get("deposit_percentage") or deposit.get("booking_deposit")
        ):
            raise HTTPException(status_code=400, detail="A deposit is no longer available for this departure; full payment is required")

    # Persist an atomic claim before create_booking(), which currently owns
    # and commits its own transaction. A second request sees this state and
    # cannot create another booking for the same session.
    s.status = "confirming"
    db.commit()
    db.refresh(s)

    def _addons(raw_list):
        return [BookingAddonPayload(**a) if isinstance(a, dict) else BookingAddonPayload(id=int(a)) for a in (raw_list or [])]

    booking_data = BookingCreate(
        tour_id=s.tour_id,
        tour_calendar_id=s.tour_calendar_id,
        tour_date=payload.get("travel_date") or None,
        tour_start_date=payload.get("travel_date") or None,
        customer_id=s.customer_id,
        no_of_adults=adults,
        no_of_children=children,
        adults_count=adults,
        children_count=children,
        travellers=travellers,
        optional_activities=_addons(payload.get("optional_activities", [])),
        accommodations=_addons(payload.get("accommodations", [])),
        extensions=_addons(payload.get("extensions", [])),
        notes=body.notes or payload.get("notes"),
        promo_code=_confirmation_promo_code(body, payload),
        booking_source="customer",
        display_currency=body.display_currency,
        payment_type=body.payment_type,
        affiliate_ref_code=body.affiliate_ref_code,
        agreed_terms=body.agreed_terms,
        agreed_cancellation_policy=body.agreed_cancellation_policy,
    )

    try:
        # Preserve server-side cookie attribution through the checkout-session
        # boundary. Previously this request was dropped, so customer bookings
        # could never use create_booking's attribution-cookie fallback.
        booking = create_booking(db, booking_data, actor=current_user, request=request)
    except Exception:
        s.status = "active"
        db.commit()
        raise
    s.booking_id = booking["id"]
    s.status = "completed"
    s.step = "payment"
    db.commit()
    db.refresh(s)

    # Calculate the first charge from the persisted booking and the same
    # backend rule the payment gateway will enforce.  This is deliberately
    # returned to the browser instead of recalculating a deposit from stale
    # eligibility state after the booking has been created.
    selected_payment_amount = money(booking["amount_pending"])
    if body.payment_type == "partial":
        from app.models.bookings import Booking
        from app.routers.payments_gateway import _minimum_deposit_amount

        booking_row = db.query(Booking).filter(Booking.id == booking["id"]).first()
        selected_payment_amount = _minimum_deposit_amount(db, booking_row) if booking_row else selected_payment_amount
        # Price/deposit changes after the initial eligibility check must not
        # reject an operation that has already created a booking. Returning
        # the authoritative full balance lets the payment step complete it.
        if selected_payment_amount >= money(booking["amount_pending"]):
            selected_payment_amount = money(booking["amount_pending"])

    booking["selected_payment_amount"] = money_str(selected_payment_amount)
    return {"session": _serialize(s), "booking": booking}

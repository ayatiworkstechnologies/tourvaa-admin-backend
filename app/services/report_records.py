"""Manual reconciliation notes are append-only and separate from settlement."""
from fastapi import HTTPException
from sqlalchemy import and_, exists, func, or_

from app.models.affiliate_tracking import AffiliateConversion
from app.models.agents import Agent

from app.models.audit import AuditLog
from app.models.bookings import Booking
from app.services.audit import log_audit

PARTIES = ("supplier", "agent", "affiliate", "customer")


def is_back_office(actor):
    from app.auth.security import get_portal_for_role

    slug = getattr(getattr(actor, "role", None), "slug", "")
    return bool(slug and slug.lower() != "agent" and get_portal_for_role(slug) == "admin")


def eligible_report_agent():
    return and_(Agent.status == "active", Agent.approval_status == "approved")


def eligible_report_bookings(audience):
    """Use the same eligibility for report totals, detail, exports and status writes."""
    offline_reservation = and_(
        Booking.booking_source == "agent",
        Booking.agent_payment_method.in_(("pay_later", "credit", "bank_transfer")),
    )
    conditions = [
        getattr(Booking, f"{audience}_id").isnot(None),
        Booking.booking_status.notin_(("draft", "cancelled", "declined", "expired", "refunded")),
        Booking.payment_status.notin_(("refunded", "failed", "voided", "abandoned")),
        or_(Booking.cancellation_source.is_(None), Booking.cancellation_source != "customer_unpaid_removed"),
        or_(Booking.booking_status != "pending_payment",
            Booking.payment_status.notin_(("pending", "unpaid")), offline_reservation),
    ]
    if audience == "agent":
        conditions.extend((Booking.booking_source == "agent", Booking.agent.has(eligible_report_agent())))
    if audience == "customer":
        # On Agent reservations the linked customer is a traveller, not the payer.
        conditions.append(Booking.booking_source != "agent")
    if audience == "affiliate":
        # The affiliate portal lists conversions, not unpaid referral clicks.
        conditions.append(exists().where(
            AffiliateConversion.booking_id == Booking.id,
            AffiliateConversion.affiliate_id == Booking.affiliate_id,
            AffiliateConversion.status.notin_(("refunded", "reversed", "void")),
        ))
    return and_(*conditions)


def latest_records(db, audience, ids):
    if not ids:
        return {}
    action = f"report_status_{audience}"
    latest = db.query(func.max(AuditLog.id)).filter(
        AuditLog.action == action, AuditLog.entity_type == "booking",
        AuditLog.entity_id.in_(ids),
    ).group_by(AuditLog.entity_id)
    return {row.entity_id: row.new_values for row in db.query(AuditLog).filter(AuditLog.id.in_(latest))}


def booking_records(db, booking, role):
    records = {}
    for party in PARTIES if role == "admin" else [role]:
        if party == "customer" and booking.booking_source == "agent":
            continue
        if party not in PARTIES or not getattr(booking, f"{party}_id", None):
            continue
        entry = latest_records(db, party, [booking.id]).get(booking.id)
        if entry and entry["party_id"] == getattr(booking, f"{party}_id"):
            records[party] = entry if role == "admin" else {"status": entry["status"]}
    return records


def record_status(db, booking_id, data, actor, request):
    booking = db.query(Booking).filter(
        Booking.id == booking_id, eligible_report_bookings(data.audience),
    ).with_for_update().populate_existing().first()
    if not booking or getattr(booking, f"{data.audience}_id") != data.party_id:
        raise HTTPException(409, "Booking or recipient changed or is no longer eligible. Refresh the report.")
    old = latest_records(db, data.audience, [booking_id]).get(booking_id)
    values = {"party_id": data.party_id, "status": data.status, "reference": data.reference.strip()}
    if data.deposit_reference and data.audience != "agent":
        raise HTTPException(422, "Separate deposit references require an agent report.")
    if data.audience not in ("supplier", "agent") and (
        data.status == "partially_paid" or data.deposit is not None or data.deposit_currency
    ):
        raise HTTPException(422, "Deposits and partial status require a supplier or agent report.")
    if data.audience in ("supplier", "agent"):
        from decimal import Decimal
        prior = old if old and old["party_id"] == data.party_id else {}
        deposit = data.deposit if data.deposit is not None else Decimal(prior.get("deposit", "0"))
        currency = booking.currency
        limit = booking.final_amount
        if data.audience == "supplier":
            from app.models.supplier_ledger import SupplierLedger
            ledger = db.query(SupplierLedger).filter_by(booking_id=booking.id, supplier_id=data.party_id).order_by(SupplierLedger.id.desc()).first()
            settled = ledger and ledger.status != "refunded"
            currency = ledger.currency if settled else booking.supplier_currency or booking.currency
            limit = ledger.net_payable if settled else booking.supplier_net_payable
        if (data.deposit is not None and data.deposit_currency != currency) or (
            deposit and data.deposit is None and prior.get("deposit_currency") != currency
        ):
            raise HTTPException(409, "Deposit currency changed. Refresh the report and check the amount.")
        if deposit > (limit or 0):
            raise HTTPException(422, "Deposit exceeds the payable amount.")
        if data.audience == "agent":
            ref = data.deposit_reference if data.deposit_reference is not None else prior.get("deposit_reference", "")
            if deposit and ref.strip():
                values["deposit_reference"] = ref.strip()
        if deposit:
            values.update(deposit=f"{deposit:.2f}", deposit_currency=currency)
    if not values["reference"]:
        raise HTTPException(422, "Enter a reconciliation reference.")
    if old != values:
        log_audit(db, actor=actor, action=f"report_status_{data.audience}", entity_type="booking",
                  entity_id=booking_id, old_values=old, new_values=values, request=request)
        db.commit()
    return values

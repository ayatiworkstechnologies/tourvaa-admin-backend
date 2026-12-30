from decimal import Decimal
from datetime import timedelta
from math import ceil
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session, joinedload

from app.services.audit import log_audit
from app.models.bookings import Booking
from app.utils.money import as_aware_utc, money, utcnow
from app.services.notifications import enqueue_notification
from app.models.supplier_ledger import SupplierLedger, SupplierPayout, SupplierPayoutItem
from app.schemas.supplier_ledger import SupplierPayoutCreate, SupplierPayoutMarkPaid
from app.models.suppliers import Supplier
from app.models.users import User
from app.config import settings


def _email_payout_event(db: Session, payout: SupplierPayout, *, event: str, title: str, detail: str) -> None:
    """Use the durable lifecycle sender for every supplier-payout state."""
    from app.services.notification_delivery import dispatch_admin_lifecycle_emails, dispatch_lifecycle_email

    supplier = payout.supplier
    portal_url = f"{settings.FRONTEND_URL}/supplier/payouts"
    values = {
        "supplier_name": supplier.supplier_name if supplier else "Supplier",
        "payout_code": payout.payout_code or payout.id,
        "amount": payout.total_amount,
        "currency": payout.currency,
        "reference_number": payout.reference_number or "Pending",
        "detail": detail,
        "portal_url": portal_url,
    }
    if supplier and supplier.user and supplier.user.email:
        dispatch_lifecycle_email(
            db, event=event, entity_type="supplier_payout", entity_id=payout.id,
            recipient_type="supplier", recipient_email=supplier.user.email,
            template_key="supplier_payout_event", values=values,
            fallback_subject=f"{title} - {payout.payout_code or payout.id}",
            fallback_html=f"<p>Hi {supplier.supplier_name},</p><p>{detail}</p><p>Payout {payout.payout_code or payout.id}: {payout.currency} {payout.total_amount}</p><p><a href='{portal_url}'>View payouts</a></p>",
            event_version=str(payout.id),
        )
    admin_url = f"{settings.FRONTEND_URL}/admin/supplier-payouts/{payout.id}"
    dispatch_admin_lifecycle_emails(
        db, event=event, entity_type="supplier_payout", entity_id=payout.id,
        template_key="admin_booking_event",
        values={"event_title": title, "detail": detail, "booking_code": payout.payout_code or payout.id,
                "tour_name": supplier.supplier_name if supplier else "Supplier payout", "admin_url": admin_url,
                "button_text": "View payout", "button_url": admin_url},
        fallback_subject=f"{title} - {payout.payout_code or payout.id}",
        fallback_html=f"<p>{detail}</p><p><a href='{admin_url}'>View payout</a></p>",
        event_version=str(payout.id),
    )


def _payout_code(payout_id: int) -> str:
    return str(payout_id)


def _serialize_ledger(row: SupplierLedger) -> dict:
    completed_at = row.booking.completed_at if row.booking else None
    payout_eligible_at = completed_at + timedelta(days=7) if completed_at else None
    payout_eligible = bool(
        payout_eligible_at
        and row.booking
        and row.booking.booking_status == "completed"
        and as_aware_utc(payout_eligible_at) <= utcnow()
        and row.status in {"pending", "partial"}
        and money(row.amount_pending) > 0
    )
    return {
        "id": row.id,
        "supplier_id": row.supplier_id,
        "supplier_name": row.supplier.supplier_name if row.supplier else None,
        "booking_id": row.booking_id,
        "booking_code": row.booking.booking_code if row.booking else None,
        "booking_status": row.booking.booking_status if row.booking else None,
        "tour_completed_at": completed_at,
        "payout_eligible_at": payout_eligible_at,
        "payout_eligible": payout_eligible,
        "gross_amount": str(row.gross_amount),
        "commission_amount": str(row.commission_amount),
        "commission_percentage": str(row.commission_percentage),
        "net_payable": str(row.net_payable),
        "amount_paid": str(row.amount_paid),
        "amount_pending": str(row.amount_pending),
        "currency": row.currency,
        "status": row.status,
        "notes": row.notes,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _serialize_payout(row: SupplierPayout) -> dict:
    return {
        "id": row.id,
        "payout_code": row.payout_code,
        "supplier_id": row.supplier_id,
        "supplier_name": row.supplier.supplier_name if row.supplier else None,
        "total_amount": str(row.total_amount),
        "currency": row.currency,
        "payment_method": row.payment_method,
        "reference_number": row.reference_number,
        "status": row.status,
        "notes": row.notes,
        "initiated_by": row.initiated_by,
        "initiator_name": row.initiator.name if row.initiator else None,
        "approved_by": row.approved_by,
        "approver_name": row.approver.name if row.approver else None,
        "paid_by": row.paid_by,
        "payer_name": row.payer.name if row.payer else None,
        "paid_at": row.paid_at,
        "items": [
            {
                "ledger_id": i.ledger_id,
                "amount": str(i.amount),
                "booking_id": i.ledger.booking_id if i.ledger else None,
                "booking_code": i.ledger.booking.booking_code if i.ledger and i.ledger.booking else None,
                "booking_status": i.ledger.booking.booking_status if i.ledger and i.ledger.booking else None,
                "ledger_status": i.ledger.status if i.ledger else None,
                "notes": i.ledger.notes if i.ledger else None,
            }
            for i in row.items
        ],
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


# -- ledger --


def create_ledger_entry(db: Session, *, booking: Booking, supplier_id: int, gross_amount: Decimal, commission_amount: Decimal) -> SupplierLedger:
    """Called from booking service when a booking is confirmed and assigned to a supplier."""
    gross_amount = money(gross_amount)
    commission_amount = money(min(commission_amount, gross_amount)) if gross_amount > 0 else money(0)
    commission_percentage = money((commission_amount / gross_amount) * 100) if gross_amount > 0 else Decimal("0")
    net_payable = money(gross_amount - commission_amount)
    entry = SupplierLedger(
        supplier_id=supplier_id,
        booking_id=booking.id,
        gross_amount=money(gross_amount),
        commission_amount=commission_amount,
        commission_percentage=commission_percentage,
        net_payable=net_payable,
        amount_paid=Decimal("0"),
        amount_pending=net_payable,
        currency=booking.supplier_currency or booking.currency or "USD",
        status="pending",
    )
    db.add(entry)
    return entry


def reverse_ledger_entry(db: Session, booking_id: int) -> Optional[SupplierLedger]:
    """Reverse a booking's supplier-ledger payable on cancellation/refund.

    Mirrors affiliate_tracking.reverse_conversion's policy: money that has
    already actually left the business (status "paid") is left untouched -
    reversing the row doesn't claw payouts back automatically. A row that's
    "reserved" inside a payout that has been approved but not yet marked
    paid also isn't safe to silently zero out here, because
    mark_payout_paid() applies the payout item's own snapshot amount
    regardless of the ledger row's current state - clearing it here would
    just get silently re-applied when that payout is marked paid. Both
    cases are flagged in the entry's notes for manual reconciliation
    instead of being auto-adjusted.

    Only a "pending" row (not yet claimed by any payout, and never paid any
    amount) is safe to reverse automatically - that one gets its outstanding
    balance zeroed and moved to a terminal "refunded" status so it's
    excluded from future payout selection. "partial" means mark_payout_paid
    already sent the supplier part of this booking's payout (amount_paid >
    0, see services.supplier_ledger.mark_payout_paid) - that money already
    left the business just like "paid", so it needs the same manual
    reconciliation flag rather than being silently zeroed alongside it.
    """
    entry = db.query(SupplierLedger).filter(SupplierLedger.booking_id == booking_id).with_for_update().first()
    if not entry:
        return None

    if entry.status == "paid":
        entry.notes = ((entry.notes or "") + f" | Booking cancelled/refunded after supplier was already paid {entry.amount_paid} {entry.currency} - needs manual reconciliation.").strip(" |")
        db.flush()
        return entry

    if entry.status == "partial":
        entry.notes = ((entry.notes or "") + f" | Booking cancelled/refunded after supplier was already partially paid {entry.amount_paid} {entry.currency} - needs manual reconciliation.").strip(" |")
        db.flush()
        return entry

    if entry.status == "reserved":
        entry.notes = ((entry.notes or "") + " | Booking cancelled/refunded while this entry was reserved in a pending payout - needs manual reconciliation before that payout is marked paid.").strip(" |")
        db.flush()
        return entry

    entry.amount_pending = Decimal("0")
    entry.status = "refunded"
    entry.notes = ((entry.notes or "") + " | Reversed: underlying booking was cancelled/refunded.").strip(" |")
    db.flush()
    return entry


def get_supplier_ledger(db: Session, supplier_id: int, page: int = 1, limit: int = 20, status: str = "") -> dict:
    q = db.query(SupplierLedger).options(joinedload(SupplierLedger.supplier), joinedload(SupplierLedger.booking)).filter(SupplierLedger.supplier_id == supplier_id)
    if status:
        q = q.filter(SupplierLedger.status == status)
    q = q.order_by(SupplierLedger.id.desc())
    total = q.count()
    items = [_serialize_ledger(r) for r in q.offset((page - 1) * limit).limit(limit).all()]
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": max(1, ceil(total / limit))}


def list_all_ledgers(db: Session, page: int = 1, limit: int = 20, supplier_id: Optional[int] = None, status: str = "") -> dict:
    q = db.query(SupplierLedger).options(joinedload(SupplierLedger.supplier), joinedload(SupplierLedger.booking))
    if supplier_id:
        q = q.filter(SupplierLedger.supplier_id == supplier_id)
    if status:
        q = q.filter(SupplierLedger.status == status)
    q = q.order_by(SupplierLedger.id.desc())
    total = q.count()
    items = [_serialize_ledger(r) for r in q.offset((page - 1) * limit).limit(limit).all()]
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": max(1, ceil(total / limit))}


def get_supplier_statement(db: Session, supplier_id: int) -> dict:
    """Per-currency totals -- a supplier with ledger entries in more than one
    currency must never have those amounts summed into one blended,
    unlabeled number, so totals are grouped by currency rather than a single
    flat total_gross/total_commission/etc."""
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")
    rows = (
        db.query(SupplierLedger)
        .options(joinedload(SupplierLedger.supplier), joinedload(SupplierLedger.booking))
        .filter(SupplierLedger.supplier_id == supplier_id)
        .all()
    )
    by_currency: dict[str, dict] = {}
    for r in rows:
        cur = r.currency or "USD"
        totals = by_currency.setdefault(cur, {"currency": cur, "total_gross": Decimal("0"), "total_commission": Decimal("0"), "total_net_payable": Decimal("0"), "total_paid": Decimal("0"), "total_pending": Decimal("0")})
        totals["total_gross"] = money(totals["total_gross"] + money(r.gross_amount))
        totals["total_commission"] = money(totals["total_commission"] + money(r.commission_amount))
        totals["total_net_payable"] = money(totals["total_net_payable"] + money(r.net_payable))
        totals["total_paid"] = money(totals["total_paid"] + money(r.amount_paid))
        if r.booking and r.booking.supplier_id == supplier_id and r.booking.booking_status == "completed":
            totals["total_pending"] = money(totals["total_pending"] + money(r.amount_pending))
    return {
        "supplier_id": supplier_id,
        "supplier_name": supplier.supplier_name,
        "totals_by_currency": [
            {**t, "total_gross": str(t["total_gross"]), "total_commission": str(t["total_commission"]), "total_net_payable": str(t["total_net_payable"]), "total_paid": str(t["total_paid"]), "total_pending": str(t["total_pending"])}
            for t in by_currency.values()
        ],
        "entries": [_serialize_ledger(r) for r in rows],
    }


# -- payouts --


def list_payouts(db: Session, page: int = 1, limit: int = 20, supplier_id: Optional[int] = None, status: str = "") -> dict:
    q = db.query(SupplierPayout).options(
        joinedload(SupplierPayout.supplier),
        joinedload(SupplierPayout.initiator),
        joinedload(SupplierPayout.approver),
        joinedload(SupplierPayout.payer),
        joinedload(SupplierPayout.items),
    )
    if supplier_id:
        q = q.filter(SupplierPayout.supplier_id == supplier_id)
    if status:
        q = q.filter(SupplierPayout.status == status)
    q = q.order_by(SupplierPayout.id.desc())
    total = q.count()
    items = [_serialize_payout(r) for r in q.offset((page - 1) * limit).limit(limit).all()]
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": max(1, ceil(total / limit))}


def _actor_supplier_id(db: Session, actor: User) -> int | None:
    supplier = db.query(Supplier).filter(Supplier.user_id == actor.id).first() if actor else None
    return supplier.id if supplier else None


def _is_supplier_actor(actor: User) -> bool:
    if not actor:
        return False
    role_slugs = set()
    if actor.role and actor.role.slug:
        role_slugs.add(actor.role.slug)
    for user_role in actor.user_roles or []:
        if user_role.role and user_role.role.slug:
            role_slugs.add(user_role.role.slug)
    return "supplier" in role_slugs and not ({"admin", "super-admin"} & role_slugs)


def _resolve_payout_supplier_id(db: Session, data: SupplierPayoutCreate, actor: User) -> int:
    actor_supplier_id = _actor_supplier_id(db, actor)
    if data.supplier_id:
        if _is_supplier_actor(actor):
            # A supplier-role actor with no linked Supplier row must not fall
            # through this guard silently -- that would let an
            # attacker-controlled supplier_id through unchecked.
            if not actor_supplier_id:
                raise HTTPException(status_code=403, detail="No supplier profile is linked to this account")
            if data.supplier_id != actor_supplier_id:
                raise HTTPException(status_code=403, detail="You can only request payouts for your own supplier account")
        return data.supplier_id
    if _is_supplier_actor(actor) and actor_supplier_id:
        return actor_supplier_id
    raise HTTPException(status_code=422, detail="supplier_id is required")


def _select_payout_ledgers(db: Session, supplier_id: int, data: SupplierPayoutCreate) -> list[SupplierLedger]:
    # Supplier earnings become payable only after the booked tour is marked
    # completed. Keep the account scope on the ledger row and join the booking
    # status so confirmed/ongoing reservations cannot be paid early.
    eligibility_cutoff = utcnow() - timedelta(days=7)
    query = (
        db.query(SupplierLedger)
        .join(Booking, SupplierLedger.booking_id == Booking.id)
        .filter(
            SupplierLedger.supplier_id == supplier_id,
            Booking.supplier_id == supplier_id,
            Booking.booking_status == "completed",
            Booking.completed_at.isnot(None),
            Booking.completed_at <= eligibility_cutoff,
        )
    )
    if data.ledger_ids:
        ledger_rows = query.filter(SupplierLedger.id.in_(data.ledger_ids)).with_for_update().all()
        if {row.id for row in ledger_rows} != set(data.ledger_ids):
            raise HTTPException(
                status_code=400,
                detail="One or more selected ledger entries are not payout-eligible. Supplier payouts become eligible 7 days after tour completion.",
            )
    else:
        ledger_rows = query.filter(
            SupplierLedger.status.in_(("pending", "partial")),
            SupplierLedger.amount_pending > 0,
        )
        # A supplier with ledger entries in more than one currency must have
        # a currency picked (either explicitly or implied by the first
        # matching row below) before auto-selecting rows -- otherwise the
        # payout total would silently blend unlike-currency amounts.
        if data.currency:
            ledger_rows = ledger_rows.filter(SupplierLedger.currency == data.currency)
        ledger_rows = ledger_rows.order_by(SupplierLedger.id.asc()).with_for_update().all()
        if not data.currency and ledger_rows:
            first_currency = ledger_rows[0].currency
            ledger_rows = [r for r in ledger_rows if r.currency == first_currency]
        if data.amount is not None:
            requested = money(data.amount)
            selected: list[SupplierLedger] = []
            running = Decimal("0")
            for row in ledger_rows:
                selected.append(row)
                running = money(running + money(row.amount_pending))
                if running >= requested:
                    break
            ledger_rows = selected
    if not ledger_rows:
        raise HTTPException(status_code=404, detail="No payable ledger entries found for this supplier")
    currencies = {(r.currency or "USD").upper() for r in ledger_rows}
    if len(currencies) > 1:
        raise HTTPException(status_code=400, detail=f"Selected ledger entries span multiple currencies ({', '.join(sorted(currencies))}); a payout must be in a single currency")
    if data.currency and data.currency not in currencies:
        raise HTTPException(status_code=400, detail=f"Requested payout currency {data.currency} does not match selected ledger currency {next(iter(currencies))}")
    return ledger_rows


def create_payout(db: Session, data: SupplierPayoutCreate, actor: User, request=None) -> dict:
    supplier_id = _resolve_payout_supplier_id(db, data, actor)
    # Lock the ledger rows for the duration of this transaction so a concurrent
    # create_payout call can't select the same rows before either commits (double-payout).
    ledger_rows = _select_payout_ledgers(db, supplier_id, data)

    for row in ledger_rows:
        if row.status == "paid":
            raise HTTPException(status_code=400, detail=f"Ledger entry {row.id} is already fully paid")
        if row.status == "reserved":
            raise HTTPException(status_code=400, detail=f"Ledger entry {row.id} is already included in another pending payout")
        if row.status == "refunded":
            raise HTTPException(status_code=400, detail=f"Ledger entry {row.id} was reversed (booking cancelled/refunded) and is not payable")

    available_total = money(sum(r.amount_pending for r in ledger_rows))
    if data.amount is not None and available_total < money(data.amount):
        raise HTTPException(status_code=400, detail="Requested payout amount exceeds available payable balance")

    remaining = money(data.amount) if data.amount is not None else None
    payout_amounts: dict[int, Decimal] = {}
    for row in ledger_rows:
        row_pending = money(row.amount_pending)
        if remaining is None:
            payout_amount = row_pending
        else:
            payout_amount = money(min(row_pending, remaining))
            remaining = money(remaining - payout_amount)
        if payout_amount > 0:
            payout_amounts[row.id] = payout_amount

    total = money(sum(payout_amounts.values()))

    payout = SupplierPayout(
        supplier_id=supplier_id,
        total_amount=total,
        currency=data.currency or ledger_rows[0].currency,
        payment_method=data.payment_method,
        reference_number=data.reference_number,
        status="pending",
        notes=data.notes,
        initiated_by=actor.id,
    )
    db.add(payout)
    db.flush()
    payout.payout_code = _payout_code(payout.id)

    for row in ledger_rows:
        db.add(SupplierPayoutItem(payout_id=payout.id, ledger_id=row.id, amount=payout_amounts[row.id]))
        row.status = "reserved"

    db.commit()
    db.refresh(payout)
    _email_payout_event(db, payout, event="supplier_settlement_generated", title="Supplier payout created", detail=f"A payout of {payout.currency} {payout.total_amount} has been created and is awaiting approval.")
    log_audit(db, actor=actor, action="create_supplier_payout", entity_type="supplier_payout", entity_id=payout.id, old_values={}, new_values={"supplier_id": supplier_id, "amount": str(total)}, request=request)
    db.commit()
    return _serialize_payout(payout)


def approve_payout(db: Session, payout_id: int, actor: User, request=None) -> dict:
    payout = db.query(SupplierPayout).filter(SupplierPayout.id == payout_id).first()
    if not payout:
        raise HTTPException(status_code=404, detail="Payout not found")
    if payout.status != "pending":
        raise HTTPException(status_code=400, detail=f"Payout cannot be approved from status '{payout.status}'")

    payout.status = "approved"
    payout.approved_by = actor.id
    db.commit()
    db.refresh(payout)
    _email_payout_event(db, payout, event="supplier_settlement_due", title="Supplier payout approved", detail=f"Your payout of {payout.currency} {payout.total_amount} has been approved for payment.")
    log_audit(db, actor=actor, action="approve_supplier_payout", entity_type="supplier_payout", entity_id=payout_id, old_values={"status": "pending"}, new_values={"status": "approved"}, request=request)
    db.commit()
    return _serialize_payout(payout)


def mark_payout_paid(db: Session, payout_id: int, data: SupplierPayoutMarkPaid, actor: User, request=None) -> dict:
    payout = db.query(SupplierPayout).filter(SupplierPayout.id == payout_id).with_for_update().first()
    if not payout:
        raise HTTPException(status_code=404, detail="Payout not found")
    if payout.status == "paid":
        raise HTTPException(status_code=400, detail="Payout is already marked as paid")
    if payout.status != "approved":
        raise HTTPException(status_code=400, detail=f"Payout must be approved before marking as paid (current status: '{payout.status}')")

    payout.status = "paid"
    payout.paid_by = actor.id
    payout.paid_at = utcnow()
    if data.reference_number:
        payout.reference_number = data.reference_number
    if data.notes:
        payout.notes = data.notes

    # Lock and update ledger entries
    ledger_ids = [item.ledger_id for item in payout.items]
    locked_ledgers = {
        row.id: row
        for row in db.query(SupplierLedger).filter(SupplierLedger.id.in_(ledger_ids)).with_for_update().all()
    } if ledger_ids else {}
    for item in payout.items:
        ledger = locked_ledgers.get(item.ledger_id)
        if not ledger:
            continue
        ledger.amount_paid = money(money(ledger.amount_paid) + money(item.amount))
        ledger.amount_pending = money(max(Decimal("0"), money(ledger.net_payable) - money(ledger.amount_paid)))
        ledger.status = "paid" if ledger.amount_pending == 0 else "partial"

    db.commit()
    db.refresh(payout)

    # Notify supplier
    if payout.supplier and payout.supplier.user_id:
        enqueue_notification(db, user_id=payout.supplier.user_id, notification_type="payout_completed", title="Payout Processed", message=f"Your payout of {payout.total_amount} {payout.currency} has been processed. Ref: {payout.reference_number or 'N/A'}", entity_type="supplier_payout", entity_id=payout.id)
        db.commit()

    _email_payout_event(db, payout, event="supplier_settlement_paid", title="Supplier payout processed", detail=f"Your payout of {payout.currency} {payout.total_amount} has been processed. Reference: {payout.reference_number or 'N/A'}.")
    log_audit(db, actor=actor, action="mark_payout_paid", entity_type="supplier_payout", entity_id=payout_id, old_values={"status": "approved"}, new_values={"status": "paid"}, request=request)
    db.commit()
    return _serialize_payout(payout)


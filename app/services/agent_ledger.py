from decimal import Decimal
from math import ceil
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session, joinedload

from app.services.audit import log_audit
from app.models.bookings import Booking
from app.utils.money import money, utcnow
from app.services.notifications import enqueue_notification
from app.models.agent_ledger import AgentLedger, AgentPayout, AgentPayoutItem
from app.schemas.agent_ledger import AgentPayoutCreate, AgentPayoutMarkPaid
from app.models.agents import Agent
from app.models.users import User


def _payout_code(payout_id: int) -> str:
    return str(payout_id)


def _earned_amounts(row: AgentLedger) -> tuple[Decimal, Decimal]:
    """Read-only earnings for portal views. Keep the original ledger for audit."""
    from app.services.bookings import eligible_partner_amount, partner_percentage_amount
    booking = row.booking
    if row.status == "refunded" or not booking or booking.agent_id != row.agent_id:
        return money(0), money(0)
    if row.status == "pending" and not row.amount_paid:
        if (not booking.amount_paid or booking.payment_status == "refunded"
                or booking.booking_status in {"cancelled", "expired", "declined", "refunded"}):
            return money(0), money(0)
        if (booking.agent_commission_percentage is not None
                and row.currency == (booking.supplier_currency or booking.currency)):
            try:
                base = eligible_partner_amount(booking)
                earned = partner_percentage_amount(booking, base, booking.agent_commission_percentage)
                return earned, earned
            except ValueError:
                pass  # Missing historical FX. Retain the recorded amounts.
    return money(row.commission_amount), money(row.amount_pending)


def _serialize_ledger(row: AgentLedger) -> dict:
    earned, pending = _earned_amounts(row)
    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "agent_name": row.agent.agent_name if row.agent else None,
        "booking_id": row.booking_id,
        "booking_code": row.booking.booking_code if row.booking else None,
        "tour_name": row.booking.tour_name if row.booking else None,
        "gross_amount": str(row.gross_amount),
        "commission_amount": str(row.commission_amount),
        "earned_amount": str(earned),
        "earned_pending": str(pending),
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


def _serialize_payout(row: AgentPayout) -> dict:
    return {
        "id": row.id,
        "payout_code": row.payout_code,
        "agent_id": row.agent_id,
        "agent_name": row.agent.agent_name if row.agent else None,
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
        "items": [{"ledger_id": i.ledger_id, "amount": str(i.amount)} for i in row.items],
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


# -- ledger --


def create_ledger_entry(
    db: Session,
    *,
    booking: Booking,
    agent_id: int,
    gross_amount: Decimal,
    commission_amount: Decimal,
    commission_percentage: Decimal | None = None,
) -> AgentLedger:
    """Called from booking service when an agent booking is created."""
    gross_amount = money(gross_amount)
    commission_amount = money(min(commission_amount, gross_amount)) if gross_amount > 0 else money(0)
    # The approved rate is applied to the commission base, which may differ
    # from the customer-facing booking total because of markup, discounts or
    # non-commissionable items. Persist that approved rate; deriving it from
    # the gross customer amount makes a 3% approval appear as (for example)
    # 2.71% in Agent and Admin portals.
    commission_percentage = money(
        commission_percentage
        if commission_percentage is not None
        else (commission_amount / gross_amount) * 100 if gross_amount > 0 else 0
    )
    entry = AgentLedger(
        agent_id=agent_id,
        booking_id=booking.id,
        gross_amount=gross_amount,
        commission_amount=commission_amount,
        commission_percentage=commission_percentage,
        net_payable=commission_amount,
        amount_paid=Decimal("0"),
        amount_pending=commission_amount,
        # Agent commission is part of the supplier/platform settlement
        # snapshot, not the customer's/agent's gateway charge. A portal user
        # may pay in a header-selected currency while this ledger continues in
        # the tour's authoritative source currency.
        currency=booking.supplier_currency or booking.currency or "USD",
        status="pending",
    )
    db.add(entry)
    return entry


def reverse_ledger_entry(db: Session, booking_id: int) -> Optional[AgentLedger]:
    """Reverse a booking's agent-commission payable on cancellation/expiry.

    Mirrors supplier_ledger.reverse_ledger_entry's policy exactly: money
    already paid out, or reserved inside a pending payout, is flagged for
    manual reconciliation rather than silently clawed back. Only
    pending/partial rows are safe to auto-zero.
    """
    entry = db.query(AgentLedger).filter(AgentLedger.booking_id == booking_id).with_for_update().first()
    if not entry:
        return None

    if entry.status == "paid":
        entry.notes = ((entry.notes or "") + f" | Booking cancelled/expired after agent was already paid {entry.amount_paid} {entry.currency} - needs manual reconciliation.").strip(" |")
        db.flush()
        return entry

    if entry.status == "reserved":
        entry.notes = ((entry.notes or "") + " | Booking cancelled/expired while this entry was reserved in a pending payout - needs manual reconciliation before that payout is marked paid.").strip(" |")
        db.flush()
        return entry

    entry.amount_pending = Decimal("0")
    entry.status = "refunded"
    entry.notes = ((entry.notes or "") + " | Reversed: underlying booking was cancelled/expired.").strip(" |")
    db.flush()
    return entry


def get_agent_ledger(db: Session, agent_id: int, page: int = 1, limit: int = 20, status: str = "") -> dict:
    q = db.query(AgentLedger).options(joinedload(AgentLedger.agent), joinedload(AgentLedger.booking)).filter(AgentLedger.agent_id == agent_id)
    if status:
        q = q.filter(AgentLedger.status == status)
    q = q.order_by(AgentLedger.id.desc())
    total = q.count()
    items = [_serialize_ledger(r) for r in q.offset((page - 1) * limit).limit(limit).all()]
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": max(1, ceil(total / limit))}


def list_all_ledgers(db: Session, page: int = 1, limit: int = 20, agent_id: Optional[int] = None, status: str = "") -> dict:
    q = db.query(AgentLedger).options(joinedload(AgentLedger.agent), joinedload(AgentLedger.booking))
    if agent_id:
        q = q.filter(AgentLedger.agent_id == agent_id)
    if status:
        q = q.filter(AgentLedger.status == status)
    q = q.order_by(AgentLedger.id.desc())
    total = q.count()
    items = [_serialize_ledger(r) for r in q.offset((page - 1) * limit).limit(limit).all()]
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": max(1, ceil(total / limit))}


def get_agent_statement(db: Session, agent_id: int) -> dict:
    agent = db.query(Agent).filter(Agent.id == agent_id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    rows = db.query(AgentLedger).options(joinedload(AgentLedger.agent), joinedload(AgentLedger.booking)).filter(AgentLedger.agent_id == agent_id).all()
    entries = [_serialize_ledger(r) for r in rows]
    fields = ("total_gross", "total_commission", "total_net_payable", "total_paid", "total_pending")
    by_currency = {}
    for row, item in zip(rows, entries):
        code = (row.currency or "USD").strip().upper()
        totals = by_currency.setdefault(code, dict.fromkeys(fields, money(0)))
        totals["total_gross"] += money(row.gross_amount)
        totals["total_commission"] += money(item["earned_amount"])
        totals["total_net_payable"] += money(item["earned_pending"]) + money(row.amount_paid)
        totals["total_paid"] += money(row.amount_paid)
        if row.booking and row.booking.agent_id == agent_id and row.booking.booking_status == "completed":
            totals["total_pending"] += money(item["earned_pending"])
    groups = [
        {"currency": code, **{key: str(value) for key, value in totals.items()}}
        for code, totals in sorted(by_currency.items())
    ]
    # Existing scalar totals are meaningful only for a single currency.
    flat = groups[0] if len(groups) == 1 else dict.fromkeys(fields, None if groups else "0.00")
    return {
        "agent_id": agent_id,
        "agent_name": agent.agent_name,
        **flat,
        "totals_by_currency": groups,
        "entries": entries,
    }


# -- payouts --


def list_payouts(db: Session, page: int = 1, limit: int = 20, agent_id: Optional[int] = None, status: str = "") -> dict:
    q = db.query(AgentPayout).options(
        joinedload(AgentPayout.agent),
        joinedload(AgentPayout.initiator),
        joinedload(AgentPayout.approver),
        joinedload(AgentPayout.payer),
        joinedload(AgentPayout.items),
    )
    if agent_id:
        q = q.filter(AgentPayout.agent_id == agent_id)
    if status:
        q = q.filter(AgentPayout.status == status)
    q = q.order_by(AgentPayout.id.desc())
    total = q.count()
    items = [_serialize_payout(r) for r in q.offset((page - 1) * limit).limit(limit).all()]
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": max(1, ceil(total / limit))}


def _actor_agent_id(db: Session, actor: User) -> int | None:
    agent = db.query(Agent).filter(Agent.user_id == actor.id).first() if actor else None
    return agent.id if agent else None


def _is_agent_actor(actor: User) -> bool:
    if not actor:
        return False
    role_slugs = set()
    if actor.role and actor.role.slug:
        role_slugs.add(actor.role.slug)
    for user_role in actor.user_roles or []:
        if user_role.role and user_role.role.slug:
            role_slugs.add(user_role.role.slug)
    return "agent-reseller" in role_slugs and not ({"admin", "super-admin"} & role_slugs)


def _resolve_payout_agent_id(db: Session, data: AgentPayoutCreate, actor: User) -> int:
    actor_agent_id = _actor_agent_id(db, actor)
    if data.agent_id:
        if _is_agent_actor(actor):
            if not actor_agent_id:
                raise HTTPException(status_code=403, detail="No agent profile is linked to this account")
            if data.agent_id != actor_agent_id:
                raise HTTPException(status_code=403, detail="You can only request payouts for your own agent account")
        return data.agent_id
    if _is_agent_actor(actor) and actor_agent_id:
        return actor_agent_id
    raise HTTPException(status_code=422, detail="agent_id is required")


def _select_payout_ledgers(db: Session, agent_id: int, data: AgentPayoutCreate) -> list[AgentLedger]:
    # Agent commission is payable only after the associated tour is completed;
    # pending/ongoing bookings remain visible in the ledger but not eligible
    # for a payout request.
    query = (
        db.query(AgentLedger)
        .join(Booking, AgentLedger.booking_id == Booking.id)
        .filter(AgentLedger.agent_id == agent_id, Booking.agent_id == agent_id, Booking.booking_status == "completed")
    )
    if data.ledger_ids:
        ledger_rows = query.filter(AgentLedger.id.in_(data.ledger_ids)).with_for_update().all()
        if {row.id for row in ledger_rows} != set(data.ledger_ids):
            raise HTTPException(409, "One or more ledger entries do not match this agent and a completed booking.")
    else:
        ledger_rows = query.filter(
            AgentLedger.status.in_(("pending", "partial")),
            AgentLedger.amount_pending > 0,
        )
        # A payout represents a real transfer. Select one currency at a time
        # so INR and USD commissions can never be combined into one amount.
        if data.currency:
            ledger_rows = ledger_rows.filter(AgentLedger.currency == data.currency)
        ledger_rows = ledger_rows.order_by(AgentLedger.id.asc()).with_for_update().all()
        if not data.currency and ledger_rows:
            first_currency = ledger_rows[0].currency
            ledger_rows = [row for row in ledger_rows if row.currency == first_currency]
        if data.amount is not None:
            requested = money(data.amount)
            selected: list[AgentLedger] = []
            running = Decimal("0")
            for row in ledger_rows:
                selected.append(row)
                running = money(running + money(row.amount_pending))
                if running >= requested:
                    break
            ledger_rows = selected
    if not ledger_rows:
        raise HTTPException(status_code=404, detail="No payable ledger entries found for this agent")
    currencies = {(row.currency or "USD").upper() for row in ledger_rows}
    if len(currencies) > 1:
        raise HTTPException(status_code=400, detail=f"Selected ledger entries span multiple currencies ({', '.join(sorted(currencies))}); a payout must be in a single currency")
    if data.currency and data.currency not in currencies:
        raise HTTPException(status_code=400, detail=f"Requested payout currency {data.currency} does not match selected ledger currency {next(iter(currencies))}")
    return ledger_rows


def create_payout(db: Session, data: AgentPayoutCreate, actor: User, request=None) -> dict:
    agent_id = _resolve_payout_agent_id(db, data, actor)
    ledger_rows = _select_payout_ledgers(db, agent_id, data)

    for row in ledger_rows:
        if row.status == "paid":
            raise HTTPException(status_code=400, detail=f"Ledger entry {row.id} is already fully paid")
        if row.status == "reserved":
            raise HTTPException(status_code=400, detail=f"Ledger entry {row.id} is already included in another pending payout")
        if row.status == "refunded":
            raise HTTPException(status_code=400, detail=f"Ledger entry {row.id} was reversed (booking cancelled/expired) and is not payable")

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

    payout = AgentPayout(
        agent_id=agent_id,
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
        db.add(AgentPayoutItem(payout_id=payout.id, ledger_id=row.id, amount=payout_amounts[row.id]))
        row.status = "reserved"

    db.commit()
    db.refresh(payout)
    log_audit(db, actor=actor, action="create_agent_payout", entity_type="agent_payout", entity_id=payout.id, old_values={}, new_values={"agent_id": agent_id, "amount": str(total)}, request=request)
    return _serialize_payout(payout)


def approve_payout(db: Session, payout_id: int, actor: User, request=None) -> dict:
    payout = db.query(AgentPayout).filter(AgentPayout.id == payout_id).first()
    if not payout:
        raise HTTPException(status_code=404, detail="Payout not found")
    if payout.status != "pending":
        raise HTTPException(status_code=400, detail=f"Payout cannot be approved from status '{payout.status}'")

    payout.status = "approved"
    payout.approved_by = actor.id
    log_audit(db, actor=actor, action="approve_agent_payout", entity_type="agent_payout", entity_id=payout_id, old_values={"status": "pending"}, new_values={"status": "approved"}, request=request)
    _email_agent_payout(db, payout, "agent_payout_approved", "Payout approved", "Your payout request was approved.")
    db.commit()
    db.refresh(payout)
    return _serialize_payout(payout)


def reject_payout(db: Session, payout_id: int, reason: str, actor: User, request=None) -> dict:
    payout = db.query(AgentPayout).filter(AgentPayout.id == payout_id).with_for_update().first()
    if not payout:
        raise HTTPException(status_code=404, detail="Payout not found")
    if payout.status != "pending":
        raise HTTPException(status_code=400, detail=f"Payout cannot be rejected from status '{payout.status}'")
    payout.status = "rejected"
    payout.rejected_by = actor.id
    payout.rejected_at = utcnow()
    payout.rejection_reason = reason.strip()
    for item in payout.items:
        ledger = item.ledger
        if ledger and ledger.status == "reserved":
            ledger.status = "pending"
    log_audit(db, actor=actor, action="reject_agent_payout", entity_type="agent_payout", entity_id=payout_id, old_values={"status": "pending"}, new_values={"status": "rejected", "reason": payout.rejection_reason}, request=request)
    _email_agent_payout(db, payout, "agent_payout_rejected", "Payout rejected", f"Your payout request was not approved. Reason: {payout.rejection_reason}")
    db.commit()
    db.refresh(payout)
    return _serialize_payout(payout)


def mark_payout_paid(db: Session, payout_id: int, data: AgentPayoutMarkPaid, actor: User, request=None) -> dict:
    payout = db.query(AgentPayout).filter(AgentPayout.id == payout_id).with_for_update().first()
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

    ledger_ids = [item.ledger_id for item in payout.items]
    locked_ledgers = {
        row.id: row
        for row in db.query(AgentLedger).filter(AgentLedger.id.in_(ledger_ids)).with_for_update().all()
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

    if payout.agent and payout.agent.user_id:
        enqueue_notification(db, user_id=payout.agent.user_id, notification_type="payout_completed", title="Payout Processed", message=f"Your payout of {payout.total_amount} {payout.currency} has been processed. Ref: {payout.reference_number or 'N/A'}", entity_type="agent_payout", entity_id=payout.id)
        _email_agent_payout(db, payout, "agent_payout_paid", "Payout paid", f"Your payout has been paid. Reference: {payout.reference_number or 'N/A'}.")
        db.commit()

    log_audit(db, actor=actor, action="mark_agent_payout_paid", entity_type="agent_payout", entity_id=payout_id, old_values={"status": "approved"}, new_values={"status": "paid"}, request=request)
    return _serialize_payout(payout)


def _email_agent_payout(db: Session, payout: AgentPayout, event: str, title: str, detail: str) -> None:
    from app.config import settings
    from app.services.notification_delivery import dispatch_lifecycle_email

    agent = payout.agent
    if not (agent and agent.user and agent.user.email):
        return
    portal_url = f"{settings.FRONTEND_URL.rstrip('/')}/agent/payouts"
    dispatch_lifecycle_email(
        db, event=event, entity_type="agent_payout", entity_id=payout.id,
        recipient_type="agent", recipient_email=agent.user.email, template_key="partner_payout_event",
        values={"title": title, "name": agent.agent_name, "detail": detail,
                "payout_code": payout.payout_code, "currency": payout.currency,
                "amount": payout.total_amount, "reference_number": payout.reference_number or "Pending",
                "portal_url": portal_url},
        fallback_subject=f"{title} - {payout.payout_code}",
        fallback_html=f"<p>{detail}</p><p><a href='{portal_url}'>View payouts</a></p>",
        event_version=event,
    )

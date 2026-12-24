import logging
from app.utils.money import utcnow

from fastapi import BackgroundTasks, HTTPException, Request
from sqlalchemy import distinct, func
from sqlalchemy.orm import Session, joinedload, selectinload

from app.services.audit import log_audit
from app.models.agents import Agent, AgentBusinessInfo, AgentContact, AgentDocument, AgentInvoicing
from app.schemas.agents import AgentCreate, AgentDiscountRequest, AgentDocumentReviewRequest, AgentUpdate
from app.utils.operations import PartialApprovalRequest, RejectRequest, approve_item, filter_review_query, get_or_404, partial_approve_item, reject_item, relationship_list, serialize_common_review, simple_paginate
from app.models.users import User
from app.auth.security import hash_password
from app.models.roles import Role
from app.models.users import UserRole
from app.models.bookings import Booking
from app.models.customers import Customer

logger = logging.getLogger(__name__)


AGENT_DOCUMENT_TYPES = {
    "company_registration": {"label": "Business Registration Certificate", "required": True},
    "iata_accreditation": {"label": "IATA Accreditation / Travel Licence", "required": True},
    "industry_certification": {"label": "Industry Certifications", "required": False},
    "other_licences": {"label": "Other Licences", "required": False},
    "supporting_documents": {"label": "Additional Supporting Documents", "required": False},
}
REQUIRED_AGENT_DOCUMENT_TYPES = {
    key for key, metadata in AGENT_DOCUMENT_TYPES.items() if metadata["required"]
}


def _contact(item):
    return {key: getattr(item, key) for key in ["id", "contact_name", "first_name", "last_name", "designation", "phone", "email", "alternate_phone", "preferred_contact_method", "is_primary", "created_at", "updated_at"]}


def _document(item):
    file_path = item.file_path or ""
    if file_path.startswith("/private-documents/") or file_path.startswith("cloudinary:"):
        file_url = f"/api/private-documents/agent/{item.id}"
    elif file_path and not file_path.startswith("http"):
        file_url = file_path if file_path.startswith("/") else "/storage/" + file_path
    else:
        file_url = file_path
    return {
        "id": item.id,
        "document_type": item.document_type,
        "document_name": item.document_name,
        "file_path": item.file_path,
        "file_url": file_url,
        "file_size": item.file_size,
        "mime_type": item.mime_type,
        "status": item.status,
        "rejection_reason": item.rejection_reason,
        "uploaded_at": item.uploaded_at,
        "reviewed_at": item.reviewed_at,
        "reviewed_by": item.reviewed_by,
    }


def _mask_bank_identifier(value: str | None) -> str:
    value = (value or "").strip()
    return f"{'*' * max(0, len(value) - 4)}{value[-4:]}" if value else ""


def _derive_currency_for_country(db: Session, country_id: int | None) -> str | None:
    """Best-effort default for a new/relocated agent's operating currency."""
    if not country_id:
        return None
    from app.models.cms import Country
    country = db.query(Country).filter(Country.id == country_id).first()
    return country.currency_code or None if country else None


def serialize_agent(item: Agent, *, mask_bank_details: bool = False):
    data = serialize_common_review(item, "agent_name", "agent_code")
    # Company logo, address and initial sign-up contact live on the linked
    # account. Staff need them when reviewing the full agency registration.
    account = item.user
    data.update({
        "agent_type": item.agent_type,
        "currency": item.currency,
        "business_logo": account.profile_image if account else "",
        "business_address": account.address if account else "",
        "registration_contact": {
            "full_name": account.name,
            "email": account.email,
            "phone": account.phone or account.mobile_number or "",
        } if account else None,
        "discount_type": item.discount_type,
        "discount_value": item.discount_value,
        "commission_request_type": item.commission_request_type,
        "commission_request_value": item.commission_request_value,
        "commission_request_status": item.commission_request_status,
        "commission_requested_at": item.commission_requested_at,
        "commission_reviewed_at": item.commission_reviewed_at,
        "commission_accepted_at": item.commission_accepted_at,
        "contacts": relationship_list(item.contacts, _contact),
        "documents": relationship_list(item.documents, _document),
        "business_info": {
            "years_in_business": item.business_info.years_in_business,
            "certificate_of_incorporation": item.business_info.certificate_of_incorporation,
            "monthly_customers_count": item.business_info.monthly_customers_count,
            "target_market": item.business_info.target_market,
            "destinations_sold": item.business_info.destinations_sold,
            "iata_registration_number": item.business_info.iata_registration_number,
            "gst_tax_number": item.business_info.gst_tax_number,
            "trading_name": item.business_info.trading_name,
            "business_email": item.business_info.business_email,
            "landline": item.business_info.landline,
            "landline_display": item.business_info.landline_display,
            "website_url": item.business_info.website_url,
            "business_registration_number": item.business_info.business_registration_number,
            "approval_status": item.business_info.approval_status,
        } if item.business_info else None,
        "invoicing": {
            "contact_name": item.invoicing.contact_name,
            "email": item.invoicing.email,
            "phone": item.invoicing.phone,
            "preferred_payment_method": item.invoicing.preferred_payment_method,
            "account_name": item.invoicing.account_name,
            "account_number": _mask_bank_identifier(item.invoicing.account_number) if mask_bank_details else item.invoicing.account_number,
            "bank_name": item.invoicing.bank_name,
            "bank_branch": item.invoicing.bank_branch,
            # A locked self-service profile must never receive the complete
            # bank identifiers again.  The UI can display the final four
            # characters for recognition, but the stored value remains
            # available only to authorised back-office users.
            "swift_code": _mask_bank_identifier(item.invoicing.swift_code) if mask_bank_details else item.invoicing.swift_code,
            "iban": _mask_bank_identifier(item.invoicing.iban) if mask_bank_details else item.invoicing.iban,
            "bsb_code": _mask_bank_identifier(item.invoicing.bsb_code) if mask_bank_details else item.invoicing.bsb_code,
            "country_id": item.invoicing.country_id,
            "bank_country_id": item.invoicing.bank_country_id,
            "bank_details_locked": any(getattr(item.invoicing, field, None) for field in ("preferred_payment_method", "account_name", "account_number", "bank_name", "bank_branch", "swift_code", "iban", "bsb_code")),
            "bank_edit_request_pending": bool(item.invoicing.bank_edit_requested_at),
            "bank_edit_unlocked": bool(item.invoicing.bank_edit_unlocked_at),
            "tax_number": item.invoicing.tax_number,
            "billing_address": item.invoicing.billing_address,
            "billing_city": item.invoicing.billing_city,
            "billing_state": item.invoicing.billing_state,
            "billing_postal_code": item.invoicing.billing_postal_code,
        } if item.invoicing else None,
    })
    return data


def get_agent_activity(db: Session, agent_id: int, recent_limit: int = 10):
    """Return the operational data shown on the admin agent detail screen."""
    get_agent(db, agent_id)
    # A cancelled, declined, or refunded reservation remains in the activity
    # history, but is not a sale and must not inflate the commercial cards.
    sales_statuses_excluded = ("cancelled", "declined", "refunded")
    sales_query = db.query(Booking).filter(
        Booking.agent_id == agent_id,
        Booking.booking_status.notin_(sales_statuses_excluded),
    )
    totals = (
        db.query(
            func.count(Booking.id),
            func.count(distinct(Booking.customer_id)),
            func.coalesce(func.sum(Booking.final_amount), 0),
            func.coalesce(func.sum(Booking.amount_paid), 0),
            func.coalesce(func.sum(Booking.amount_pending), 0),
        )
        .filter(Booking.agent_id == agent_id)
        .one()
    )
    sales_totals = sales_query.with_entities(
        func.coalesce(func.sum(Booking.final_amount), 0),
        func.coalesce(func.sum(Booking.amount_paid), 0),
        func.coalesce(func.sum(Booking.amount_pending), 0),
    ).one()
    sales_currencies = sorted({
        str(currency or "USD").upper()
        for (currency,) in sales_query.with_entities(Booking.currency).distinct().all()
    })
    status_counts = dict(
        db.query(Booking.booking_status, func.count(Booking.id))
        .filter(Booking.agent_id == agent_id, Booking.booking_status.notin_(sales_statuses_excluded))
        .group_by(Booking.booking_status)
        .all()
    )
    recent = (
        db.query(Booking)
        .options(joinedload(Booking.customer))
        .filter(Booking.agent_id == agent_id)
        .order_by(Booking.created_at.desc(), Booking.id.desc())
        .limit(recent_limit)
        .all()
    )
    customer_rows = (
        db.query(Customer, func.count(Booking.id).label("booking_count"), func.coalesce(func.sum(Booking.final_amount), 0).label("booking_value"))
        .join(Booking, Booking.customer_id == Customer.id)
        .filter(Booking.agent_id == agent_id)
        .group_by(Customer.id)
        .order_by(func.max(Booking.created_at).desc())
        .limit(recent_limit)
        .all()
    )
    return {
        "summary": {
            "total_bookings": totals[0],
            "total_customers": totals[1],
            "sales_booking_value": str(sales_totals[0]),
            "amount_paid": str(sales_totals[1]),
            "amount_pending": str(sales_totals[2]),
            "reconciliation_difference": str((sales_totals[0] or 0) - (sales_totals[1] or 0) - (sales_totals[2] or 0)),
            "currency": sales_currencies[0] if len(sales_currencies) == 1 else None,
            "currencies": sales_currencies,
            "has_mixed_currencies": len(sales_currencies) > 1,
            "confirmed_bookings": status_counts.get("confirmed", 0),
            "completed_bookings": status_counts.get("completed", 0),
            "cancelled_bookings": status_counts.get("cancelled", 0),
        },
        "recent_bookings": [
            {
                "id": row.id,
                "booking_code": row.booking_code or str(row.id),
                "customer_id": row.customer_id,
                "customer_name": row.customer.full_name if row.customer else "",
                "tour_id": row.tour_id,
                "tour_name": row.tour_name,
                "tour_start_date": row.tour_start_date,
                "booking_status": row.booking_status,
                "payment_status": row.payment_status,
                "currency": row.currency,
                "final_amount": str(row.final_amount),
                "created_at": row.created_at,
            }
            for row in recent
        ],
        "customers": [
            {
                "id": customer.id,
                "customer_code": customer.customer_code,
                "full_name": customer.full_name,
                "email": customer.email,
                "phone": customer.phone,
                "status": customer.status,
                "booking_count": booking_count,
                "booking_value": str(booking_value),
            }
            for customer, booking_count, booking_value in customer_rows
        ],
    }


def list_agents(db: Session, page: int, limit: int, search: str = "", country_id: str = "", status: str = "", approval_status: str = "", start_date: str = "", end_date: str = "", sort_by: str = ""):
    query = db.query(Agent).options(
        joinedload(Agent.user),
        joinedload(Agent.country),
        joinedload(Agent.city),
        joinedload(Agent.business_info),
        joinedload(Agent.invoicing),
        selectinload(Agent.contacts),
        selectinload(Agent.documents),
    )
    return simple_paginate(filter_review_query(query, Agent, search=search, country_id=country_id, status=status, approval_status=approval_status, start_date=start_date, end_date=end_date, sort_by=sort_by, name_field="agent_name"), page, limit, serialize_agent)


def get_agent(db: Session, agent_id: int):
    return get_or_404(db, Agent, agent_id, "Agent")


def accept_agent_commission(db: Session, agent_id: int, actor: User, request: Request | None = None):
    """Records that the agent clicked "Yes" on the post-login commission-
    consent popup (CommissionConsentModal). Required before document upload
    -- see the gate in routers/agents.py's upload_agent_document. Also
    seeds the admin-configured default rate onto the agent's real payout
    fields (discount_type/discount_value) the first time, since -- unlike
    supplier's NULL-means-platform-minimum resolution -- those fields don't
    otherwise resolve to any global setting on their own; without this the
    accepted rate would just be a display number with no effect on payouts."""
    from app.services.settings import get_agent_default_commission
    item = get_agent(db, agent_id)
    if item.commission_accepted_at is None:
        item.commission_accepted_at = utcnow()
        if item.discount_type is None:
            item.discount_type = "percentage"
            item.discount_value = float(get_agent_default_commission(db))
        log_audit(db, actor=actor, action="accept_agent_commission", entity_type="agent", entity_id=item.id, request=request)
        db.commit()
        db.refresh(item)
    return serialize_agent(item, mask_bank_details=actor.id == item.user_id)


def export_agents_directory(db: Session) -> list[dict]:
    agents = (
        db.query(Agent)
        .options(
            joinedload(Agent.country),
            joinedload(Agent.city),
            selectinload(Agent.contacts),
            selectinload(Agent.documents),
        )
        .order_by(Agent.id.desc())
        .all()
    )
    rows = []
    for item in agents:
        primary_contact = next((c for c in item.contacts if c.is_primary), item.contacts[0] if item.contacts else None)
        rows.append({
            "agent_code": item.agent_code,
            "agent_name": item.agent_name,
            "agent_type": item.agent_type,
            "country": item.country.country_name if item.country else "",
            "city": item.city.city_name if item.city else "",
            "status": item.status,
            "approval_status": item.approval_status,
            "years_in_operation": item.years_in_operation,
            "contact_name": primary_contact.contact_name if primary_contact else "",
            "contact_email": primary_contact.email if primary_contact else "",
            "contact_phone": primary_contact.phone if primary_contact else "",
            "documents_count": len(item.documents),
            "discount_type": item.discount_type,
            "discount_value": item.discount_value,
            "created_at": item.created_at,
        })
    return rows


def bulk_approve_agents(db: Session, agent_ids: list[int], actor: User, request: Request | None = None, background_tasks: BackgroundTasks | None = None) -> list[dict]:
    results = []
    for agent_id in agent_ids:
        try:
            approve_agent(db, agent_id, actor, request, background_tasks)
            results.append({"id": agent_id, "ok": True})
        except HTTPException as error:
            db.rollback()
            results.append({"id": agent_id, "ok": False, "error": error.detail})
    return results


def bulk_reject_agents(db: Session, agent_ids: list[int], data: RejectRequest, actor: User, request: Request | None = None) -> list[dict]:
    results = []
    for agent_id in agent_ids:
        try:
            reject_agent(db, agent_id, data, actor, request)
            results.append({"id": agent_id, "ok": True})
        except HTTPException as error:
            db.rollback()
            results.append({"id": agent_id, "ok": False, "error": error.detail})
    return results


def create_agent(db: Session, data: AgentCreate, actor: User, request: Request | None = None):
    agent_data = data.model_dump(exclude={"email", "password"})
    if not agent_data.get("currency"):
        agent_data["currency"] = _derive_currency_for_country(db, agent_data.get("country_id"))
    if data.user_id is not None:
        linked_user = db.query(User).filter(User.id == data.user_id).first()
        if not linked_user or linked_user.user_type != "AGENT":
            raise HTTPException(status_code=400, detail="user_id must reference an existing AGENT account")
        if db.query(Agent).filter(Agent.user_id == data.user_id).first():
            raise HTTPException(status_code=409, detail="This user is already linked to another agent")
    elif data.email is not None and data.password is not None:
        email = str(data.email).strip().lower()
        if db.query(User).filter(User.email == email).first():
            raise HTTPException(status_code=409, detail="Email already exists")
        role = db.query(Role).filter(Role.slug == "agent-reseller", Role.is_active == True).first()
        if not role:
            raise HTTPException(status_code=400, detail="Agent accounts are not available")
        now = utcnow()
        linked_user = User(
            name=data.agent_name,
            email=email,
            password=hash_password(data.password),
            role_id=role.id,
            user_type="AGENT",
            is_active=True,
            approval_status="pending",
            email_verified=True,
            email_verified_at=now,
            password_created_at=now,
            account_status="ACTIVE",
        )
        db.add(linked_user)
        db.flush()
        db.add(UserRole(user_id=linked_user.id, role_id=role.id))
        agent_data["user_id"] = linked_user.id
    item = Agent(**agent_data)
    db.add(item)
    db.flush()
    item.agent_code = str(item.id)
    log_audit(db, actor=actor, action="create_agent", entity_type="agent", entity_id=item.id, new_values=serialize_agent(item), request=request)
    db.commit()
    db.refresh(item)
    return serialize_agent(item)


def update_agent(db: Session, agent_id: int, data: AgentUpdate, actor: User, request: Request | None = None):
    item = get_agent(db, agent_id)
    old = serialize_agent(item)
    update_data = data.model_dump(exclude_unset=True)
    contact_data = update_data.pop("contact", None)
    business_data = update_data.pop("business_info", None)
    invoicing_data = update_data.pop("invoicing", None)

    # Keep the historic business-info field and the canonical agent field in
    # sync. Older admin detail views read the former, while the agent profile
    # writes the latter. One source of truth prevents a saved value appearing
    # as a dash in the admin portal.
    if "years_in_operation" in update_data:
        business_data = {
            **(business_data or {}),
            "years_in_business": update_data["years_in_operation"],
        }
    elif business_data and "years_in_business" in business_data:
        update_data["years_in_operation"] = business_data["years_in_business"]

    # Like suppliers, a country change gets that country's currency unless an
    # administrator deliberately included a currency in the same update.
    if "country_id" in update_data and "currency" not in update_data:
        derived = _derive_currency_for_country(db, update_data["country_id"])
        if derived:
            update_data["currency"] = derived

    # country_id is the invoicing/billing country and must remain editable
    # after payment credentials are locked.
    bank_fields = {"preferred_payment_method", "account_name", "account_number", "bank_name", "bank_branch", "swift_code", "iban", "bsb_code", "bank_country_id"}
    existing_invoicing = getattr(item, "invoicing", None)
    if actor.id == item.user_id and existing_invoicing and invoicing_data:
        bank_is_locked = any(getattr(existing_invoicing, key, None) for key in bank_fields)
        if bank_is_locked and not getattr(existing_invoicing, "bank_edit_unlocked_at", None):
            changed_bank_fields = []
            for key in bank_fields.intersection(invoicing_data):
                submitted = invoicing_data[key]
                # A masked value is display-only and must never replace the
                # saved credential or be treated as an edit request.
                if isinstance(submitted, str) and "*" in submitted:
                    continue
                current = getattr(existing_invoicing, key, None)
                if (submitted or "") != (current or ""):
                    changed_bank_fields.append(key)
            if changed_bank_fields:
                raise HTTPException(status_code=400, detail="Bank details are locked after saving. Contact Tourvaa support to request a change.")
            # The self-service form can submit its complete invoicing object.
            # Remove unchanged credentials so a non-bank profile save cannot
            # overwrite them or trip the lock on a later request.
            for key in bank_fields:
                invoicing_data.pop(key, None)

    for key, value in update_data.items():
        setattr(item, key, value)

    if contact_data:
        primary = item.contacts[0] if item.contacts else None
        if not primary:
            primary = AgentContact(agent_id=item.id, is_primary=True)
            db.add(primary)
            item.contacts.append(primary)
        for key, value in contact_data.items():
            if value is not None:
                setattr(primary, key, value)
        if contact_data.get("first_name") is not None or contact_data.get("last_name") is not None:
            primary.contact_name = " ".join(part for part in [primary.first_name, primary.last_name] if part).strip()

    if business_data:
        if not item.business_info:
            item.business_info = AgentBusinessInfo(agent_id=item.id)
            db.add(item.business_info)
        if "landline" in business_data and (
            business_data["landline"] is None or business_data["landline"] != item.business_info.landline
        ):
            item.business_info.landline_display = None
        for key, value in business_data.items():
            if value is not None or key in {"landline", "landline_display"}:
                setattr(item.business_info, key, value)

    if invoicing_data:
        if not item.invoicing:
            item.invoicing = AgentInvoicing(agent_id=item.id)
            db.add(item.invoicing)
        for key, value in invoicing_data.items():
            if value is not None:
                setattr(item.invoicing, key, value)
        if actor.id == item.user_id and any(key in bank_fields for key in invoicing_data):
            item.invoicing.bank_edit_unlocked_at = None

    log_audit(db, actor=actor, action="update_agent", entity_type="agent", entity_id=item.id, old_values=old, new_values=serialize_agent(item), request=request)
    db.commit()
    db.refresh(item)
    return serialize_agent(item, mask_bank_details=actor.id == item.user_id)


def request_agent_bank_edit(db: Session, agent: Agent, actor: User, request: Request | None = None):
    if not agent.invoicing or not any(getattr(agent.invoicing, key, None) for key in ("account_number", "iban", "bsb_code", "swift_code")):
        raise HTTPException(status_code=400, detail="Save bank details before requesting an edit")
    if agent.invoicing.bank_edit_unlocked_at:
        return serialize_agent(agent, mask_bank_details=True)
    agent.invoicing.bank_edit_requested_at = utcnow()
    log_audit(db, actor=actor, action="request_agent_bank_edit", entity_type="agent", entity_id=agent.id, request=request)
    from app.utils.notification_triggers import notify_bank_detail_edit_requested
    notify_bank_detail_edit_requested(db, partner_type="agent", partner_id=agent.id, partner_name=agent.agent_name)
    db.commit(); db.refresh(agent)
    return serialize_agent(agent, mask_bank_details=True)


def unlock_agent_bank_edit(db: Session, agent_id: int, actor: User, request: Request | None = None):
    item = get_agent(db, agent_id)
    if not item.invoicing or not item.invoicing.bank_edit_requested_at:
        raise HTTPException(status_code=409, detail="No pending bank-detail edit request")
    item.invoicing.bank_edit_unlocked_at = utcnow()
    item.invoicing.bank_edit_unlocked_by = actor.id
    item.invoicing.bank_edit_requested_at = None
    log_audit(db, actor=actor, action="unlock_agent_bank_edit", entity_type="agent", entity_id=item.id, request=request)
    from app.utils.notification_triggers import notify_bank_detail_edit_decision
    notify_bank_detail_edit_decision(db, partner_type="agent", partner_id=item.id, partner_name=item.agent_name, user_id=item.user_id, approved=True)
    db.commit(); db.refresh(item)
    return serialize_agent(item)


def reject_agent_bank_edit(db: Session, agent_id: int, reason: str, actor: User, request: Request | None = None):
    item = get_agent(db, agent_id)
    if not item.invoicing or not item.invoicing.bank_edit_requested_at:
        raise HTTPException(status_code=409, detail="No pending bank-detail edit request")
    item.invoicing.bank_edit_requested_at = None
    log_audit(db, actor=actor, action="reject_agent_bank_edit", entity_type="agent", entity_id=item.id, new_values={"reason": reason}, request=request)
    from app.utils.notification_triggers import notify_bank_detail_edit_decision
    notify_bank_detail_edit_decision(db, partner_type="agent", partner_id=item.id, partner_name=item.agent_name, user_id=item.user_id, approved=False, reason=reason)
    db.commit(); db.refresh(item)
    return serialize_agent(item)


def approve_agent(db: Session, agent_id: int, actor: User, request: Request | None = None, background_tasks: BackgroundTasks | None = None):
    agent = get_agent(db, agent_id)
    # The formal verification path is strict. Keep the legacy direct-admin approval
    # path compatible for records created before document onboarding was introduced.
    if agent.approval_status == "admin_review_pending":
        approved_types = {
            document.document_type
            for document in agent.documents
            if document.status == "approved"
        }
        missing = sorted(REQUIRED_AGENT_DOCUMENT_TYPES - approved_types)
        if missing:
            labels = [AGENT_DOCUMENT_TYPES[item]["label"] for item in missing]
            raise HTTPException(
                status_code=400,
                detail=f"Approve all required documents first: {', '.join(labels)}",
            )
    return approve_item(db, agent, actor, "agent", serialize_agent, request, background_tasks)


def reject_agent(db: Session, agent_id: int, data: RejectRequest, actor: User, request: Request | None = None):
    return reject_item(db, get_agent(db, agent_id), data, actor, "agent", serialize_agent, request)


def partial_approve_agent(db: Session, agent_id: int, data: PartialApprovalRequest, actor: User, request: Request | None = None):
    return partial_approve_item(db, get_agent(db, agent_id), data, actor, "agent", serialize_agent, request)


def update_agent_discount(db: Session, agent_id: int, data: AgentDiscountRequest, actor: User, request: Request | None = None):
    item = get_agent(db, agent_id)
    old = serialize_agent(item)
    pending_request = item.commission_request_status == "pending"
    requested_type = item.commission_request_type or data.discount_type
    requested_value = item.commission_request_value if item.commission_request_value is not None else data.discount_value
    request_version = item.commission_requested_at.isoformat() if item.commission_requested_at else str(item.id)
    if data.discount_type == "percentage":
        from app.services.settings import get_agent_commission_max
        from decimal import Decimal
        maximum = get_agent_commission_max(db)
        if Decimal(str(data.discount_value)) > maximum:
            raise HTTPException(status_code=400, detail=f"Agent commission cannot exceed the platform maximum of {maximum}%")
    item.discount_type = data.discount_type
    item.discount_value = data.discount_value
    if pending_request:
        item.commission_request_status = "approved"
        item.commission_reviewed_at = utcnow()
        from app.utils.notification_triggers import notify_agent_commission_decision
        notify_agent_commission_decision(
            db,
            agent_id=item.id,
            agent_name=item.agent_name,
            user_id=item.user_id,
            approved=True,
            request_type=requested_type,
            request_value=requested_value,
            event_version=request_version,
        )
    log_audit(db, actor=actor, action="update_agent_discount", entity_type="agent", entity_id=item.id, old_values=old, new_values=serialize_agent(item), request=request)
    db.commit()
    db.refresh(item)
    return serialize_agent(item)


def reject_agent_commission_request(db: Session, agent_id: int, actor: User, request: Request | None = None):
    item = get_agent(db, agent_id)
    if item.commission_request_status != "pending":
        raise HTTPException(status_code=409, detail="No pending commission request to reject")
    old = serialize_agent(item)
    requested_type = item.commission_request_type or "percentage"
    requested_value = item.commission_request_value if item.commission_request_value is not None else 0
    request_version = item.commission_requested_at.isoformat() if item.commission_requested_at else str(item.id)
    item.commission_request_status = "rejected"
    item.commission_reviewed_at = utcnow()
    from app.utils.notification_triggers import notify_agent_commission_decision
    notify_agent_commission_decision(
        db,
        agent_id=item.id,
        agent_name=item.agent_name,
        user_id=item.user_id,
        approved=False,
        request_type=requested_type,
        request_value=requested_value,
        event_version=request_version,
    )
    log_audit(db, actor=actor, action="reject_agent_commission_request", entity_type="agent", entity_id=item.id, old_values=old, new_values=serialize_agent(item), request=request)
    db.commit()
    db.refresh(item)
    return serialize_agent(item)


def request_agent_commission(db: Session, user: User, data: AgentDiscountRequest, request: Request | None = None):
    item = db.query(Agent).filter(Agent.user_id == user.id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Agent profile not found")
    if item.commission_request_status == "pending":
        raise HTTPException(status_code=400, detail="A commission request is already pending")
    old = serialize_agent(item)
    item.commission_request_type = data.discount_type
    item.commission_request_value = data.discount_value
    item.commission_request_status = "pending"
    item.commission_requested_at = utcnow()
    item.commission_reviewed_at = None
    from app.utils.notification_triggers import notify_agent_commission_requested
    notify_agent_commission_requested(
        db,
        agent_id=item.id,
        agent_name=item.agent_name,
        request_type=item.commission_request_type,
        request_value=item.commission_request_value,
        event_version=item.commission_requested_at.isoformat(),
    )
    log_audit(db, actor=user, action="request_agent_commission", entity_type="agent", entity_id=item.id, old_values=old, new_values=serialize_agent(item), request=request)
    db.commit()
    db.refresh(item)
    return serialize_agent(item)


def submit_agent_verification(db: Session, user: User, request: Request | None = None):
    agent = db.query(Agent).filter(Agent.user_id == user.id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile not found")
    if agent.approval_status in {"approved", "approved_live"}:
        raise HTTPException(status_code=400, detail="Agent profile is already approved")
    ready_types = {
        document.document_type
        for document in agent.documents
        if document.status != "rejected"
    }
    missing = sorted(REQUIRED_AGENT_DOCUMENT_TYPES - ready_types)
    if missing:
        labels = [AGENT_DOCUMENT_TYPES[item]["label"] for item in missing]
        raise HTTPException(
            status_code=400,
            detail=f"Upload all required documents before submitting: {', '.join(labels)}",
        )
    old = serialize_agent(agent)
    agent.approval_status = "admin_review_pending"
    agent.status = "inactive"
    agent.rejection_reason = None
    agent.pending_requirements = None
    log_audit(db, actor=user, action="submit_agent_verification", entity_type="agent", entity_id=agent.id, old_values=old, new_values=serialize_agent(agent), request=request)
    try:
        from app.utils.notification_triggers import notify_agent_submitted_verification
        notify_agent_submitted_verification(db, agent_id=agent.id, agent_name=agent.agent_name, user_id=user.id)
    except Exception:
        logger.exception("Failed to send agent submitted-verification notification for agent_id=%s", agent.id)
    db.commit()
    db.refresh(agent)
    return serialize_agent(agent)


def review_agent_document(
    db: Session,
    agent_id: int,
    document_id: int,
    data: AgentDocumentReviewRequest,
    actor: User,
    request: Request | None = None,
):
    document = (
        db.query(AgentDocument)
        .filter(AgentDocument.id == document_id, AgentDocument.agent_id == agent_id)
        .first()
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found")
    if data.status == "rejected" and not data.rejection_reason:
        raise HTTPException(status_code=400, detail="Rejection reason is required")

    old = _document(document)
    document.status = data.status
    document.rejection_reason = data.rejection_reason if data.status == "rejected" else None
    document.reviewed_at = utcnow()
    document.reviewed_by = actor.id
    agent = get_agent(db, agent_id)
    if data.status == "rejected":
        label = AGENT_DOCUMENT_TYPES.get(document.document_type, {}).get("label", document.document_type)
        agent.approval_status = "partial_approved"
        agent.status = "inactive"
        agent.pending_requirements = f"Re-upload {label}: {data.rejection_reason}"
        if agent.user:
            agent.user.approval_status = "partial_approved"
    log_audit(
        db,
        actor=actor,
        action=f"{data.status}_agent_document",
        entity_type="agent_document",
        entity_id=document.id,
        old_values=old,
        new_values=_document(document),
        request=request,
    )
    db.commit()
    db.refresh(document)
    return _document(document)

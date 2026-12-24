import logging
from decimal import Decimal

from fastapi import BackgroundTasks, HTTPException, Request
from sqlalchemy import case, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.services.audit import log_audit
from app.utils.operations import (
    PartialApprovalRequest,
    RejectRequest,
    filter_review_query,
    get_or_404,
    reject_item,
    relationship_list,
    serialize_common_review,
    simple_paginate,
)
from app.utils.money import utcnow

from app.models.suppliers import Supplier, SupplierApprovalHistory, SupplierDocument, SupplierVehicle
from app.models.cms import Tour
from app.schemas.suppliers import (
    DocumentReviewRequest,
    SupplierCreate,
    SupplierUpdate,
    VehicleReviewRequest,
)
from app.auth.security import hash_password
from app.models.roles import Role
from app.models.users import User, UserRole

logger = logging.getLogger(__name__)


SUPPLIER_DOCUMENT_TYPES = {
    "company_registration": {"label": "Business Registration Certificate", "required": True},
    "operating_licence": {
        "label": "Relevant Operating Licence",
        "description": "Upload an applicable operating licence, such as a Transport Authority Licence or Passenger Service Licence.",
        "required": False,
    },
    "public_liability_insurance": {"label": "Public Liability Insurance Certificate", "required": False},
    "tourism_accreditation": {"label": "Tourism Accreditation", "required": False},
    "industry_certification": {"label": "Industry Certification", "required": False},
    "safety_certification": {"label": "Safety Certification", "required": False},
    "other_licences": {"label": "Other Licences", "required": False},
    "supporting_documents": {"label": "Additional Supporting Documents", "required": False},
}
REQUIRED_SUPPLIER_DOCUMENT_TYPES = {
    key for key, metadata in SUPPLIER_DOCUMENT_TYPES.items() if metadata["required"]
}


def _document_gaps(supplier: Supplier, *, require_approved: bool) -> list[str]:
    """Labels of required document types that are missing (or, when
    require_approved, not yet approved)."""
    by_type = {doc.document_type: doc for doc in supplier.documents}
    gaps = []
    for key in sorted(REQUIRED_SUPPLIER_DOCUMENT_TYPES):
        doc = by_type.get(key)
        if doc is None or (require_approved and (doc.status or "").lower() != "approved"):
            gaps.append(SUPPLIER_DOCUMENT_TYPES[key]["label"])
    return gaps


def _approval_history(item):
    # supplier_approval_history (migration 20260724_0034) may not exist yet on
    # every deployed database; degrade to an empty history instead of a 500
    # until that migration has run everywhere.
    try:
        history_rows = list(item.approval_history)
    except SQLAlchemyError:
        logger.exception("Failed to load approval_history for supplier %s", item.id)
        return []
    return [
        {
            "id": history.id,
            "from_status": history.from_status,
            "to_status": history.to_status,
            "notes": history.notes,
            "changed_by": history.changed_by,
            "created_at": history.created_at,
        }
        for history in history_rows
    ]


def _contact(item):
    return {key: getattr(item, key) for key in ["id", "contact_name", "first_name", "last_name", "designation", "phone", "email", "alternate_phone", "preferred_contact_method", "is_primary", "created_at", "updated_at"]}


def _document(item):
    file_path = item.file_path or ""
    if file_path.startswith("/private-documents/") or file_path.startswith("cloudinary:"):
        file_url = f"/api/private-documents/supplier/{item.id}"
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
        "notes": item.rejection_reason,
        "uploaded_at": item.uploaded_at,
        "reviewed_at": item.reviewed_at,
        "reviewed_by": item.reviewed_by,
    }


def _vehicle_file_url(vehicle_id: int, raw: str, field: str, index: int | None = None) -> str:
    """Resolve a stored vehicle file value to a browser-usable URL.

    New uploads are stored as a "cloudinary:<type>:<id>" marker (private,
    authenticated delivery) and proxied through private_documents.py so a
    fresh signed URL is generated per access - same pattern as
    SupplierDocument (see _document() above). Pre-existing rows uploaded
    before this file's privacy fix may still hold a plain public URL or a
    legacy /storage/ path; those are returned unchanged for backward
    compatibility.
    """
    if not raw:
        return ""
    if raw.startswith("cloudinary:"):
        suffix = f"/photo/{index}" if index is not None else f"/{field}"
        return f"/api/private-documents/vehicle/{vehicle_id}{suffix}"
    if raw.startswith("http") or raw.startswith("/"):
        return raw
    return "/storage/" + raw


def _serialize_vehicle(v) -> dict:
    import json
    photos_raw = v.vehicle_photos or ""
    try:
        photos = json.loads(photos_raw) if photos_raw else []
    except Exception:
        photos = [p for p in photos_raw.split(",") if p.strip()]
    return {
        "id": v.id,
        "make": v.make or "",
        "model": v.model or "",
        "vehicle_type": getattr(v, "vehicle_type", "") or "",
        "registration_number": getattr(v, "registration_number", "") or "",
        "year": v.year,
        "capacity": v.capacity,
        "fitness_certificate": _vehicle_file_url(v.id, v.fitness_certificate or "", "fitness_certificate"),
        "insurance_document": _vehicle_file_url(v.id, v.insurance_document or "", "insurance_document"),
        "vehicle_photos": [_vehicle_file_url(v.id, p, "photo", index=i) for i, p in enumerate(photos)],
        "approval_status": v.approval_status,
        "rejection_reason": v.rejection_reason,
        "reviewed_at": str(v.reviewed_at) if v.reviewed_at else "",
        "reviewed_by": v.reviewed_by,
        "created_at": str(v.created_at) if v.created_at else "",
    }


def _mask_bank_identifier(value: str | None) -> str:
    """Return an account identifier suitable for the supplier self-service view."""
    value = (value or "").strip()
    if not value:
        return ""
    return f"{'*' * max(0, len(value) - 4)}{value[-4:]}"


def serialize_supplier(item: Supplier, *, mask_bank_details: bool = False):
    # The address and the initial named contact are owned by the linked User
    # account, not by the Supplier table.  Include them in the staff payload
    # so an admin reviewing a registration sees the information the supplier
    # actually submitted, without copying it into a second source of truth.
    account = item.user
    registration_contact = {
        "full_name": account.name,
        "email": account.email,
        "phone": account.phone or account.mobile_number or "",
    } if account else None
    data = serialize_common_review(item, "supplier_name", "supplier_code")
    data.update(
        {
            "supplier_type": item.supplier_type,
            "currency": item.currency,
            "commission_percentage": str(item.commission_percentage) if item.commission_percentage is not None else None,
            "onboarding_completed_at": item.onboarding_completed_at,
            "commission_accepted_at": item.commission_accepted_at,
            # A supplier's uploaded company logo is stored on its linked
            # account. Include it in the staff-only detail payload so the
            # registration review is not missing an item visible in the
            # supplier's Company Details form.
            "business_logo": account.profile_image if account else "",
            "business_address": account.address if account else "",
            "registration_contact": registration_contact,
            "contacts": relationship_list(item.contacts, _contact),
            "vehicles": relationship_list(item.vehicles, _serialize_vehicle),
            "documents": relationship_list(item.documents, _document),
            "approval_history": _approval_history(item),
            "business_info": {
                "years_in_business": item.business_info.years_in_business,
                "certificate_of_incorporation": item.business_info.certificate_of_incorporation,
                "monthly_customers_count": item.business_info.monthly_customers_count,
                "target_market": item.business_info.target_market,
                "destinations_sold": item.business_info.destinations_sold,
                "gst_tax_number": item.business_info.gst_tax_number,
                "business_registration_number": item.business_info.business_registration_number,
                "trading_name": item.business_info.trading_name,
                "business_email": item.business_info.business_email,
                "landline": item.business_info.landline,
                "website_url": item.business_info.website_url,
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
                "swift_code": item.invoicing.swift_code,
                "iban": _mask_bank_identifier(item.invoicing.iban) if mask_bank_details else item.invoicing.iban,
                "bank_country_id": item.invoicing.bank_country_id,
                "country_id": item.invoicing.country_id,
                "bank_details_locked": any(
                    getattr(item.invoicing, key, None)
                    for key in ("preferred_payment_method", "account_name", "account_number", "bank_name", "bank_branch", "swift_code", "iban", "bank_country_id")
                ),
                "bank_edit_request_pending": bool(item.invoicing.bank_edit_requested_at),
                "bank_edit_unlocked": bool(item.invoicing.bank_edit_unlocked_at),
                "tax_number": item.invoicing.tax_number,
                "billing_address": item.invoicing.billing_address,
                "billing_city": item.invoicing.billing_city,
                "billing_state": item.invoicing.billing_state,
                "billing_postal_code": item.invoicing.billing_postal_code,
            } if item.invoicing else None,
        }
    )
    return data


def list_suppliers(db: Session, page: int, limit: int, search: str = "", country_id: str = "", status: str = "", approval_status: str = "", start_date: str = "", end_date: str = "", sort_by: str = ""):
    base_query = db.query(Supplier).options(
        joinedload(Supplier.user),
        joinedload(Supplier.country),
        joinedload(Supplier.city),
        joinedload(Supplier.business_info),
        joinedload(Supplier.invoicing),
        selectinload(Supplier.contacts),
        selectinload(Supplier.vehicles),
        selectinload(Supplier.documents),
    )
    query = filter_review_query(base_query, Supplier, search=search, country_id=country_id, status=status, approval_status=approval_status, start_date=start_date, end_date=end_date, sort_by=sort_by, name_field="supplier_name")
    result = simple_paginate(query, page, limit, serialize_supplier)
    supplier_ids = [item["id"] for item in result["items"]]
    if not supplier_ids:
        return result

    tour_counts = {
        supplier_id: {"published": int(published or 0), "draft": int(draft or 0)}
        for supplier_id, published, draft in (
            db.query(
                Tour.supplier_id,
                func.sum(case((Tour.status == "published", 1), else_=0)),
                func.sum(case((Tour.status == "draft", 1), else_=0)),
            )
            .filter(Tour.supplier_id.in_(supplier_ids))
            .group_by(Tour.supplier_id)
            .all()
        )
    }
    for item in result["items"]:
        counts = tour_counts.get(item["id"], {"published": 0, "draft": 0})
        item["number_of_tours"] = counts["published"]
        item["draft_tours"] = counts["draft"]
    return result


def get_supplier(db: Session, supplier_id: int):
    item = (
        db.query(Supplier)
        .options(
            joinedload(Supplier.user),
            joinedload(Supplier.country),
            joinedload(Supplier.city),
            joinedload(Supplier.business_info),
            joinedload(Supplier.invoicing),
            selectinload(Supplier.contacts),
            selectinload(Supplier.vehicles),
            selectinload(Supplier.documents),
            selectinload(Supplier.approval_history),
        )
        .filter(Supplier.id == supplier_id)
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Supplier not found")
    return item


def export_suppliers_directory(db: Session) -> list[dict]:
    # Flat directory export -- distinct from /reports/exports?report=suppliers,
    # which exports per-supplier revenue/booking counts, not the directory itself.
    suppliers = (
        db.query(Supplier)
        .options(
            joinedload(Supplier.country),
            joinedload(Supplier.city),
            selectinload(Supplier.contacts),
            selectinload(Supplier.documents),
            selectinload(Supplier.vehicles),
        )
        .order_by(Supplier.id.desc())
        .all()
    )
    rows = []
    for item in suppliers:
        primary_contact = next((c for c in item.contacts if c.is_primary), item.contacts[0] if item.contacts else None)
        rows.append({
            "supplier_code": item.supplier_code,
            "supplier_name": item.supplier_name,
            "supplier_type": item.supplier_type,
            "country": item.country.country_name if item.country else "",
            "city": item.city.city_name if item.city else "",
            "status": item.status,
            "approval_status": item.approval_status,
            "years_in_operation": item.years_in_operation,
            "contact_name": primary_contact.contact_name if primary_contact else "",
            "contact_email": primary_contact.email if primary_contact else "",
            "contact_phone": primary_contact.phone if primary_contact else "",
            "documents_count": len(item.documents),
            "vehicles_count": len(item.vehicles),
            "created_at": item.created_at,
        })
    return rows


def _derive_currency_for_country(db: Session, country_id: int | None) -> str | None:
    """Best-effort auto-fill: the country's own currency_code, or None."""
    if not country_id:
        return None
    from app.models.cms import Country
    country = db.query(Country).filter(Country.id == country_id).first()
    return country.currency_code or None if country else None


def create_supplier(db: Session, data: SupplierCreate, actor: User, request: Request | None = None):
    supplier_data = data.model_dump(exclude={"email", "password"})
    if not supplier_data.get("currency"):
        supplier_data["currency"] = _derive_currency_for_country(db, supplier_data.get("country_id"))
    if data.user_id is not None:
        linked_user = db.query(User).filter(User.id == data.user_id).first()
        if not linked_user or linked_user.user_type != "SUPPLIER":
            raise HTTPException(status_code=400, detail="user_id must reference an existing SUPPLIER account")
        already_linked = db.query(Supplier).filter(Supplier.user_id == data.user_id).first()
        if already_linked:
            raise HTTPException(status_code=409, detail="This user is already linked to another supplier")
    elif data.email is not None and data.password is not None:
        email = str(data.email).strip().lower()
        if db.query(User).filter(User.email == email).first():
            raise HTTPException(status_code=409, detail="Email already exists")
        role = db.query(Role).filter(Role.slug == "supplier", Role.is_active == True).first()
        if not role:
            raise HTTPException(status_code=400, detail="Supplier accounts are not available")
        now = utcnow()
        linked_user = User(
            name=data.supplier_name,
            email=email,
            password=hash_password(data.password),
            role_id=role.id,
            user_type="SUPPLIER",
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
        supplier_data["user_id"] = linked_user.id
    item = Supplier(**supplier_data)
    db.add(item)
    db.flush()
    log_audit(db, actor=actor, action="create_supplier", entity_type="supplier", entity_id=item.id, new_values=serialize_supplier(item), request=request)
    db.commit()
    db.refresh(item)
    return serialize_supplier(item)


def update_supplier(db: Session, supplier_id: int, data: SupplierUpdate, actor: User, request: Request | None = None):
    item = get_supplier(db, supplier_id)
    old = serialize_supplier(item)
    
    update_data = data.model_dump(exclude_unset=True)
    contact_data = update_data.pop("contact", None)
    business_data = update_data.pop("business_info", None)
    invoicing_data = update_data.pop("invoicing", None)

    bank_fields = {"preferred_payment_method", "account_name", "account_number", "bank_name", "bank_branch", "swift_code", "iban", "bank_country_id"}
    existing_invoicing = getattr(item, "invoicing", None)
    if actor.id == item.user_id and existing_invoicing and invoicing_data and any(key in bank_fields for key in invoicing_data):
        if any(getattr(existing_invoicing, key, None) for key in bank_fields) and not existing_invoicing.bank_edit_unlocked_at:
            raise HTTPException(status_code=400, detail="Bank details are locked after saving. Contact Tourvaa support to request a change.")

    if "commission_percentage" in update_data and update_data["commission_percentage"] is not None:
        from app.services.settings import get_commission_percentage
        minimum = get_commission_percentage(db)
        requested_commission = Decimal(str(update_data["commission_percentage"]))
        current_commission = Decimal(str(item.commission_percentage)) if item.commission_percentage is not None else minimum
        if requested_commission < minimum:
            raise HTTPException(status_code=400, detail=f"Commission percentage cannot be lower than the platform minimum of {minimum}%")
        # Supplier self-service is intentionally increase-only. Keeping this
        # here (rather than only in the profile UI) prevents an API client
        # from reducing an agreed commercial rate.
        if actor.id == item.user_id and requested_commission < current_commission:
            raise HTTPException(status_code=400, detail=f"Commission percentage can only be increased from the current {current_commission}% rate")

    # If the country changed and the caller didn't also explicitly set a
    # currency in this same request, re-derive the currency from the new
    # country - a manually-set currency (present in update_data) always wins.
    if "country_id" in update_data and "currency" not in update_data:
        derived = _derive_currency_for_country(db, update_data["country_id"])
        if derived:
            update_data["currency"] = derived

    for key, value in update_data.items():
        setattr(item, key, value)
        
    if contact_data:
        if not item.contacts:
            from app.models.suppliers import SupplierContact
            new_contact = SupplierContact(supplier_id=item.id, is_primary=True)
            db.add(new_contact)
            item.contacts.append(new_contact)
        # contact_data only contains keys the caller explicitly set (see
        # model_dump(exclude_unset=True) above), so an explicit null here is
        # intentional and must be applied, not skipped.
        for k, v in contact_data.items():
            setattr(item.contacts[0], k, v)
        if contact_data.get("first_name") is not None or contact_data.get("last_name") is not None:
            item.contacts[0].contact_name = " ".join(part for part in [item.contacts[0].first_name, item.contacts[0].last_name] if part).strip()

    if business_data:
        if not item.business_info:
            from app.models.suppliers import SupplierBusinessInfo
            item.business_info = SupplierBusinessInfo(supplier_id=item.id)
            db.add(item.business_info)
        for k, v in business_data.items():
            setattr(item.business_info, k, v)

    if invoicing_data:
        if not item.invoicing:
            from app.models.suppliers import SupplierInvoicing
            item.invoicing = SupplierInvoicing(supplier_id=item.id)
            db.add(item.invoicing)
        for k, v in invoicing_data.items():
            setattr(item.invoicing, k, v)
        if actor.id == item.user_id and any(key in bank_fields for key in invoicing_data):
            item.invoicing.bank_edit_unlocked_at = None
                
    log_audit(db, actor=actor, action="update_supplier", entity_type="supplier", entity_id=item.id, old_values=old, new_values=serialize_supplier(item), request=request)
    db.commit()
    db.refresh(item)
    return serialize_supplier(item, mask_bank_details=actor.id == item.user_id)


def request_supplier_bank_edit(db: Session, supplier: Supplier, actor: User, request: Request | None = None):
    if not supplier.invoicing or not any(getattr(supplier.invoicing, key, None) for key in ("account_number", "iban", "swift_code")):
        raise HTTPException(status_code=400, detail="Save bank details before requesting an edit")
    if supplier.invoicing.bank_edit_unlocked_at:
        return serialize_supplier(supplier, mask_bank_details=True)
    supplier.invoicing.bank_edit_requested_at = utcnow()
    log_audit(db, actor=actor, action="request_supplier_bank_edit", entity_type="supplier", entity_id=supplier.id, request=request)
    from app.utils.notification_triggers import notify_bank_detail_edit_requested
    notify_bank_detail_edit_requested(db, partner_type="supplier", partner_id=supplier.id, partner_name=supplier.supplier_name)
    db.commit(); db.refresh(supplier)
    return serialize_supplier(supplier, mask_bank_details=True)


def unlock_supplier_bank_edit(db: Session, supplier_id: int, actor: User, request: Request | None = None):
    item = get_supplier(db, supplier_id)
    if not item.invoicing or not item.invoicing.bank_edit_requested_at:
        raise HTTPException(status_code=409, detail="No pending bank-detail edit request")
    item.invoicing.bank_edit_unlocked_at = utcnow()
    item.invoicing.bank_edit_unlocked_by = actor.id
    item.invoicing.bank_edit_requested_at = None
    log_audit(db, actor=actor, action="unlock_supplier_bank_edit", entity_type="supplier", entity_id=item.id, request=request)
    from app.utils.notification_triggers import notify_bank_detail_edit_decision
    notify_bank_detail_edit_decision(db, partner_type="supplier", partner_id=item.id, partner_name=item.supplier_name, user_id=item.user_id, approved=True)
    db.commit(); db.refresh(item)
    return serialize_supplier(item)


def reject_supplier_bank_edit(db: Session, supplier_id: int, reason: str, actor: User, request: Request | None = None):
    item = get_supplier(db, supplier_id)
    if not item.invoicing or not item.invoicing.bank_edit_requested_at:
        raise HTTPException(status_code=409, detail="No pending bank-detail edit request")
    item.invoicing.bank_edit_requested_at = None
    log_audit(db, actor=actor, action="reject_supplier_bank_edit", entity_type="supplier", entity_id=item.id, new_values={"reason": reason}, request=request)
    from app.utils.notification_triggers import notify_bank_detail_edit_decision
    notify_bank_detail_edit_decision(db, partner_type="supplier", partner_id=item.id, partner_name=item.supplier_name, user_id=item.user_id, approved=False, reason=reason)
    db.commit(); db.refresh(item)
    return serialize_supplier(item)


def complete_supplier_onboarding(db: Session, supplier_id: int, actor: User, request: Request | None = None):
    item = get_supplier(db, supplier_id)
    if item.onboarding_completed_at is None:
        item.onboarding_completed_at = utcnow()
        log_audit(db, actor=actor, action="complete_supplier_onboarding", entity_type="supplier", entity_id=item.id, request=request)
        db.commit()
        db.refresh(item)
    return serialize_supplier(item)


def accept_supplier_commission(db: Session, supplier_id: int, actor: User, request: Request | None = None):
    """Records that the supplier clicked "Yes" on the post-login commission-
    consent popup (CommissionConsentModal). Required before document upload
    -- see the gate in routers/suppliers.py's upload_supplier_document."""
    item = get_supplier(db, supplier_id)
    if item.commission_accepted_at is None:
        item.commission_accepted_at = utcnow()
        log_audit(db, actor=actor, action="accept_supplier_commission", entity_type="supplier", entity_id=item.id, request=request)
        db.commit()
        db.refresh(item)
    return serialize_supplier(item)


def approve_supplier(
    db: Session,
    supplier_id: int,
    actor: User,
    request: Request | None = None,
    background_tasks: BackgroundTasks | None = None,
):
    item = get_supplier(db, supplier_id)
    if not item.user or item.user.user_type != "SUPPLIER":
        raise HTTPException(status_code=400, detail="Supplier account is invalid")
    if not item.user.email_verified:
        raise HTTPException(status_code=409, detail="Supplier email must be verified before approval")
    if item.user.account_status != "ACTIVE" or not item.user.is_active:
        raise HTTPException(status_code=409, detail="Supplier account must be active before approval")
    if (item.approval_status or "").upper() == "APPROVED":
        raise HTTPException(status_code=409, detail="Supplier is already approved")
    rejected = [SUPPLIER_DOCUMENT_TYPES.get(d.document_type, {}).get("label", d.document_type) for d in item.documents if (d.status or "").lower() == "rejected"]
    if rejected:
        raise HTTPException(status_code=409, detail=f"Resolve rejected documents before approving: {', '.join(rejected)}")

    old = serialize_supplier(item)
    previous_status = item.approval_status
    now = utcnow()
    item.approval_status = "approved"
    item.status = "active"
    item.approved_at = now
    item.approved_by = actor.id
    item.rejection_reason = None
    item.pending_requirements = None
    # Deliberately leave commission_percentage untouched (null) here rather
    # than filling it in with today's platform minimum: a null rate always
    # live-resolves to the current platform minimum (get_commission_percentage)
    # at every booking, calculator call and UI read, so it stays in sync
    # automatically whenever admin changes the platform-wide setting - no
    # per-supplier update needed. Filling in a concrete number here would
    # freeze that supplier out of future platform-wide changes until an
    # admin/supplier explicitly edits it again. Admin can still give this
    # supplier an explicit override rate via update_supplier at any time.
    item.user.approval_status = "approved"
    item.user.admin_verified = True
    item.user.admin_verified_at = now
    item.user.admin_verified_by = actor.id
    approval_event = SupplierApprovalHistory(
        supplier_id=item.id,
        from_status=previous_status,
        to_status="approved",
        notes="Supplier operational access approved",
        changed_by=actor.id,
    )
    db.add(approval_event)
    log_audit(
        db,
        actor=actor,
        action="approve_supplier",
        entity_type="supplier",
        entity_id=item.id,
        old_values=old,
        new_values=serialize_supplier(item),
        request=request,
    )
    # The approval itself must be committed before a background delivery can
    # consume its durable notification record.  Email remains best-effort and
    # therefore must never undo the valid approval.
    db.commit()
    db.refresh(item)
    try:
        from app.utils.notification_triggers import notify_supplier_approved
        notify_supplier_approved(
            db,
            supplier_id=item.id,
            supplier_name=item.supplier_name,
            user_id=item.user_id,
            background_tasks=background_tasks,
            event_version=str(approval_event.id),
        )
    except Exception:
        logger.exception("Failed to send supplier approval notification for supplier_id=%s", item.id)
    db.commit()
    db.refresh(item)
    return serialize_supplier(item)


def reject_supplier(db: Session, supplier_id: int, data: RejectRequest, actor: User, request: Request | None = None):
    # Rejection is terminal and must not be conflated with the actionable
    # "more information required" workflow.  The shared operation records the
    # rejection history, disables operational access, and reserves the
    # supplier_rejected lifecycle email without making SMTP a business blocker.
    return reject_item(db, get_supplier(db, supplier_id), data, actor, "supplier", serialize_supplier, request)


def bulk_approve_suppliers(
    db: Session,
    supplier_ids: list[int],
    actor: User,
    request: Request | None = None,
    background_tasks: BackgroundTasks | None = None,
) -> list[dict]:
    results = []
    for supplier_id in supplier_ids:
        try:
            approve_supplier(db, supplier_id, actor, request, background_tasks)
            results.append({"id": supplier_id, "ok": True})
        except HTTPException as error:
            db.rollback()
            results.append({"id": supplier_id, "ok": False, "error": error.detail})
    return results


def bulk_reject_suppliers(db: Session, supplier_ids: list[int], data: RejectRequest, actor: User, request: Request | None = None) -> list[dict]:
    results = []
    for supplier_id in supplier_ids:
        try:
            reject_supplier(db, supplier_id, data, actor, request)
            results.append({"id": supplier_id, "ok": True})
        except HTTPException as error:
            db.rollback()
            results.append({"id": supplier_id, "ok": False, "error": error.detail})
    return results


def partial_approve_supplier(db: Session, supplier_id: int, data: PartialApprovalRequest, actor: User, request: Request | None = None):
    item = get_supplier(db, supplier_id)
    old = serialize_supplier(item)
    previous_status = item.approval_status
    item.approval_status = "more_information_required"
    item.admin_comments = data.admin_comments
    item.pending_requirements = data.pending_requirements
    if item.user:
        item.user.approval_status = "more_information_required"
    db.add(SupplierApprovalHistory(
        supplier_id=item.id,
        from_status=previous_status,
        to_status="more_information_required",
        notes=data.pending_requirements or data.admin_comments,
        changed_by=actor.id,
    ))
    log_audit(db, actor=actor, action="request_supplier_information", entity_type="supplier", entity_id=item.id, old_values=old, new_values=serialize_supplier(item), request=request)
    try:
        from app.utils.notification_triggers import notify_supplier_reupload_requested
        notify_supplier_reupload_requested(db, supplier_id=item.id, supplier_name=item.supplier_name, requirements=data.pending_requirements, user_id=item.user_id)
    except Exception:
        logger.exception("Failed to send supplier reupload-requested notification for supplier_id=%s", item.id)
    db.commit()
    db.refresh(item)
    return serialize_supplier(item)


def set_supplier_account_status(
    db: Session,
    supplier_id: int,
    account_status: str,
    actor: User,
    *,
    reason: str = "",
    request: Request | None = None,
):
    item = get_supplier(db, supplier_id)
    if not item.user or item.user.user_type != "SUPPLIER":
        raise HTTPException(status_code=400, detail="Supplier account is invalid")
    old_status = item.user.account_status
    normalized = account_status.upper()
    item.user.account_status = normalized
    item.user.is_active = normalized == "ACTIVE"
    item.status = "active" if normalized == "ACTIVE" else normalized.lower()
    if normalized in {"INACTIVE", "SUSPENDED", "LOCKED"}:
        item.user.deactivated_at = utcnow()
        item.user.deactivated_by = actor.id
        item.user.deactivation_reason = reason or normalized.title()
        item.user.token_version += 1
    else:
        item.user.deactivated_at = None
        item.user.deactivated_by = None
        item.user.deactivation_reason = None
    from app.models.users import UserStatusHistory
    db.add(UserStatusHistory(
        user_id=item.user.id,
        from_status=old_status,
        to_status=normalized,
        reason=reason or f"Supplier account {normalized.lower()}",
        changed_by=actor.id,
    ))
    log_audit(
        db,
        actor=actor,
        action=f"{normalized.lower()}_supplier",
        entity_type="supplier",
        entity_id=item.id,
        old_values={"account_status": old_status},
        new_values={"account_status": normalized},
        request=request,
    )
    try:
        from app.utils.notification_triggers import notify_supplier_account_status
        notify_supplier_account_status(
            db,
            supplier_id=item.id,
            supplier_name=item.supplier_name,
            account_status=normalized,
            reason=reason,
            user_id=item.user_id,
        )
    except Exception:
        logger.exception("Failed to send supplier account-status notification for supplier_id=%s", item.id)
    db.commit()
    db.refresh(item)
    return serialize_supplier(item)


def _submit_supplier_verification(db: Session, supplier: Supplier, actor: User, request: Request | None = None):
    if (supplier.approval_status or "").upper() == "APPROVED":
        raise HTTPException(status_code=409, detail="Supplier is already approved")
    if supplier.user and (supplier.user.account_status != "ACTIVE" or not supplier.user.is_active):
        raise HTTPException(status_code=409, detail="This supplier account is not active. Contact support to reactivate it before submitting.")
    gaps = _document_gaps(supplier, require_approved=False)
    if gaps:
        raise HTTPException(status_code=400, detail=f"Upload all required documents before submitting. Missing: {', '.join(gaps)}")
    old = serialize_supplier(supplier)
    supplier.approval_status = "pending"
    supplier.status = "active"
    supplier.rejection_reason = None
    supplier.pending_requirements = None
    log_audit(db, actor=actor, action="submit_supplier_verification", entity_type="supplier", entity_id=supplier.id, old_values=old, new_values=serialize_supplier(supplier), request=request)
    db.commit()
    db.refresh(supplier)
    try:
        from app.utils.notification_triggers import notify_supplier_submitted_verification
        notify_supplier_submitted_verification(db, supplier_id=supplier.id, supplier_name=supplier.supplier_name, user_id=supplier.user_id)
        db.commit()
    except Exception:
        logger.exception("Failed to send supplier submitted-verification notification for supplier_id=%s", supplier.id)
    return serialize_supplier(supplier)


def submit_supplier_verification(db: Session, user: User, request: Request | None = None):
    supplier = db.query(Supplier).filter(Supplier.user_id == user.id).first()
    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier profile not found")
    return _submit_supplier_verification(db, supplier, user, request)


def submit_supplier_verification_for(db: Session, supplier_id: int, actor: User, request: Request | None = None):
    supplier = get_supplier(db, supplier_id)
    if supplier.user_id != actor.id:
        from app.auth.permissions import expand_permission_slugs, get_user_role_ids
        from app.models.permissions import Permission, RolePermission

        role_ids = get_user_role_ids(actor)
        allowed_slugs = expand_permission_slugs(("suppliers.edit", "update-suppliers"))
        allowed = (
            db.query(Permission)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .filter(RolePermission.role_id.in_(role_ids))
            .filter(Permission.slug.in_(allowed_slugs))
            .filter(Permission.is_active == True)
            .first()
        )
        if not allowed:
            raise HTTPException(status_code=403, detail="Permission denied")
    return _submit_supplier_verification(db, supplier, actor, request)


def review_supplier_document(db: Session, supplier_id: int, document_id: int, data: DocumentReviewRequest, actor: User, request: Request | None = None):
    document = (
        db.query(SupplierDocument)
        .filter(SupplierDocument.id == document_id, SupplierDocument.supplier_id == supplier_id)
        .first()
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found")

    old = _document(document)
    document.status = data.status
    document.rejection_reason = data.rejection_reason if data.status == "rejected" else None
    document.reviewed_at = utcnow()
    document.reviewed_by = actor.id

    log_audit(
        db,
        actor=actor,
        action=f"{data.status}_supplier_document",
        entity_type="supplier_document",
        entity_id=document.id,
        old_values=old,
        new_values=_document(document),
        request=request,
    )
    db.commit()
    db.refresh(document)
    return _document(document)


def review_supplier_vehicle(db: Session, supplier_id: int, vehicle_id: int, data: VehicleReviewRequest, actor: User, request: Request | None = None):
    vehicle = (
        db.query(SupplierVehicle)
        .filter(SupplierVehicle.id == vehicle_id, SupplierVehicle.supplier_id == supplier_id)
        .first()
    )
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    old = {"id": vehicle.id, "approval_status": vehicle.approval_status, "rejection_reason": vehicle.rejection_reason}
    vehicle.approval_status = data.approval_status
    vehicle.rejection_reason = data.rejection_reason if data.approval_status == "rejected" else None
    vehicle.reviewed_at = utcnow()
    vehicle.reviewed_by = actor.id

    log_audit(
        db,
        actor=actor,
        action=f"{data.approval_status}_supplier_vehicle",
        entity_type="supplier_vehicle",
        entity_id=vehicle.id,
        old_values=old,
        new_values={"id": vehicle.id, "approval_status": vehicle.approval_status, "rejection_reason": vehicle.rejection_reason},
        request=request,
    )
    db.commit()
    db.refresh(vehicle)
    return _serialize_vehicle(vehicle)

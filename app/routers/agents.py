from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, HTTPException, UploadFile, File, Form
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.agents import Agent
from pydantic import BaseModel
from app.schemas.agents import AgentCreate, AgentDiscountRequest, AgentDocumentReviewRequest, AgentSelfUpdate, AgentUpdate
from app.services.agents import AGENT_DOCUMENT_TYPES, accept_agent_commission, approve_agent, bulk_approve_agents, bulk_reject_agents, create_agent, export_agents_directory, get_agent, get_agent_activity, list_agents, partial_approve_agent, reject_agent, reject_agent_bank_edit, reject_agent_commission_request, request_agent_bank_edit, request_agent_commission, review_agent_document, serialize_agent, submit_agent_verification, unlock_agent_bank_edit, update_agent, update_agent_discount
from app.schemas.auth import UnifiedRegisterSchema, VerifyEmailSchema
from app.services.auth import register_unified_user, verify_email
from app.auth.permissions import get_current_user, require_any_permission, get_user_role_ids, expand_permission_slugs, _is_agent
from app.utils.pagination import pagination_params
from app.utils.operations import PartialApprovalRequest, RejectRequest
from app.utils.ratelimit import check_rate_limit
from app.models.permissions import Permission, RolePermission
from app.models.users import User

router = APIRouter(prefix="/agents", tags=["Agents"])


def _has_any_permission(db: Session, current_user: User, *permission_slugs: str) -> bool:
    role_ids = get_user_role_ids(current_user)
    allowed_slugs = expand_permission_slugs(permission_slugs)
    return (
        db.query(Permission)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .filter(RolePermission.role_id.in_(role_ids))
        .filter(Permission.slug.in_(allowed_slugs))
        .filter(Permission.is_active == True)
        .first()
    ) is not None


def _require_agent_owner_or_permission(db: Session, current_user: User, agent: Agent, *permission_slugs: str):
    if agent.user_id == current_user.id:
        return
    if not _has_any_permission(db, current_user, *permission_slugs):
        raise HTTPException(status_code=403, detail="Permission denied")


def _agent_activity_for_actor(db: Session, current_user: User, agent_id: int):
    activity = get_agent_activity(db, agent_id)
    if not _has_any_permission(db, current_user, "bookings.view", "view-bookings"):
        activity["recent_bookings"] = []
    if not _has_any_permission(db, current_user, "customers.view", "view-customers"):
        activity["customers"] = []
    return activity


@router.post("/register")
def register_agent(data: UnifiedRegisterSchema, db: Session = Depends(get_db)):
    if data.account_type != "AGENT":
        raise HTTPException(status_code=422, detail="account_type must be AGENT")
    user = register_unified_user(db, data)
    return {"status": "success", "message": "Verification email sent", "data": {"id": user.id, "email": user.email, "approval_status": user.approval_status, "verification_required": True}}


@router.post("/verify-email")
def verify_agent_email(data: VerifyEmailSchema, db: Session = Depends(get_db)):
    verify_email(db, data.token)
    return {"status": "success", "message": "Agent email verified successfully"}


@router.post("/submit-verification")
def submit_verification(request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not _is_agent(current_user):
        raise HTTPException(status_code=403, detail="This endpoint requires an agent account")
    return {"status": "success", "message": "Agent verification submitted", "data": submit_agent_verification(db, current_user, request)}


@router.get("/pending")
def pending_agents(params: dict = Depends(pagination_params), db: Session = Depends(get_db), _=Depends(require_any_permission("agents.view", "view-agents"))):
    return {"status": "success", **list_agents(db, params["page"], params["limit"], params["search"], approval_status="admin_review_pending")}


@router.get("/export")
def export_agents_endpoint(db: Session = Depends(get_db), _=Depends(require_any_permission("agents.view", "view-agents"))):
    import csv
    import io
    from fastapi.responses import StreamingResponse

    rows = export_agents_directory(db)
    buffer = io.StringIO()
    if rows:
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    else:
        buffer.write("No agents to export\n")
    buffer.seek(0)
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="agents-directory.csv"'},
    )


@router.get("")
@router.get("/")
def agents(
    params: dict = Depends(pagination_params),
    country_id: str = Query(default=""),
    status: str = Query(default=""),
    approval_status: str = Query(default=""),
    start_date: str = Query(default=""),
    end_date: str = Query(default=""),
    sort_by: str = Query(default=""),
    db: Session = Depends(get_db),
    _=Depends(require_any_permission("agents.view", "view-agents")),
):
    return {"status": "success", **list_agents(db, params["page"], params["limit"], params["search"], country_id, status, approval_status, start_date, end_date, sort_by)}


@router.post("")
@router.post("/")
def add_agent(data: AgentCreate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.create", "create-agents"))):
    return {"status": "success", "message": "Agent created successfully", "data": create_agent(db, data, current_user, request)}


@router.get("/me")
def my_agent(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.user_id == current_user.id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile not found")
    data = serialize_agent(agent, mask_bank_details=True)
    data["activity"] = _agent_activity_for_actor(db, current_user, agent.id)
    return {"status": "success", "data": data}


@router.get("/document-requirements")
def document_requirements(_current_user: User = Depends(get_current_user)):
    return {
        "status": "success",
        "data": [
            {"document_type": key, **metadata}
            for key, metadata in AGENT_DOCUMENT_TYPES.items()
        ],
    }


@router.put("/me")
@router.patch("/me")
def edit_my_agent(data: AgentSelfUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.user_id == current_user.id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile not found")
    safe_update = AgentUpdate(**data.model_dump(exclude_unset=True))
    return {"status": "success", "message": "Agent updated successfully", "data": update_agent(db, agent.id, safe_update, current_user, request)}


@router.post("/me/bank-details/edit-request")
def request_my_bank_detail_edit(request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.user_id == current_user.id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile not found")
    return {"status": "success", "message": "Bank-detail edit request submitted for admin approval", "data": request_agent_bank_edit(db, agent, current_user, request)}


@router.post("/me/commission-request")
def request_my_commission(data: AgentDiscountRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return {"status": "success", "message": "Commission request submitted for admin approval", "data": request_agent_commission(db, current_user, data, request)}


@router.post("/me/accept-commission")
def accept_my_commission(request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.user_id == current_user.id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile not found")
    return {"status": "success", "data": accept_agent_commission(db, agent.id, current_user, request)}


@router.get("/me/commission-calculator")
def my_commission_calculator(
    amount: float = Query(ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Read-only: shows an agent what Tourvaa would pay them on a booking of
    the given gross amount, at their currently APPROVED discount_type/value
    (agents cannot self-raise this - see /me/commission-request above and
    services.agents.update_agent_discount's admin-side cap). Mirrors the
    same formula used for the live dashboard commission_earned figure
    (app/routers/dashboard.py)."""
    from app.utils.money import money

    agent = db.query(Agent).filter(Agent.user_id == current_user.id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile not found")
    gross = money(amount)
    if (agent.discount_type or "").lower() == "percentage":
        commission = money(gross * money(agent.discount_value or 0) / money(100))
    else:
        commission = money(agent.discount_value or 0)
    return {
        "status": "success",
        "data": {
            "gross_amount": str(gross),
            "discount_type": agent.discount_type,
            "discount_value": str(agent.discount_value) if agent.discount_value is not None else None,
            "commission_amount": str(commission),
            "amount_after_commission": str(max(money(0), gross - commission)),
        },
    }


@router.get("/{agent_id}")
def agent_detail(agent_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    agent = get_agent(db, agent_id)
    _require_agent_owner_or_permission(db, current_user, agent, "agents.view", "view-agents")
    data = serialize_agent(agent)
    data["activity"] = _agent_activity_for_actor(db, current_user, agent_id)
    return {"status": "success", "data": data}


@router.put("/{agent_id}")
@router.patch("/{agent_id}")
def edit_agent(agent_id: int, data: AgentUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    agent = get_agent(db, agent_id)
    _require_agent_owner_or_permission(db, current_user, agent, "agents.edit", "update-agents")
    return {"status": "success", "message": "Agent updated successfully", "data": update_agent(db, agent_id, data, current_user, request)}


@router.get("/{agent_id}/documents")
def get_agent_documents(agent_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    agent = get_agent(db, agent_id)
    _require_agent_owner_or_permission(db, current_user, agent, "agents.view", "view-agents")

    from app.models.agents import AgentDocument
    from app.services.agents import _document
    docs = db.query(AgentDocument).filter(AgentDocument.agent_id == agent_id).all()
    return {"status": "success", "data": [_document(doc) for doc in docs]}


@router.post("/{agent_id}/documents")
async def upload_agent_document(
    agent_id: int,
    request: Request,
    file: UploadFile = File(...),
    document_type: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    check_rate_limit(request, "upload", max_calls=20, window_seconds=60)
    agent = get_agent(db, agent_id)
    _require_agent_owner_or_permission(db, current_user, agent, "agents.edit", "update-agents")
    # Self-service uploads must accept the commission-consent popup first
    # (CommissionConsentModal); staff/admin uploading on the agent's behalf
    # are never gated by it.
    if agent.user_id == current_user.id and agent.commission_accepted_at is None:
        raise HTTPException(status_code=403, detail="Please accept the Tourvaa commission rate before uploading documents.")

    document_type = document_type.strip().lower()
    if document_type not in AGENT_DOCUMENT_TYPES:
        raise HTTPException(status_code=400, detail="Invalid agent document type")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="File is required")

    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File must be 10MB or smaller")

    allowed_types = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
        "image/avif": "avif",
        "application/pdf": "pdf",
        "application/msword": "doc",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    }
    extension = allowed_types.get(file.content_type or "")
    if not extension:
        filename_lower = file.filename.lower()
        if filename_lower.endswith(".pdf"):
            extension = "pdf"
        elif filename_lower.endswith(".jpg") or filename_lower.endswith(".jpeg"):
            extension = "jpg"
        elif filename_lower.endswith(".png"):
            extension = "png"
        elif filename_lower.endswith(".webp"):
            extension = "webp"
        elif filename_lower.endswith(".avif"):
            extension = "avif"
        elif filename_lower.endswith(".doc"):
            extension = "doc"
        elif filename_lower.endswith(".docx"):
            extension = "docx"
        else:
            raise HTTPException(status_code=400, detail="Only JPG, PNG, WEBP, AVIF, PDF, DOC, and DOCX files are allowed")

    from app.utils.cloudinary_client import upload_to_cloudinary
    from app.utils.media import sanitize_filename
    from app.models.agents import AgentDocument
    from app.services.agents import _document

    filename = sanitize_filename(file.filename, extension)
    uploaded = upload_to_cloudinary(content, filename, folder=f"tourvaa/agents/{agent_id}/documents", is_private=True, content_type=file.content_type)
    relative_path = f"cloudinary:{uploaded['resource_type']}:{uploaded['public_id']}"

    existing_doc = db.query(AgentDocument).filter(
        AgentDocument.agent_id == agent_id,
        AgentDocument.document_type == document_type
    ).first()

    if existing_doc:
        existing_doc.file_path = relative_path
        existing_doc.document_name = file.filename
        existing_doc.file_size = len(content)
        existing_doc.mime_type = file.content_type or "application/octet-stream"
        existing_doc.status = "pending"
        existing_doc.rejection_reason = None
        existing_doc.reviewed_at = None
        existing_doc.reviewed_by = None
        if document_type in {key for key, value in AGENT_DOCUMENT_TYPES.items() if value["required"]} and agent.approval_status in {"approved", "approved_live"}:
            agent.approval_status = "documents_pending"
            agent.status = "inactive"
            current_user.approval_status = "documents_pending"
        db.commit()
        db.refresh(existing_doc)
        doc_obj = existing_doc
    else:
        new_doc = AgentDocument(
            agent_id=agent_id,
            document_type=document_type,
            document_name=file.filename,
            file_path=relative_path,
            file_size=len(content),
            mime_type=file.content_type or "application/octet-stream",
            status="pending",
        )
        db.add(new_doc)
        db.commit()
        db.refresh(new_doc)
        doc_obj = new_doc

    return {
        "status": "success",
        "message": "Document uploaded successfully",
        "data": _document(doc_obj)
    }


@router.patch("/{agent_id}/documents/{document_id}/review")
def review_document(
    agent_id: int,
    document_id: int,
    data: AgentDocumentReviewRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("agents.approve", "agents.reject")),
):
    return {
        "status": "success",
        "message": f"Document {data.status} successfully",
        "data": review_agent_document(db, agent_id, document_id, data, current_user, request),
    }


class BulkApproveAgentsRequest(BaseModel):
    agent_ids: list[int]


class BulkRejectAgentsRequest(BaseModel):
    agent_ids: list[int]
    rejection_reason: str
    admin_comments: str = ""


@router.post("/bulk-approve")
def bulk_approve(data: BulkApproveAgentsRequest, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.approve"))):
    return {"status": "success", "message": "Bulk approval processed", "data": bulk_approve_agents(db, data.agent_ids, current_user, request, background_tasks)}


@router.post("/bulk-reject")
def bulk_reject(data: BulkRejectAgentsRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.reject"))):
    reject_data = RejectRequest(rejection_reason=data.rejection_reason, admin_comments=data.admin_comments)
    return {"status": "success", "message": "Bulk rejection processed", "data": bulk_reject_agents(db, data.agent_ids, reject_data, current_user, request)}


@router.post("/{agent_id}/approve")
@router.patch("/{agent_id}/approve")
def approve(agent_id: int, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.approve"))):
    return {"status": "success", "message": "Agent approved successfully", "data": approve_agent(db, agent_id, current_user, request, background_tasks)}


@router.post("/{agent_id}/bank-details/unlock")
def unlock_bank_detail_edit(agent_id: int, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.approve"))):
    return {"status": "success", "message": "Bank details unlocked for one update", "data": unlock_agent_bank_edit(db, agent_id, current_user, request)}


@router.post("/{agent_id}/bank-details/reject")
def reject_bank_detail_edit(agent_id: int, data: RejectRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.reject", "agents.approve"))):
    return {"status": "success", "message": "Bank-detail edit request rejected", "data": reject_agent_bank_edit(db, agent_id, data.rejection_reason, current_user, request)}


@router.post("/{agent_id}/reject")
@router.patch("/{agent_id}/reject")
def reject(agent_id: int, data: RejectRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.reject"))):
    return {"status": "success", "message": "Agent rejected successfully", "data": reject_agent(db, agent_id, data, current_user, request)}


@router.post("/{agent_id}/partial-approve")
@router.patch("/{agent_id}/partial-approve")
def partial_approve(agent_id: int, data: PartialApprovalRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.partial_approve", "agents.approve"))):
    return {"status": "success", "message": "Agent partially approved successfully", "data": partial_approve_agent(db, agent_id, data, current_user, request)}


@router.post("/{agent_id}/request-correction")
def request_correction(agent_id: int, data: PartialApprovalRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.reject", "agents.approve"))):
    return {"status": "success", "message": "Agent correction requested", "data": partial_approve_agent(db, agent_id, data, current_user, request)}


@router.post("/{agent_id}/discount")
@router.patch("/{agent_id}/discount")
def discount(agent_id: int, data: AgentDiscountRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.manage_discount"))):
    return {"status": "success", "message": "Agent discount updated successfully", "data": update_agent_discount(db, agent_id, data, current_user, request)}


@router.post("/{agent_id}/commission-request/reject")
def reject_commission_request(agent_id: int, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("agents.manage_discount"))):
    return {"status": "success", "message": "Commission request rejected", "data": reject_agent_commission_request(db, agent_id, current_user, request)}

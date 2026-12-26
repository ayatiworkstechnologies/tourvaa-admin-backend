import csv
import io

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.bookings import (
    AssignSupplierRequest,
    BookingCancelRequest,
    BookingCommunicationCreate,
    MessageReplyCreate,
    BookingCreate,
    BookingStatusUpdate,
    BookingTravelDateUpdate,
    BookingUpdate,
    BookingModificationCreate,
    BookingModificationDecision,
    SupplierDecisionRequest,
    SupplierDueDateUpdate,
    SupplierNotifyRequest,
)
from app.services.bookings import (
    add_communication,
    add_communication_reply,
    calculate_booking_price,
    expire_stale_pending_bookings,
    export_bookings,
    get_payment_link,
    assign_supplier,
    cancel_booking,
    create_booking,
    get_booking_detail,
    get_bookings,
    hide_unpaid_agent_booking,
    get_status_history,
    get_upcoming_bookings,
    supplier_accept_booking,
    supplier_cancel_booking,
    supplier_complete_booking,
    supplier_decline_booking,
    supplier_notify_parties,
    supplier_set_due_date,
    update_booking,
    update_booking_travel_date,
    update_booking_status,
)
from app.auth.permissions import require_any_permission, get_current_user
from app.utils.pagination import pagination_params
from app.utils.ratelimit import check_rate_limit
from app.services import messaging as messaging_service
from app.models.users import User

router = APIRouter(prefix="/bookings", tags=["Bookings"])
supplier_router = APIRouter(prefix="/supplier/bookings", tags=["Supplier Bookings"])
supplier_portal_router = APIRouter(prefix="/supplier", tags=["Supplier Portal"])
agent_portal_router = APIRouter(prefix="/agent", tags=["Agent Portal"])


@router.get("")
@router.get("/")
def list_bookings(
    params: dict = Depends(pagination_params),
    customer_id: int = Query(default=0),
    booking_status: str = Query(default=""),
    payment_status: str = Query(default=""),
    supplier_acceptance_status: str = Query(default=""),
    cancellation_source: str = Query(default=""),
    country_id: int = Query(default=0),
    supplier_id: int = Query(default=0),
    agent_id: int = Query(default=0),
    tour_id: int = Query(default=0),
    start_date: str = Query(default=""),
    end_date: str = Query(default=""),
    sort_by: str = Query(default="newest"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("bookings.view", "view-bookings")),
):
    result = get_bookings(db, page=params["page"], limit=params["limit"], search=params["search"], customer_id=customer_id or None, booking_status=booking_status, payment_status=payment_status, supplier_acceptance_status=supplier_acceptance_status, cancellation_source=cancellation_source, country_id=country_id or None, supplier_id=supplier_id or None, agent_id=agent_id or None, tour_id=tour_id or None, start_date=start_date, end_date=end_date, sort_by=sort_by, actor=current_user)
    return {"status": "success", **result}




@router.get("/export")
def export_bookings_endpoint(db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.export", "bookings.view"))):
    rows = export_bookings(db, current_user)

    buffer = io.StringIO()
    if rows:
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    else:
        buffer.write("No bookings to export\n")
    buffer.seek(0)

    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="bookings-export.csv"'},
    )

@router.get("/upcoming")
def upcoming_bookings(db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    return {"status": "success", **get_upcoming_bookings(db, current_user)}


@router.post("/expire-stale")
def expire_stale_bookings_endpoint(
    older_than_minutes: int = Query(default=60, ge=5, le=10080),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("bookings.update_status", "bookings.edit", "update-bookings")),
):
    """Manual/cron-triggerable release of unpaid booking holds. Also run
    automatically on a timer - see app.main's startup event - this exists
    so an operator or external scheduler can trigger it on demand too."""
    expired_ids = expire_stale_pending_bookings(db, older_than_minutes=older_than_minutes)
    return {"status": "success", "message": f"Expired {len(expired_ids)} stale booking(s)", "data": {"expired_booking_ids": expired_ids}}


@router.post("/calculate-price")
def calculate_price(data: BookingCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return {"status": "success", "data": calculate_booking_price(db, data, actor=current_user)}


@router.post("")
@router.post("/")
def add_booking(data: BookingCreate, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.create", "create-bookings"))):
    check_rate_limit(request, "booking-create", max_calls=10, window_seconds=60)
    return {"status": "success", "message": "Booking created successfully", "data": create_booking(db, data, actor=current_user, request=request, background_tasks=background_tasks)}


@router.get("/{booking_id}")
def booking_detail(booking_id: int, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    return {"status": "success", "data": get_booking_detail(db, booking_id, actor=current_user, request=request)}


@router.get("/{booking_id}/agent-confirmation")
def agent_confirmation(booking_id: int, db: Session = Depends(get_db),
                       current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    from app.services.confirmation_receipts import download_agent_confirmation

    path, filename = download_agent_confirmation(db, booking_id, current_user)
    return FileResponse(path, media_type="application/pdf", filename=filename)


@router.post("/{booking_id}/hide-from-agent")
def hide_from_agent_bookings(booking_id: int, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    hide_unpaid_agent_booking(db, booking_id, current_user, request)
    return {"status": "success", "message": "Booking removed from My Bookings"}


@router.put("/{booking_id}")
def edit_booking(booking_id: int, data: BookingUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.edit", "update-bookings"))):
    return {"status": "success", "message": "Booking updated successfully", "data": update_booking(db, booking_id, data, actor=current_user, request=request)}


@router.post("/{booking_id}/modifications")
def request_booking_modification(booking_id: int, data: BookingModificationCreate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from app.services.booking_modifications import create_modification_request
    return {"status": "success", "message": "Booking modification requested", "data": create_modification_request(db, booking_id, data, current_user, request)}


@router.get("/{booking_id}/modifications")
def booking_modifications(booking_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from app.services.booking_modifications import list_modification_requests
    return {"status": "success", "data": list_modification_requests(db, booking_id, current_user)}


@router.post("/{booking_id}/modifications/{modification_id}/approve")
def approve_booking_modification(booking_id: int, modification_id: int, data: BookingModificationDecision, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.edit", "update-bookings"))):
    from app.services.booking_modifications import decide_modification_request
    return {"status": "success", "message": "Booking modification approved", "data": decide_modification_request(db, booking_id, modification_id, True, data, current_user, request)}


@router.post("/{booking_id}/modifications/{modification_id}/reject")
def reject_booking_modification(booking_id: int, modification_id: int, data: BookingModificationDecision, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.edit", "update-bookings"))):
    from app.services.booking_modifications import decide_modification_request
    return {"status": "success", "message": "Booking modification rejected", "data": decide_modification_request(db, booking_id, modification_id, False, data, current_user, request)}


@router.patch("/{booking_id}/travel-date")
def change_booking_travel_date(booking_id: int, data: BookingTravelDateUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.edit", "update-bookings"))):
    return {"status": "success", "message": "Booking travel date updated successfully", "data": update_booking_travel_date(db, booking_id, data, actor=current_user, request=request)}


@router.patch("/{booking_id}/status")
def change_booking_status(booking_id: int, data: BookingStatusUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.update_status", "bookings.edit", "update-bookings"))):
    return {"status": "success", "message": "Booking status updated successfully", "data": update_booking_status(db, booking_id, data, actor=current_user, request=request)}




@router.get("/{booking_id}/payment-link")
def booking_payment_link(booking_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view_payments", "bookings.view", "payments.view"))):
    return {"status": "success", "data": get_payment_link(db, booking_id, current_user)}

@router.get("/{booking_id}/status-history")
def booking_status_history(booking_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view_history", "bookings.view", "view-bookings"))):
    return {"status": "success", "data": get_status_history(db, booking_id, current_user)}


@router.post("/{booking_id}/assign-supplier")
def assign_supplier_endpoint(booking_id: int, data: AssignSupplierRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.assign_supplier", "bookings.edit", "update-bookings"))):
    return {"status": "success", "message": "Supplier assigned", "data": assign_supplier(db, booking_id, data, current_user, request)}


@router.patch("/{booking_id}/cancel")
def cancel_booking_endpoint(booking_id: int, request: Request, data: BookingCancelRequest | None = None, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.cancel", "update-bookings"))):
    cancel_data = data or BookingCancelRequest(reason="Cancelled by admin")
    return {"status": "success", "message": "Booking cancelled successfully", "data": cancel_booking(db, booking_id, cancel_data, actor=current_user, request=request)}


@router.post("/{booking_id}/communications")
def create_booking_communication(booking_id: int, data: BookingCommunicationCreate,
    request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.edit", "bookings.view"))):
    return {"status": "success", "data": add_communication(db, booking_id, data, current_user, request)}




@router.post("/communications/{communication_id}/replies")
def reply_booking_communication(communication_id: int, data: MessageReplyCreate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.edit", "bookings.view"))):
    return {"status": "success", "data": add_communication_reply(db, communication_id, data.message, current_user, request)}

@supplier_router.get("")
@supplier_router.get("/")
def supplier_bookings(params: dict = Depends(pagination_params), db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    return {"status": "success", **get_bookings(db, page=params["page"], limit=params["limit"], search=params["search"], actor=current_user)}


@supplier_router.get("/{booking_id}")
def supplier_booking_detail(booking_id: int, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    return {"status": "success", "data": get_booking_detail(db, booking_id, actor=current_user, request=request)}


@supplier_router.post("/{booking_id}/accept")
def supplier_accept(booking_id: int, data: SupplierDecisionRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.update_status", "update-bookings"))):
    return {"status": "success", "data": supplier_accept_booking(db, booking_id, data, current_user, request)}


@supplier_router.post("/{booking_id}/decline")
def supplier_decline(booking_id: int, data: SupplierDecisionRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.update_status", "update-bookings"))):
    return {"status": "success", "data": supplier_decline_booking(db, booking_id, data, current_user, request)}


@supplier_router.patch("/{booking_id}/complete")
def supplier_complete(booking_id: int, request: Request, data: SupplierDecisionRequest | None = None, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.update_status", "update-bookings"))):
    reason = (data.reason if data else None) or "Tour completed by supplier"
    return {"status": "success", "message": "Booking marked as completed", "data": supplier_complete_booking(db, booking_id, reason, current_user, request)}


@supplier_router.patch("/{booking_id}/ongoing")
def supplier_start(booking_id: int, request: Request, data: SupplierDecisionRequest | None = None, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.update_status", "update-bookings"))):
    from app.services.bookings import supplier_start_booking
    reason = (data.reason if data else None) or "Tour started by supplier"
    return {"status": "success", "message": "Booking marked as ongoing", "data": supplier_start_booking(db, booking_id, reason, current_user, request)}


@supplier_router.patch("/{booking_id}/due-date")
def supplier_set_due_date_endpoint(booking_id: int, data: SupplierDueDateUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.update_status", "update-bookings"))):
    return {"status": "success", "message": "Due date updated", "data": supplier_set_due_date(db, booking_id, data, current_user, request)}


@supplier_router.patch("/{booking_id}/cancel")
def supplier_cancel(booking_id: int, data: BookingCancelRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.update_status", "update-bookings"))):
    return {"status": "success", "message": "Supplier withdrawal recorded; internal reassignment is required", "data": supplier_cancel_booking(db, booking_id, data.reason or "Cancelled by supplier", current_user, request)}


@supplier_router.post("/{booking_id}/communications")
def supplier_create_communication(booking_id: int, data: BookingCommunicationCreate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    return {"status": "success", "data": add_communication(db, booking_id, data, current_user, request)}


@supplier_router.post("/communications/{communication_id}/replies")
def supplier_reply_communication(communication_id: int, data: MessageReplyCreate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    return {"status": "success", "data": add_communication_reply(db, communication_id, data.message, current_user, request)}


@supplier_router.post("/{booking_id}/notify")
def supplier_notify(booking_id: int, data: SupplierNotifyRequest, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    return {"status": "success", "data": supplier_notify_parties(db, booking_id, data.message, data.notify_customer, data.notify_agent, current_user, request)}


@supplier_router.get("/{booking_id}/status-history")
def supplier_booking_history(booking_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("bookings.view", "view-bookings"))):
    return {"status": "success", "data": get_status_history(db, booking_id, current_user)}


@supplier_portal_router.get("/messages")
async def supplier_messages(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return {"status": "success", "data": messaging_service.get_own_conversation_thread(db, current_user)}


@supplier_portal_router.post("/messages")
async def send_supplier_message(data: BookingCommunicationCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    message = await messaging_service.send_message_as_participant(db, current_user, data.message)
    return {"status": "success", "message": "Message sent successfully", "data": message}


@agent_portal_router.get("/messages")
async def agent_messages(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return {"status": "success", "data": messaging_service.get_own_conversation_thread(db, current_user)}


@agent_portal_router.post("/messages")
async def send_agent_message(data: BookingCommunicationCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    message = await messaging_service.send_message_as_participant(db, current_user, data.message)
    return {"status": "success", "message": "Message sent successfully", "data": message}



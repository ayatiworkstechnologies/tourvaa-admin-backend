"""Private, reproducible booking-confirmation receipts."""
from pathlib import Path
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import get_private_docs_root, get_storage_root, settings
from app.models.bookings import Booking, BookingTraveller
from app.models.settings import AppSetting
from app.utils.invoices_pdf import generate_pdf
from app.utils.money import money, utcnow


def _receipt_path(booking: Booking) -> Path:
    folder = get_private_docs_root().joinpath("booking-confirmations")
    folder.mkdir(parents=True, exist_ok=True)
    # A confirmed receipt is an immutable record of what was supplied at
    # confirmation time. Version this artifact so an older, regenerating
    # receipt cannot be served after this behaviour was introduced.
    return folder.joinpath(f"booking-confirmation-{booking.id}-v2.pdf")


def _is_valid_pdf(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 5 and path.read_bytes()[:5] == b"%PDF-"
    except OSError:
        return False


def _policy_summary(db: Session, booking: Booking) -> str:
    from app.services.bookings import _cancellation_policy_summary
    return _cancellation_policy_summary(db, booking) or "Please refer to the cancellation terms accepted with this booking."


def _logo_source(value: str) -> str:
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    if url.path.startswith("/storage/") and (not url.netloc or url.hostname in {"localhost", "127.0.0.1"}):
        root = get_storage_root().resolve()
        path = (root / unquote(url.path.removeprefix("/storage/"))).resolve()
        return str(path) if path.is_relative_to(root) else ""
    return value if url.scheme in {"http", "https"} and url.netloc else ""


def _confirmation_data(db: Session, booking: Booking, travellers: list[BookingTraveller]) -> dict:
    from app.services.bookings import _booking_status_label

    keys = (
        "invoice_brand_name", "invoice_logo_url", "logo", "company_legal_name", "company_name",
        "company_address", "support_email", "support_phone",
        "invoice_header_color", "invoice_primary_color", "invoice_accent_color", "invoice_footer_legal",
        "invoice_header_layout", "invoice_brand_tagline", "invoice_footer_thanks",
    )
    rows = db.query(AppSetting).filter(AppSetting.key.in_(keys)).all()
    branding = {row.key: (row.value or "").strip() for row in rows}
    site_url = settings.FRONTEND_URL.rstrip("/")
    customer = booking.customer
    primary = next((row for row in travellers if row.is_primary_contact), None)
    names = []
    for row in travellers:
        name = row.full_name or f"{row.first_name or ''} {row.last_name or ''}".strip()
        if name:
            names.append(f"{name} ({row.traveller_type.replace('_', ' ').title()})" if row.traveller_type else name)

    total = money(booking.final_amount if booking.final_amount is not None else booking.total_cost)
    paid = money(booking.amount_paid)
    pending = booking.amount_pending
    reference = booking.booking_code or str(booking.id)
    return {
        **{key: value for key, value in branding.items() if key.startswith("invoice_")},
        "is_booking_confirmation": True,
        "document_title": "BOOKING CONFIRMATION",
        "doc_number_label": "Booking Ref.",
        "recipient_heading": "CUSTOMER",
        "invoice_number": reference,
        "invoice_date": utcnow().date().isoformat(),
        "invoice_logo_url": _logo_source(branding.get("invoice_logo_url", "")) or _logo_source(branding.get("logo", "")),
        "tourvaa_legal_business_name": branding.get("company_legal_name") or branding.get("company_name"),
        "tourvaa_business_address": branding.get("company_address"),
        "support_email": branding.get("support_email"),
        "support_phone": branding.get("support_phone"),
        "tourvaa_website": urlsplit(site_url).netloc,
        "support_url": f"{site_url}/contact",
        "terms_url": f"{site_url}/terms#cancellation-terms",
        "customer_name": getattr(customer, "full_name", None) or getattr(primary, "full_name", None),
        "recipient_email": getattr(customer, "email", None) or getattr(primary, "email", None),
        "recipient_phone": getattr(customer, "phone", None) or getattr(primary, "phone", None),
        "booking_code": reference,
        "tour_name": booking.tour_name,
        "destination": booking.country,
        "travel_date": booking.tour_date or (booking.tour_start_date.date().isoformat() if booking.tour_start_date else ""),
        "adult_count": booking.adults_count or booking.no_of_adults or 0,
        "child_count": booking.children_count or booking.no_of_children or 0,
        "passenger_names": names,
        "currency": booking.currency,
        "booking_total": total,
        "total_amount": total,
        "cumulative_paid": paid,
        "amount_due": money(pending) if pending is not None else max(money(0), total - paid),
        "booking_status": _booking_status_label(booking.booking_status, "customer", booking.cancellation_source),
        "payment_status": booking.payment_status,
        "cancellation_policy": booking.cancellation_policy_snapshot or _policy_summary(db, booking),
    }


def generate_confirmation_receipt(db: Session, booking_id: int) -> tuple[Path, str]:
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    # Reserve Now has an issued B2B invoice. Prefer it even if an older
    # generic confirmation was cached before the invoice was issued.
    if booking.booking_source == "agent" and booking.agent_payment_method in {"pay_later", "credit", "bank_transfer"}:
        from app.models.invoices import Invoice
        from app.services.invoices import _render_issued_invoice
        from app.utils.media import resolve_private_docs_path

        invoice = db.query(Invoice).filter_by(
            booking_id=booking.id, payment_id=None, recipient_type="agent",
            invoice_type="agent_reservation_invoice",
        ).order_by(Invoice.id.desc()).first()
        if invoice and invoice.invoice_number:
            filename = f"{invoice.invoice_number}.pdf"
            path = resolve_private_docs_path(f"/private-docs/invoices/{filename}", "/private-docs/")
            if not path or Path(filename).name != filename:
                raise HTTPException(409, "Invalid reservation invoice filename.")
            if not _is_valid_pdf(path):
                _render_issued_invoice(db, invoice, path)
            return path, filename
    path = _receipt_path(booking)
    # Do not regenerate a final receipt from mutable tour/policy data. The
    # first generation happens during the booking-confirmation email event,
    # and the same exact document is subsequently downloaded by the customer.
    if _is_valid_pdf(path):
        return path, f"booking-confirmation-{booking.booking_code or booking.id}.pdf"

    travellers = db.query(BookingTraveller).filter(BookingTraveller.booking_id == booking.id).order_by(BookingTraveller.id.asc()).all()
    if booking.booking_source == "agent":
        _write_agent_confirmation(path, db, booking, travellers)
    else:
        generate_pdf(path, _confirmation_data(db, booking, travellers))
    return path, f"booking-confirmation-{booking.booking_code or booking.id}.pdf"


def _write_agent_confirmation(path: Path, db: Session, booking: Booking, travellers: list[BookingTraveller]) -> None:
    from app.models.invoices import Invoice
    from app.services.bookings import _agent_due_date
    from app.services.invoices import _invoice_template_copy

    invoice = db.query(Invoice).filter_by(booking_id=booking.id).order_by(Invoice.id.desc()).first()
    data = _confirmation_data(db, booking, travellers)
    agent = booking.agent
    contact = agent.user if agent else None
    data.update(_invoice_template_copy(booking))
    data.update(
        invoice_logo_url=_logo_source(data.get("invoice_logo_url") or ""),
        recipient_heading="AGENT",
        customer_name=agent.agent_name if agent else "Booking agent",
        recipient_email=getattr(contact, "email", None),
        recipient_phone=getattr(contact, "mobile_number", None),
        balance_due_date=_agent_due_date(db, booking, invoice),
    )
    generate_pdf(path, data)


def download_agent_confirmation(db: Session, booking_id: int, actor) -> tuple[Path, str]:
    from app.services.bookings import _ensure_booking_access, get_booking_by_id
    from app.services.report_records import is_back_office

    booking = get_booking_by_id(db, booking_id)
    _ensure_booking_access(booking, actor)
    admin = is_back_office(actor)
    owner = booking.agent and booking.agent.user_id == actor.id
    if booking.booking_source != "agent" or not (admin or owner):
        raise HTTPException(403, "Booking access denied")
    if booking.booking_status not in {"confirmed", "ready_to_travel", "upcoming", "ongoing", "completed"}:
        raise HTTPException(409, "The receipt is available after confirmation.")
    return generate_confirmation_receipt(db, booking_id)


def download_confirmation_receipt(db: Session, booking_id: int, actor) -> tuple[str, str]:
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.booking_source == "agent" or not booking.customer or booking.customer.user_id != actor.id:
        raise HTTPException(status_code=403, detail="Booking access denied")
    if (booking.booking_status or "").lower() not in {"confirmed", "ready_to_travel", "upcoming", "ongoing", "completed"}:
        raise HTTPException(status_code=409, detail="A confirmation receipt is available only after the booking is confirmed")
    path, filename = generate_confirmation_receipt(db, booking_id)
    return str(path), filename


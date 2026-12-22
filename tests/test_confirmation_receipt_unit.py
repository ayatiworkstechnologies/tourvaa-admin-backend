from types import SimpleNamespace
from unittest.mock import MagicMock

from reportlab import rl_config

from app.models.bookings import Booking, BookingTraveller
from app.models.customers import Customer
from app.models.settings import AppSetting
from app.services import confirmation_receipts
from app.services.bookings import _confirmation_receipt_attachment


def confirmation_fixture(branding=None):
    booking = Booking(
        id=101, booking_code="TVAC-SAMPLE", booking_source="customer",
        booking_status="confirmed", tour_name="Blue Spring and Rotorua Experience",
        tour_date="2027-05-05", country="New Zealand", adults_count=1, children_count=1,
        currency="NZD", final_amount="1000.00", amount_paid="300.00",
        amount_pending="700.00", payment_status="partially_paid",
        cancellation_policy_snapshot="Free cancellation up to 7 days before departure.\nNo refund within 7 days.",
    )
    booking.customer = Customer(
        full_name="Jordan Example", email="jordan@example.test", phone="+64 21 555 0100",
    )
    travellers = [
        BookingTraveller(full_name="Jordan Example", traveller_type="adult", is_primary_contact=1),
        BookingTraveller(first_name="Casey", last_name="Example", traveller_type="child"),
    ]
    configured = {"invoice_brand_name": "Tourvaa", "support_email": "support@example.test", **(branding or {})}
    db = MagicMock()
    queries = {model: MagicMock() for model in (Booking, BookingTraveller, AppSetting)}
    db.query.side_effect = queries.__getitem__
    queries[Booking].filter.return_value.first.return_value = booking
    queries[BookingTraveller].filter.return_value.order_by.return_value.all.return_value = travellers
    queries[AppSetting].filter.return_value.all.return_value = [
        SimpleNamespace(key=key, value=value) for key, value in configured.items()
    ]
    return db, booking


def test_confirmation_renders_the_branded_pdf_and_reuses_the_attachment(monkeypatch, tmp_path):
    monkeypatch.setattr(confirmation_receipts, "get_private_docs_root", lambda: tmp_path)
    monkeypatch.setattr(rl_config, "pageCompression", 0)
    db, booking = confirmation_fixture()

    path, filename = confirmation_receipts.generate_confirmation_receipt(db, booking.id)
    payload = path.read_bytes()
    assert filename == "booking-confirmation-TVAC-SAMPLE.pdf"
    assert payload.startswith(b"%PDF-")
    for value in (
        b"BOOKING CONFIRMATION", b"TOURVAA", b"BOOKING DETAILS", b"TVAC-SAMPLE",
        b"2027-05-05", b"Blue Spring and Rotorua Experience", b"New Zealand", b"1 adult, 1 child",
        b"Jordan Example", b"jordan@example.test", b"+64 21 555 0100", b"Casey Example",
        b"NZD 1,000.00", b"NZD 300.00", b"NZD 700.00", b"Booking Confirmed", b"Partially Paid",
        b"Free cancellation up to 7 days before departure.", b"No refund within 7 days.",
        b"support@example.test", b"/terms#cancellation-terms", b"/contact",
    ):
        assert value in payload
    for value in (b"Transaction ID", b"Payment method", b"BILL TO", b"BOOKING INVOICE"):
        assert value not in payload

    booking.amount_paid = "1000.00"
    assert _confirmation_receipt_attachment(db, booking) == [(filename, payload, "pdf")]

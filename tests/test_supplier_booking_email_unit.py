from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import bookings, notifications
from app.services.email_templates import DEFAULT_EMAIL_TEMPLATES
from app.utils import email_templates


@pytest.mark.parametrize(
    ("currency", "gross", "commission", "net", "displayed"),
    [
        ("NZD", "2052.00", "10", "1846.80", "NZD 1,846.80"),
        ("INR", "100.00", "10", "90.00", "INR 90.00"),
        ("AUD", "2000.00", "15", "1700.00", "AUD 1,700.00"),
        ("NZD", "100.00", "100", "0.00", "NZD 0.00"),
        ("NZD", "2052.00", "10", None, "Unavailable"),
    ],
)
@pytest.mark.parametrize("ledger_status", [None, "pending", "refunded"])
def test_supplier_assignment_email_uses_saved_net_in_all_template_paths(monkeypatch, currency, gross, commission, net, displayed, ledger_status):
    db = MagicMock()
    db.query.return_value.filter_by.return_value.order_by.return_value.first.return_value = None
    booking = SimpleNamespace(
        id=6, booking_code="TVAC-6", tour_name="Fixture Tour", tour_date="2027-05-05",
        customer=SimpleNamespace(full_name="Fixture Customer"), adults_count=3,
        supplier=SimpleNamespace(id=8, user_id=9, supplier_name="Fixture Supplier", user=SimpleNamespace(email="supplier@example.test")),
        currency="USD", supplier_currency=currency,
        supplier_gross_amount=Decimal(gross), tourvaa_commission_percentage=Decimal(commission),
        supplier_net_payable=Decimal(net) if net is not None else None,
    )
    if ledger_status and net is not None:
        ledger = SimpleNamespace(status=ledger_status, currency=currency, gross_amount=Decimal(gross),
                                 commission_amount=Decimal(gross)-Decimal(net), net_payable=Decimal(net))
        db.query.return_value.filter_by.return_value.order_by.return_value.first.return_value = ledger
        if ledger_status == "pending":
            booking.supplier_currency, booking.supplier_net_payable = "USD", Decimal("99")
        else:
            ledger.net_payable = Decimal("99")
    send = MagicMock()
    monkeypatch.setattr(bookings, "_send_booking_email", send)
    monkeypatch.setattr(notifications, "enqueue_notification", MagicMock())
    monkeypatch.setattr(email_templates, "get_email_branding", lambda db: {})

    assert bookings._notify_supplier_booking_assigned(db, booking, event="booking_created")
    _, key, values, fallback_subject, fallback_html, recipient = send.call_args.args
    assert key == "supplier_booking_assigned"
    assert recipient == "supplier@example.test"
    assert fallback_subject == "New booking assigned - TVAC-6"
    assert send.call_args.kwargs["event_version"] == "booking_created:8"
    assert values["supplier_net_payable"] == displayed

    default = next(template for template in DEFAULT_EMAIL_TEMPLATES if template["key"] == key)
    old_body = default["body"].replace("Supplier Net Payable: {{supplier_net_payable}}", "Total: {{currency}} {{total}}")
    for body in (default["body"], old_body):
        template = SimpleNamespace(subject=default["subject"], body=body)
        db.query.return_value.filter.return_value.filter.return_value.first.return_value = template
        subject, html = email_templates.render_database_email(db, key, values, fallback_subject, fallback_html)
        assert subject == fallback_subject
        assert f"Supplier Net Payable: {displayed}" in html
        assert template.body == body
        assert "Adults: 3" in html
        assert f'href="{values["portal_url"]}"' in html
        assert f"{Decimal(gross):,.2f}" not in html

    assert "Supplier Net Payable" in fallback_html
    assert displayed in fallback_html
    assert f"{Decimal(gross):,.2f}" not in fallback_html
    assert all(text in fallback_html for text in ("TVAC-6", "Fixture Tour", "Fixture Customer", "2027-05-05", values["portal_url"]))


@pytest.mark.parametrize("key", ["booking_confirmation", "booking_confirmed"])
def test_other_booking_email_templates_keep_their_total(monkeypatch, key):
    db = MagicMock()
    db.query.return_value.filter.return_value.filter.return_value.first.return_value = SimpleNamespace(
        subject="Booking update", body="Total: {{currency}} {{total}}",
    )
    monkeypatch.setattr(email_templates, "get_email_branding", lambda db: {})

    _, html = email_templates.render_database_email(db, key, {"currency": "NZD", "total": "2052.00"}, "", "")
    assert "Total: NZD 2052.00" in html
    assert "Supplier Net Payable" not in html

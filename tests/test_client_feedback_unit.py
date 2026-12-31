"""Isolated booking and report regressions for the December client feedback."""
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models.affiliate_tracking import AffiliateConversion, AffiliateLink, AffiliateWalletTransaction
from app.models.affiliates import Affiliate
from app.models.agents import Agent
from app.models.audit import AuditLog
from app.models.bookings import Booking
from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.notifications import Notification
from app.models.payments import Payment
from app.models.settings import AppSetting
from app.models.suppliers import Supplier
from app.models.users import User
from app.routers import affiliate_links, affiliates, reports
from app.schemas.affiliate_tracking import AffiliateLinkAdminCreate
from app.services import affiliate_tracking, agent_ledger, bookings, confirmation_receipts, payments, report_records
from app.utils.money import utcnow

ADMIN = SimpleNamespace(id=99, role=SimpleNamespace(slug="admin"))
PERIOD = {"start": None, "end": None}


def test_search_country_and_currency_activation_are_independent(db):
    from app.routers.public import public_countries
    from app.schemas.cms import CountryPayload, CurrencyPayload
    from app.services import cms

    country = CountryPayload(country_name="Singapore", country_code="SG", currency_code="sgd")
    currency = CurrencyPayload(name="Singapore dollar", code="sgd", symbol="$")
    cid = cms.save_country(db, country, ADMIN)["id"]
    uid = cms.save_currency(db, currency, ADMIN)["id"]
    assert public_countries(True, db)["items"][0]["country_code"] == "SG"
    assert cms.save_country(db, country, ADMIN, country_id=cid)["status"] == "inactive"
    assert not public_countries(False, db, True)["items"]
    cms.save_country(db, country.model_copy(update={"status": "active"}), ADMIN, country_id=cid)
    assert public_countries(False, db, True)["items"][0]["currency_code"] == "SGD"
    cms.save_currency(db, currency.model_copy(update={"status": "inactive"}), ADMIN, currency_id=uid)
    assert cms.save_currency(db, currency, ADMIN, currency_id=uid)["status"] == "inactive"
    assert not public_countries(False, db, True)["items"]
    assert public_countries(True, db)["items"]


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(bookings, "notify_booking_received_after_payment", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.notifications_push._push_worker", lambda *a: None)
    with Session(engine) as session:
        session.add_all([
            Supplier(supplier_name="Supplier", commission_percentage=15),
            Agent(agent_name="Agent", user_id=20, status="active", approval_status="approved",
                  discount_type="percentage", discount_value=10),
            Customer(full_name="Customer", email="example@example.test"),
        ])
        session.flush()
        yield session
    engine.dispose()


def booking(db, status="confirmed", total="1139.13", base="1116.80", currency="USD"):
    row = Booking(
        tour_name="Tour", booking_source="agent", agent_payment_method="pay_later",
        booking_status=status, customer_id=1, supplier_id=1, agent_id=1,
        base_amount=Decimal(total), final_amount=Decimal(total), amount_paid=0,
        amount_pending=Decimal(total), supplier_base_amount=Decimal(base), currency="USD",
        supplier_currency=currency, exchange_rate=Decimal("0.50") if currency == "NZD" else 1,
    )
    db.add(row)
    db.flush()
    bookings._apply_commission_snapshot(db, row)
    db.flush()
    return row


def test_reserve_estimate_then_net_captures_and_refunds(db):
    row = booking(db)
    ledger = agent_ledger.create_ledger_entry(
        db, booking=row, agent_id=1, gross_amount=row.final_amount,
        commission_amount=row.agent_commission_amount, commission_percentage=row.agent_commission_percentage,
    )
    db.flush()
    summary = bookings._agent_payment_summary(db, row)
    assert summary["commission_estimate"] and summary["commission_amount"] == "113.91"
    assert summary["commission_before_cap"] is None
    assert summary["agent_price_after_commission"] == "1025.22"
    assert ledger.amount_pending == 0
    payment = Payment(booking_id=row.id, payment_status="paid", captured_amount=200)
    db.add(payment)
    db.flush()
    original_net = row.supplier_net_payable
    for paid, refund, expected in [(200, 0, "20.00"), ("1139.13", 0, "113.91"), ("1139.13", 100, "103.91")]:
        payment.captured_amount, payment.refunded_amount = Decimal(paid), Decimal(refund)
        payments._sync_booking_payment_fields(db, row)
        assert ledger.amount_pending == Decimal(expected)
        assert row.supplier_net_payable == original_net
        assert not bookings._agent_payment_summary(db, row)["commission_estimate"]
    ledger.status = "reserved"
    payment.refunded_amount = 200
    payments._sync_booking_payment_fields(db, row)
    assert ledger.amount_pending == Decimal("103.91")


def test_agent_report_converts_open_commission_from_receipts_once(db, monkeypatch):
    from app.models.agent_ledger import AgentLedger
    from app.services import currency

    row = booking(db, "completed", "1259.67", "2280", "NZD")
    row.exchange_rate = Decimal("0.541653")
    row.amount_paid, row.amount_pending = Decimal("400.05"), Decimal("859.62")
    row.payment_status = "partially_paid"
    ledger = AgentLedger(agent_id=1, booking_id=row.id, currency="NZD", status="pending",
                         commission_amount=228, amount_pending=228, commission_percentage=10)
    db.add(ledger)
    db.flush()
    monkeypatch.setattr(currency, "get_usd_rates", lambda: {"rates": {"USD": 1, "NZD": 2, "EUR": 0.8}})
    for code, value, earned in [("USD", "1259.67", "40.01"), ("NZD", "2325.60", "73.87"),
                                ("EUR", "1007.74", "32.01")]:
        result = reports.audience_report("agent", 1, PERIOD, db, ADMIN, code)["data"][0]
        detail = reports.audience_report_detail("agent", 1, PERIOD, db, ADMIN, code)["data"]
        line = detail["bookings"][0]
        assert line["currency"] == code
        assert result["amount"] == detail["summary"]["booking_value"] == line["booking_value"] == value
        assert result["commission_earned"] == result["commission_overdue"] == earned
        assert detail["summary"]["partner_earnings"] == line["partner_earnings"] == earned
        assert Decimal(line["paid"]) + Decimal(line["pending"]) == Decimal(value)
    assert ledger.commission_amount == 228
    assert reports._report_amount(row, 228, "NZD", "EUR") == Decimal("98.80")


def test_agent_report_excludes_ineligible_agents_and_separates_overdue_balances(db):
    from app.models.agent_ledger import AgentLedger

    for status, approval in (("inactive", "approved"), ("active", "rejected"), ("active", "pending")):
        agent = Agent(agent_name="Excluded", status=status, approval_status=approval)
        db.add(agent)
        db.flush()
        excluded = booking(db)
        excluded.agent_id = agent.id
        db.flush()
        assert not reports.audience_report("agent", agent.id, PERIOD, db, ADMIN)["data"]
        with pytest.raises(HTTPException) as error:
            reports.audience_report_detail("agent", agent.id, PERIOD, db, ADMIN)
        assert error.value.status_code == 404
        with pytest.raises(HTTPException) as error:
            reports.update_report_status(excluded.id, reports.ReportStatus(
                audience="agent", party_id=agent.id, status="paid", reference="REF"), None, db, ADMIN)
        assert error.value.status_code == 409
    booking(db, "cancelled")
    done = booking(db, "completed", "100", "100")
    done.amount_paid, done.amount_pending = 100, 0
    future = booking(db, "confirmed", "200", "200")
    future.amount_paid, future.amount_pending = 50, 150
    future.payment_due_date = utcnow() - timedelta(days=1)
    reserve = booking(db, "confirmed", "300", "300")
    reserve.payment_due_date = utcnow() + timedelta(days=1)
    for row, amount, paid in [(done, 10, 3), (future, 5, 0), (reserve, 30, 0)]:
        db.add(AgentLedger(booking_id=row.id, agent_id=1, commission_amount=amount,
                           currency="USD", amount_paid=paid, amount_pending=amount-paid,
                           status="partial" if paid else "pending"))
    db.flush()
    assert [r["id"] for r in reports.audience_options("agent", db, ADMIN)["data"]] == [1]
    rows = reports.audience_report("agent", None, PERIOD, db, ADMIN)["data"]
    assert len(rows) == 1
    result = rows[0]
    assert result["bookings"] == 3 and result["amount"] == "600.00"
    assert result["paid"] == result["overdue"] == "150.00"
    assert result["commission_earned"] == "15.00"
    assert result["commission_overdue"] == "7.00"
    detail = reports.audience_report_detail("agent", 1, PERIOD, db, ADMIN)["data"]
    assert {r["booking_id"]: r["commission_overdue"] for r in detail["bookings"]} == {
        done.id: "7.00", future.id: "0.00", reserve.id: "0.00",
    }


def test_supplier_report_uses_saved_pair_and_excludes_cancelled(db):
    db.get(Supplier, 1).commission_percentage = 20
    row = booking(db, "completed", "100", "200", "NZD")
    booking(db, "cancelled")
    for currency, expected in [("USD", "80.00"), ("NZD", "160.00")]:
        detail = reports.audience_report_detail("supplier", 1, PERIOD, db, ADMIN, currency)["data"]
        assert detail["summary"]["bookings"] == 1
        assert detail["identity"]["completed_bookings"] == 1
        assert detail["identity"]["supplier_payable"] == expected
        assert detail["bookings"][0]["partner_earnings"] == expected
        assert detail["bookings"][0]["booking_id"] == row.id


def test_supplier_report_payable_deducts_audited_deposits_for_all_eligible_bookings(db):
    db.get(Supplier, 1).commission_percentage = 20
    done = booking(db, "completed", "100", "200", "NZD")
    future = booking(db, "confirmed", "50", "100", "NZD")
    booking(db, "cancelled", "200", "400", "NZD")
    report = reports.audience_report_detail("supplier", 1, PERIOD, db, ADMIN, "NZD")["data"]
    row = report["identity"]
    assert (row["bookings"], row["completed_bookings"]) == (2, 1)
    assert (row["amount"], row["completed_value"]) == ("300.00", "200.00")
    assert (row["partner_earnings"], row["supplier_payable"]) == ("240.00", "240.00")
    assert {item["booking_id"]: item["supplier_payable"] for item in report["bookings"]} == {
        done.id: "160.00", future.id: "80.00",
    }
    assert (row["cancelled_bookings"], row["cancelled_value"]) == (1, "400.00")
    note = reports.ReportStatus(audience="supplier", party_id=1, status="partially_paid",
                                deposit="20.25", deposit_currency="NZD", reference="DEP-1")
    for change in ({"deposit": Decimal("81")}, {"deposit_currency": "USD"}, {"party_id": 5}):
        with pytest.raises(HTTPException):
            reports.update_report_status(future.id, note.model_copy(update=change), None, db, ADMIN)
    reports.update_report_status(future.id, note, None, db, ADMIN)
    result = reports.audience_report_detail("supplier", 1, PERIOD, db, ADMIN, "NZD")["data"]
    assert result["identity"]["supplier_deposit"] == "20.25"
    assert result["identity"]["supplier_payable"] == "219.75"
    line = next(item for item in result["bookings"] if item["booking_id"] == future.id)
    assert line["supplier_payable"] == "59.75"
    assert line["recorded_payment"]["status"] == "partially_paid"
    assert not db.query(Payment).count()
    assert future.supplier_net_payable == Decimal("80")
    reports.update_report_status(future.id, note.model_copy(update={"deposit": Decimal(0)}), None, db, ADMIN)
    assert reports.audience_report("supplier", 1, PERIOD, db, ADMIN, "NZD")["data"][0]["supplier_payable"] == "240.00"


def test_reschedule_notifies_assigned_supplier(db):
    supplier = db.get(Supplier, 1)
    supplier.user_id = 41
    row = booking(db, "confirmed")
    with patch.object(bookings, "_email_admins_booking_event"), patch.object(bookings, "_email_agent_booking_status"), patch.object(bookings, "_send_booking_email"):
        bookings.update_booking_travel_date(db, row.id, SimpleNamespace(tour_date="2027-06-15", reason="Test"), ADMIN)
    notice = db.query(Notification).filter_by(user_id=41, notification_type="booking_rescheduled").one()
    assert notice.entity_id == row.id and "2027-06-15" in notice.message


@pytest.mark.parametrize("method", ["pay_later", "credit", "bank_transfer"])
def test_due_date_fallback_and_overdue(db, method):
    row = booking(db)
    row.agent_payment_method = method
    row.tour_id = 42
    row.tour_start_date = datetime(2027, 5, 3)
    db.add(Invoice(booking_id=row.id, balance_due_date=row.tour_start_date))
    db.flush()
    assert bookings._agent_payment_summary(db, row)["payment_due_date"] == "2027-04-05"
    row.payment_due_date = utcnow() - timedelta(days=1)
    direct = booking(db)
    direct.booking_source = "customer"
    direct.agent_id = direct.agent_payment_method = None
    direct.payment_due_date = row.payment_due_date
    db.flush()
    for party in ("customer", "agent"):
        report = reports.audience_report(party, 1, PERIOD, db, ADMIN)["data"][0]
        assert report["pending"] == report["overdue"] == "1139.13"
        assert report["commission_overdue"] == "0.00"


def test_agent_traveller_does_not_owe_or_accept_customer_payment_notes(db):
    row = booking(db)
    detail = reports.audience_report_detail("customer", 1, PERIOD, db, ADMIN)["data"]
    assert detail["bookings"] == []
    assert detail["summary"]["pending"] == "0.00"
    assert reports.audience_report_detail("agent", 1, PERIOD, db, ADMIN)["data"]["summary"]["pending"] == "1139.13"
    note = reports.ReportStatus(audience="customer", party_id=1, status="paid", reference="CHECK")
    with pytest.raises(HTTPException) as error:
        reports.update_report_status(row.id, note, None, db, ADMIN)
    assert error.value.status_code == 409
    assert db.query(AuditLog).count() == 0
    direct = booking(db)
    direct.booking_source = "customer"
    direct.agent_id = direct.agent_payment_method = None
    db.flush()
    reports.update_report_status(direct.id, note, None, db, ADMIN)
    assert report_records.booking_records(db, direct, "customer") == {"customer": {"status": "paid"}}
    assert direct.amount_paid == 0


def test_customer_report_reconciles_bookings_and_keeps_manual_status_private(db):
    customer = SimpleNamespace(id=35, role=SimpleNamespace(slug="customer"))
    db.get(Customer, 1).user_id = customer.id
    booking(db)  # Traveller on an Agent booking, not the payer.
    for state in ("cancelled", "confirmed"):
        row = booking(db, state, "100", "200", "NZD")
        row.booking_source, row.agent_id, row.agent_payment_method = "customer", None, None
        row.payment_due_date = utcnow() - timedelta(days=1)
        row.amount_paid, row.amount_pending = Decimal("25"), Decimal("75")
        row.tourvaa_net_revenue = Decimal("12.34")
        row.payment_status = "partially_paid"
    db.flush()
    for status in ("overdue", "paid", "pending"):
        reports.update_report_status(row.id, reports.ReportStatus(
            audience="customer", party_id=1, status=status, reference="PRIVATE"), None, db, ADMIN)
        listed = bookings.get_bookings(db, actor=customer)["items"]
        assert next(item for item in listed if item["id"] == row.id)["report_records"] == {"customer": {"status": status}}
        assert bookings.get_booking_detail(db, row.id, customer)["report_records"] == {"customer": {"status": status}}
        report = reports.audience_report_detail("customer", 1, PERIOD, db, ADMIN, "NZD")["data"]
        assert report["summary"]["bookings"] == 1
        line, = report["bookings"]
        assert line["recorded_payment"]["status"] == status
        assert line["payment_status"] == "partially_paid"
        assert report["identity"]["amount"] == report["summary"]["booking_value"] == line["booking_value"] == "200.00"
        for key, expected in (("paid", "50.00"), ("pending", "150.00"), ("tourvaa_revenue", "12.34")):
            assert report["identity"][key] == report["summary"][key] == line[key] == expected
        assert report["identity"]["overdue"] == line["overdue"] == "150.00"


def test_supplier_report_status_reaches_lists_and_detail_without_settlement(db):
    supplier = SimpleNamespace(id=41, role=SimpleNamespace(slug="supplier"))
    db.get(Supplier, 1).user_id = supplier.id
    row = booking(db, "completed")
    for status in ("overdue", "partially_paid", "paid", "pending"):
        data = reports.ReportStatus(audience="supplier", party_id=1, status=status, reference="REF-17")
        reports.update_report_status(row.id, data, None, db, ADMIN)
        for actor in (supplier, ADMIN):
            item = bookings.get_bookings(db, actor=actor)["items"][0]
            assert item["report_records"] == {"supplier": {"status": status}}
        detail = bookings.get_booking_detail(db, row.id, supplier)
        assert detail["report_records"] == {"supplier": {"status": status}}
        assert detail["supplier_payment_summary"]["payment_status"] == "pending"
        listed = bookings.get_bookings(db, actor=supplier)["items"][0]
        assert listed["supplier_payment_summary"]["net_payable"] == detail["supplier_payment_summary"]["net_payable"]
        assert listed["pricing_snapshot"] == {key: detail["pricing_snapshot"][key]
                                               for key in ("supplier_currency", "display_currency", "exchange_rate")}
        report = reports.audience_report_detail("supplier", 1, PERIOD, db, ADMIN)["data"]
        assert report["bookings"][0]["recorded_payment"]["status"] == status
        assert report["bookings"][0]["recorded_payment"]["reference"] == "REF-17"
    assert not db.query(Payment).count()
    other = Supplier(supplier_name="Other", user_id=42)
    db.add(other)
    db.flush()
    row.supplier_id = other.id
    db.flush()
    assert "report_records" not in bookings.get_bookings(db, actor=ADMIN)["items"][0]


def test_agent_report_status_in_booking_lists_and_detail_is_private(db):
    owner = SimpleNamespace(id=20, role=SimpleNamespace(slug="agent"))
    row = booking(db)
    initial = (row.payment_status, row.amount_paid, row.amount_pending, row.agent_commission_amount)
    reports.update_report_status(row.id, reports.ReportStatus(
        audience="supplier", party_id=1, status="paid", reference="SUP-17"), None, db, ADMIN)
    for status in ("overdue", "paid", "pending"):
        reports.update_report_status(row.id, reports.ReportStatus(
            audience="agent", party_id=1, status=status, reference="AG-17"), None, db, ADMIN)
        expected = {"agent": {"status": status}}
        assert bookings.get_bookings(db, actor=owner)["items"][0]["report_records"] == expected
        assert bookings.get_booking_detail(db, row.id, owner)["report_records"] == expected
        assert bookings.get_bookings(db, actor=ADMIN)["items"][0]["report_records"] == {
            **expected, "supplier": {"status": "paid"},
        }
        assert (row.payment_status, row.amount_paid, row.amount_pending, row.agent_commission_amount) == initial
    other = Agent(agent_name="New agency", user_id=21, status="active", approval_status="approved")
    db.add(other)
    db.flush()
    row.agent_id = other.id
    db.flush()
    assert "agent" not in bookings.get_bookings(db, actor=ADMIN)["items"][0]["report_records"]


def test_report_status_is_audited_idempotent_and_private(db):
    row = booking(db)
    data = reports.ReportStatus(audience="agent", party_id=1, status="paid", reference="  ACC-12 ")
    initial = (row.amount_paid, row.amount_pending, row.payment_status)
    for _ in range(2):
        reports.update_report_status(row.id, data, None, db, ADMIN)
    audit = db.query(AuditLog).one()
    assert audit.actor_user_id == ADMIN.id and audit.new_values["reference"] == "ACC-12"
    assert report_records.booking_records(db, row, "agent") == {"agent": {"status": "paid"}}
    assert not report_records.booking_records(db, row, "supplier")
    assert reports.audience_report_detail("agent", 1, PERIOD, db, ADMIN)["data"]["bookings"][0]["recorded_payment"] == audit.new_values
    data.status = "overdue"
    reports.update_report_status(row.id, data, None, db, ADMIN)
    assert db.query(AuditLog).order_by(AuditLog.id.desc()).first().old_values == audit.new_values
    assert (row.amount_paid, row.amount_pending, row.payment_status) == initial
    assert not db.query(Payment).count()
    for actor in ("agent", "affiliate", "customer", "supplier"):
        with pytest.raises(HTTPException) as error:
            reports.update_report_status(row.id, data, None, db, SimpleNamespace(id=2, role=SimpleNamespace(slug=actor)))
        assert error.value.status_code == 403
    data.party_id = 2
    with pytest.raises(HTTPException):
        reports.update_report_status(row.id, data, None, db, ADMIN)


def test_affiliate_report_uses_receipts_for_pending_percentage_and_preserves_paid(db):
    partner = Affiliate(name="Partner", email="affiliate@example.test", status="active",
                        approval_status="approved", commission_percentage=3)
    db.add(partner)
    db.flush()
    row = booking(db, "confirmed", "20.93", "20.93")
    row.booking_source, row.agent_id, row.affiliate_id = "customer", None, partner.id
    row.amount_paid, row.amount_pending = Decimal("6.28"), Decimal("14.65")
    row.tourvaa_net_revenue = Decimal("-1887.43")
    row.affiliate_commission_amount = Decimal("61.56")
    row.payment_status = "partially_paid"
    conversion = AffiliateConversion(booking_id=row.id, affiliate_id=partner.id, link_id=1,
        currency="USD", commission_percentage=3, commission_amount=Decimal("61.56"),
        eligible_amount=2052, status="pending")
    db.add(conversion)
    db.flush()
    assert "affiliates" in reports.ADMIN_WORKBOOK_REPORTS
    summary = reports.affiliate_report(PERIOD, db, ADMIN)["data"][0]
    detail = reports.audience_report_detail("affiliate", partner.id, PERIOD, db, ADMIN)["data"]
    assert summary["commission_earned"] == detail["bookings"][0]["partner_earnings"] == "0.19"
    assert detail["bookings"][0]["commission_overdue"] == "0.00"
    customer = reports.audience_report_detail("customer", 1, PERIOD, db, ADMIN)["data"]
    assert customer["summary"]["tourvaa_revenue"] == detail["summary"]["tourvaa_revenue"] == "-1826.06"
    assert row.tourvaa_net_revenue == Decimal("-1887.43")
    assert conversion.commission_amount == Decimal("61.56")
    preview = affiliate_tracking.list_conversions(db, partner.id)["items"][0]
    assert preview["earned_amount"] == "0.19" and preview["receipt_base"] == "6.28"
    assert preview["commission_amount"] == "61.56"
    assert bookings._admin_net_revenue(db, row, None) == Decimal("-1826.06")
    conversion.status = "paid"
    db.flush()
    assert reports.affiliate_report(PERIOD, db, ADMIN)["data"][0]["commission_paid"] == "61.56"
    assert "earned_amount" not in affiliate_tracking.list_conversions(db, partner.id)["items"][0]
    assert bookings._admin_net_revenue(db, row, None) == row.tourvaa_net_revenue


def test_affiliate_link_commission_and_report(db):
    user = User(name="Affiliate", email="partner@example.test")
    db.add(user)
    db.flush()
    partner = Affiliate(name="Partner", user_id=user.id, email=user.email, commission_percentage=7,
                        approval_status="approved", status="active")
    db.add(partner)
    db.flush()
    affiliate_links.create_link(AffiliateLinkAdminCreate(
        affiliate_id=partner.id, link_type="custom", destination_url="/tours"), db, ADMIN)
    assert db.query(Notification).one().user_id == user.id
    row = booking(db)
    row.agent_id = None
    row.agent_commission_percentage = None
    row.booking_source = "customer"
    row.affiliate_id = partner.id
    row.affiliate_ref_code = db.query(AffiliateLink).one().ref_code
    payment = Payment(booking_id=row.id, payment_status="paid", captured_amount=200)
    db.add(payment)
    db.flush()
    for amount in (200, 500, 500):
        payment.captured_amount = amount
        payments._sync_booking_payment_fields(db, row)
        db.flush()
        assert db.query(AffiliateConversion).one().commission_amount == Decimal(amount) * Decimal("0.07")
    assert db.query(AffiliateWalletTransaction).count() == 2
    row.booking_status = "completed"
    row.tour_end_date = utcnow() - timedelta(days=3)
    data = reports.ReportStatus(audience="affiliate", party_id=partner.id, status="paid", reference="REF")
    reports.update_report_status(row.id, data, None, db, ADMIN)
    report = reports.audience_report("affiliate", partner.id, PERIOD, db, ADMIN)["data"][0]
    assert report["commission_earned"] == report["commission_overdue"] == "35.00"
    assert report["commission_paid"] == "0.00"
    assert affiliate_tracking.list_conversions(db, partner.id)["items"][0]["recorded_status"] == "paid"
    affiliate_tracking.reverse_conversion(db, row.id)
    db.flush()
    assert sum(tx.amount for tx in db.query(AffiliateWalletTransaction)) == 0


@pytest.mark.parametrize("method", ["pay_later", "credit", "bank_transfer"])
def test_reserve_confirmation_matches_issued_invoice(db, tmp_path, monkeypatch, method):
    from reportlab import rl_config
    from app.schemas.bookings import BookingStatusUpdate
    from app.services import invoices
    from app.schemas.invoices import InvoiceGenerateRequest
    from app.utils import invoices_pdf

    monkeypatch.setattr(rl_config, "pageCompression", 0)
    db.add(User(id=20, name="Agent", email="agent@example.test"))
    db.add(AppSetting(key="invoice_header_color", value="#FF0000", label="Header"))
    db.add(AppSetting(key="invoice_brand_tagline", value="Test brand tagline", label="Tagline"))
    row = booking(db, status="supplier_accepted" if method == "pay_later" else "confirmed")
    row.agent_payment_method = method
    row.adults_count, row.children_count = 2, 1
    row.adult_unit_price, row.child_unit_price = Decimal("450.00"), Decimal("239.13")
    row.booking_code = "TVAA-3"
    owner = SimpleNamespace(id=20, role=SimpleNamespace(slug="agent"))
    for module in (confirmation_receipts, invoices):
        monkeypatch.setattr(module, "get_private_docs_root", lambda: tmp_path)
    monkeypatch.setattr("app.utils.media.get_private_docs_root", lambda: tmp_path)
    monkeypatch.setattr("app.services.notification_delivery.dispatch_lifecycle_email", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.notification_delivery.dispatch_admin_lifecycle_emails", lambda *a, **kw: None)
    monkeypatch.setattr(invoices_pdf, "_plain_text_pdf", lambda *a: pytest.fail("Styled PDF failed"))
    confirmation_receipts._receipt_path(row).write_bytes(b"%PDF-stale")
    with patch.object(invoices_pdf, "_reportlab_pdf", wraps=invoices_pdf._reportlab_pdf) as render, patch.object(bookings, "_send_booking_email") as mail:
        if method == "pay_later":
            bookings.update_booking_status(db, row.id, BookingStatusUpdate(booking_status="confirmed"), ADMIN)
            issued = invoices.list_invoices(db, booking_id=row.id, actor=owner)["items"][0]
        else:
            issued = invoices.generate_invoice(db, InvoiceGenerateRequest(booking_id=row.id), ADMIN)
            bookings._email_agent_booking_status(db, row, "Booking Confirmed", "")
        assert issued["adult_count"] == 2 and issued["child_count"] == 1
        assert issued["agent_commission"] == "113.91"
        assert issued["total_payable"] == "1025.22"
        assert issued["amount_due"] == "1139.13"
        assert render.call_args.args[1]["is_booking_invoice"]
        assert render.call_args.args[1]["is_agent"]
    db.add(Invoice(booking_id=row.id, invoice_type="payment_receipt", recipient_type="agent"))
    db.flush()
    expected, filename = invoices.download_invoice_pdf(db, issued["id"], owner)
    for actor in (owner, ADMIN):
        path, name = confirmation_receipts.download_agent_confirmation(db, row.id, actor)
        assert str(path) == expected and name == filename
    assert bookings._confirmation_receipt_attachment(db, row) == [(filename, path.read_bytes(), "pdf")]
    assert mail.call_args.kwargs["attachments"] == [(filename, path.read_bytes(), "pdf")]
    assert b"BOOKING INVOICE" in path.read_bytes()
    for printed in (b"Adult price", b"USD 450.00 each", b"USD 900.00", b"Child price", b"USD 239.13 each",
                    b"Total: 3", b"Adults: 2", b"Children: 1", b"agent commission", b"USD 113.91",
                    b"TOTAL PAYABLE AFTER COMMISSION", b"USD 1,025.22"):
        assert printed in path.read_bytes()
    assert b"Test brand tagline" in path.read_bytes()
    assert b"1 0 0 rg" in path.read_bytes()
    assert path.read_bytes().startswith(b"%PDF-") and path.stat().st_size > 1000
    path.unlink()
    row.agent_commission_percentage = Decimal("5")
    row.children_count = 0
    row.adult_unit_price = Decimal("999")
    restored = confirmation_receipts.download_agent_confirmation(db, row.id, owner)[0].read_bytes()
    assert b"USD 450.00 each" in restored and b"USD 239.13 each" in restored
    assert b"USD 113.91" in restored and b"Children: 1" in restored


def test_agent_invoice_uses_booking_currency_for_partial_payment(db):
    from app.services.invoices import _agent_invoice_summary

    row = booking(db, total="100", base="200", currency="NZD")
    row.amount_paid = Decimal("30")
    row.amount_pending = Decimal("70")
    summary = _agent_invoice_summary(db, row)
    assert summary["agent_commission"] == "3.00"
    assert summary["total_payable"] == "97.00"
    assert not summary["commission_estimate"]
    assert row.amount_pending == Decimal("70")
    row.booking_source = "customer"
    assert _agent_invoice_summary(db, row) == {}



def test_agent_confirmation_reused_and_restricted(db, tmp_path):
    row = booking(db)
    owner = SimpleNamespace(id=20, role=SimpleNamespace(slug="agent"))
    with patch.object(confirmation_receipts, "get_private_docs_root", return_value=tmp_path), patch.object(
        confirmation_receipts, "generate_pdf", wraps=confirmation_receipts.generate_pdf,
    ) as generate:
        path, _ = confirmation_receipts.download_agent_confirmation(db, row.id, owner)
        assert path.read_bytes().startswith(b"%PDF-")
        assert generate.call_args.args[1]["recipient_heading"] == "AGENT"
        assert confirmation_receipts.download_agent_confirmation(db, row.id, ADMIN)[0] == path
        generate.assert_called_once()
        row.customer.user_id = 55
        with pytest.raises(HTTPException) as denied:
            confirmation_receipts.download_confirmation_receipt(db, row.id, SimpleNamespace(id=55))
        assert denied.value.status_code == 403
        owner.id = 55
        with pytest.raises(HTTPException) as error:
            confirmation_receipts.download_agent_confirmation(db, row.id, owner)
        assert error.value.status_code == 403


@pytest.mark.parametrize("source", ["agent", "customer"])
def test_confirmation_uses_admin_palette_and_footer(db, tmp_path, monkeypatch, source):
    from reportlab import rl_config

    monkeypatch.setattr(rl_config, "pageCompression", 0)
    monkeypatch.setattr(confirmation_receipts, "get_private_docs_root", lambda: tmp_path)
    row = booking(db)
    row.booking_source = source
    if source == "customer":
        row.agent_id = row.agent_payment_method = None
    for key, value in {
        "invoice_header_color": "#FF0000", "invoice_primary_color": "#00FF00",
        "invoice_accent_color": "#0000FF", "invoice_footer_legal": "Test legal footer",
        "invoice_header_layout": "brand_name", "invoice_brand_tagline": "Custom brand tagline",
        "invoice_footer_thanks": "Custom thank you",
    }.items():
        db.add(AppSetting(key=key, value=value, label=key))
    db.flush()
    path, _ = confirmation_receipts.generate_confirmation_receipt(db, row.id)
    data = path.read_bytes()
    assert b"Test legal footer" in data
    assert b"Custom brand tagline" in data and b"Custom thank you" in data
    assert b"1 0 0 rg" in data  # Header fill
    assert b"0 1 0 rg" in data  # Link text
    assert b"0 0 1 RG" in data  # Accent rule


def test_affiliate_dashboard_and_wallet_keep_currency_groups(db):
    from app.models.affiliate_tracking import AffiliateConversion
    from app.services.affiliate_payouts import get_wallet_summary

    for code, value in [("NZD", 228), ("USD", 12), ("NZD", 2)]:
        row = booking(db)
        db.add(AffiliateConversion(affiliate_id=1, link_id=1, booking_id=row.id,
                                   currency=code, commission_amount=value, status="paid"))
    db.flush()
    commissions = affiliate_tracking.get_commissions(db, 1)["commissions_by_currency"]
    balances = get_wallet_summary(db, 1)["balances_by_currency"]
    expected = {"NZD": "230.00", "USD": "12.00"}
    assert {row["currency"]: row["total_commission"] for row in commissions} == expected
    assert {row["currency"]: row["paid_lifetime"] for row in balances} == expected
    assert {row["currency"]: row["paid_commission"] for row in commissions} == expected


def test_agent_id_percentage_can_exceed_supplier_percentage(db):
    from app.routers.agents import my_commission_calculator

    db.get(Supplier, 1).commission_percentage = 5
    row = booking(db)
    preview = my_commission_calculator(1139.13, db, SimpleNamespace(id=20))["data"]
    assert preview["commission_amount"] == "113.91"
    assert preview["amount_after_commission"] == "1025.22"
    row.amount_paid = row.final_amount
    bookings.sync_partner_commissions(db, row)
    assert row.agent_commission_amount == Decimal("113.91")
    assert row.tourvaa_net_revenue < 0


def test_affiliate_percentage_rule_uses_id_but_fixed_agreement_is_preserved(db):
    from app.services.affiliate_commission import compute_commission

    partner = SimpleNamespace(id=1, commission_percentage=Decimal("10"))
    rule = SimpleNamespace(id=1, commission_type="percentage", percentage=7, fixed_amount=8)
    with patch("app.services.affiliate_commission.resolve_affiliate_commission_rule", return_value=rule):
        result = compute_commission(db, affiliate=partner, tour_id=1, eligible_amount=Decimal("1139.13"))
        assert result["commission_amount"] == Decimal("113.91")
        assert result["commission_rule_id"] is None
        rule.commission_type = "fixed"
        result = compute_commission(db, affiliate=partner, tour_id=1, eligible_amount=Decimal("1139.13"))
        assert result["commission_amount"] == Decimal("8")
        assert result["commission_rule_id"] == 1


def test_agent_id_rate_can_exceed_platform_share(db):
    row = booking(db)
    row.tourvaa_commission_amount = Decimal("30")
    assert bookings._agent_payment_summary(db, row)["commission_amount"] == "113.91"
    row.amount_paid = row.final_amount
    bookings.sync_partner_commissions(db, row)
    assert row.agent_commission_amount == Decimal("113.91")


def test_admin_duplicate_link_notifies_the_same_affiliate_once_per_link(db):
    user = User(name="Affiliate", email="links@example.test")
    db.add(user)
    db.flush()
    partner = Affiliate(name="Partner", user_id=user.id, email=user.email)
    db.add(partner)
    db.flush()
    affiliate_links.create_link(AffiliateLinkAdminCreate(
        affiliate_id=partner.id, link_type="custom", destination_url="/tours"), db, ADMIN)
    original = db.query(AffiliateLink).one()
    clone = affiliate_tracking.duplicate_link(db, original.id, ADMIN)
    notices = db.query(Notification).filter_by(user_id=user.id, notification_type="affiliate_link_created").all()
    assert len(notices) == 2
    assert {n.entity_id for n in notices} == {original.id, clone["id"]}


@pytest.mark.parametrize("assigned, expected", [(7, 7), (0, 9)])
def test_affiliate_consent_matches_saved_rate(db, assigned, expected):
    user = User(name="Affiliate", email="consent@example.test")
    db.add(user)
    db.flush()
    partner = Affiliate(name="Partner", user_id=user.id, email=user.email, commission_percentage=assigned)
    db.add(partner)
    db.flush()
    with patch("app.services.settings.get_affiliate_default_commission", return_value=Decimal(12)), patch(
        "app.services.settings.get_affiliate_commission_max", return_value=Decimal(9)
    ):
        assert Decimal(affiliates.my_affiliate(db, user)["data"]["consent_rate"]) == expected
        affiliates.accept_my_commission(None, db, user)
    assert partner.commission_percentage == expected


def test_affiliate_can_submit_without_documents(db):
    user = User(name="Affiliate", email="partner@example.test")
    db.add(user)
    db.flush()
    db.add(Affiliate(name="Partner", user_id=user.id, email=user.email, commission_percentage=7))
    db.flush()
    assert affiliates.affiliate_document_requirements(user)["data"] == []
    assert not affiliates.my_affiliate(db, user)["data"]["verification_submitted"]
    with patch("app.utils.notification_triggers.notify_affiliate_submitted_verification"):
        affiliates.submit_my_verification(None, db, user)
    db.expire_all()
    assert affiliates.my_affiliate(db, user)["data"]["verification_submitted"]


def test_deal_draft_is_private_until_published(db):
    from app.schemas.website_cms import ContentBlockPayload
    from app.services.website_cms import write_help_centre_draft, get_content_block

    key = "tour_deals_page"
    draft = ContentBlockPayload(data={"title": "Weekend offers"}, expected_version=0)
    saved = write_help_centre_draft(db, key, draft)
    assert get_content_block(db, key)["data"] == {}
    draft.expected_version = saved["version"]
    write_help_centre_draft(db, key, draft, publish=True)
    assert get_content_block(db, key)["data"] == draft.data


def test_currency_switch_does_not_remove_country_from_search(db):
    from app.models.cms import Country, Currency
    from app.routers.public import public_countries

    country = Country(country_name="Singapore", country_code="SG", slug="sg", currency_code="SGD", status="active")
    currency = Currency(name="Singapore Dollar", code="SGD", symbol="S$", status="active")
    db.add(country)
    db.flush()
    assert not public_countries(False, db, True)["items"]
    db.add(currency)
    db.flush()
    assert public_countries(False, db, True)["items"][0]["currency_code"] == "SGD"
    currency.status = "inactive"
    db.flush()
    assert not public_countries(False, db, True)["items"]
    assert public_countries(False, db)["items"][0]["country_name"] == "Singapore"


@pytest.mark.parametrize("file_type", ["csv", "xlsx", "pdf"])
def test_selected_currency_export(db, file_type):
    import asyncio
    from io import BytesIO
    from openpyxl import load_workbook

    booking(db, "completed", "100", "200", "NZD")
    response = reports.audience_report_export("supplier", 1, "all", "", "", file_type, db, ADMIN, "NZD")

    async def read():
        return b"".join([chunk if isinstance(chunk, bytes) else chunk.encode() async for chunk in response.body_iterator])

    data = asyncio.run(read())
    if file_type == "csv":
        assert b"Booking Value (NZD)" in data and b"200.00" in data
        assert b"Supplier net payable,NZD " in data and b"Completed bookings,1" in data
    elif file_type == "xlsx":
        sheet = load_workbook(BytesIO(data)).active
        assert sheet["J10"].value == "Booking Value (NZD)"
        assert Decimal(sheet["J11"].value) == 200
        assert sheet["D6"].value == "Deposit"
        assert sheet["D7"].value == "Supplier net payable"
        assert sheet["E7"].value == f'NZD {sheet["O11"].value}'
    else:
        assert data.startswith(b"%PDF-")


@pytest.mark.parametrize("source", ["agent", "customer"])
@pytest.mark.parametrize("state", ["failed", "unpaid", "pending", "abandoned", "voided"])
def test_gateway_attempt_cannot_enter_reports_or_accept_manual_status(db, source, state):
    row = booking(db, "pending_payment", "100", "100")
    row.payment_status = state
    row.agent_payment_method = "pay_full" if source == "agent" else None
    row.booking_source = source
    if source == "customer":
        row.agent_id = None
    db.flush()
    for audience in ("supplier", "agent", "customer"):
        detail = reports.audience_report_detail(audience, 1, PERIOD, db, ADMIN)["data"]
        assert not detail["bookings"]
        assert detail["identity"]["amount"] == "0.00"
        status = reports.ReportStatus(audience=audience, party_id=1, status="paid", reference="REF")
        with pytest.raises(HTTPException) as rejected:
            reports.update_report_status(row.id, status, None, db, ADMIN)
        assert rejected.value.status_code == 409
    assert db.query(AuditLog).count() == 0


def test_real_reserve_and_deposit_are_retained(db):
    booking(db, "pending_payment", "100", "100")
    deposit = booking(db, "pending_payment", "200", "200")
    deposit.agent_payment_method = "pay_full"
    deposit.payment_status = "partially_paid"
    deposit.amount_paid, deposit.amount_pending = 50, 150
    db.flush()
    for party in ("agent", "supplier"):
        totals = reports.audience_report_detail(party, 1, PERIOD, db, ADMIN)["data"]["summary"]
        assert totals["bookings"] == 2
        assert totals["booking_value"] == "300.00"
        assert totals["pending"] == "250.00"


def test_missing_conversion_is_ineligible_for_affiliate_report_and_status(db):
    partner = Affiliate(name="Travel", email="affiliate@example.test", status="active")
    db.add(partner)
    db.flush()
    row = booking(db)
    row.affiliate_id = partner.id
    row.booking_source = "customer"
    row.agent_id = None
    db.flush()
    assert not reports.audience_report_detail("affiliate", partner.id, PERIOD, db, ADMIN)["data"]["bookings"]
    data = reports.ReportStatus(audience="affiliate", party_id=partner.id, status="paid", reference="TEST")
    with pytest.raises(HTTPException) as error:
        reports.update_report_status(row.id, data, None, db, ADMIN)
    assert error.value.status_code == 409
    assert db.query(AuditLog).count() == 0


def test_supplier_ledger_is_consistent_across_both_admin_fields_supplier_and_report(db):
    from app.models.supplier_ledger import SupplierLedger

    db.get(Supplier, 1).commission_percentage = 20
    row = booking(db, "completed", "100", "200", "NZD")
    db.add(SupplierLedger(booking_id=row.id, supplier_id=1, gross_amount=200,
                          commission_amount=50, net_payable=150, currency="NZD"))
    db.flush()
    details = bookings.serialize_booking(db, row, detail=True, include_supplier_breakdown=True)
    assert details["supplier_net_payable"] == details["supplier_breakdown"]["net_payable"] == "150.00"
    assert bookings._supplier_payment_summary(db, row)["net_payable"] == "150.00"
    assert reports.audience_report("supplier", 1, PERIOD, db, ADMIN, "USD")["data"][0]["supplier_payable"] == "75.00"
    assert row.supplier_net_payable == Decimal("160.00")


def test_conversion_rounding_reconciles_without_reopening_refunds(db):
    row = booking(db, "confirmed", "100.02", "125.03", "NZD")
    row.booking_source = "customer"
    row.agent_id = None
    row.amount_paid = row.amount_pending = Decimal("50.01")
    row.exchange_rate = Decimal("0.80")
    row.payment_status = "partially_paid"
    db.flush()
    info = reports.audience_report_detail("customer", 1, PERIOD, db, ADMIN, "NZD")["data"]
    for item in [info["summary"], info["bookings"][0]]:
        assert item["paid"] == "62.51"
        assert item["pending"] == "62.52"
        assert item["booking_value"] == "125.03"
    assert info["identity"]["pending"] == "62.52"
    row.payment_status = "partially_refunded"
    row.amount_pending = 0
    db.flush()
    assert reports.audience_report("customer", 1, PERIOD, db, ADMIN, "NZD")["data"][0]["pending"] == "0.00"


@pytest.mark.parametrize("channel", ["agent", "affiliate"])
def test_storefront_partner_percent_rounds_before_fx_and_tracks_net_receipts(db, channel):
    # USD 100.03 storefront, 10% = USD 10.00 = NZD 20.00 at the locked rate.
    row = booking(db, total="100.03", base="200", currency="NZD")
    row.agent_markup = Decimal("3")
    row.non_commissionable_addon_amount = Decimal("7")
    row.cost_plus_customer_amount = Decimal("10")
    supplier_net = row.supplier_net_payable
    if channel == "affiliate":
        partner = Affiliate(name="Travel", email="partner@example.test", status="active",
                            approval_status="approved", commission_percentage=10)
        db.add(partner)
        db.flush()
        affiliate_links.create_link(AffiliateLinkAdminCreate(
            affiliate_id=partner.id, link_type="custom", destination_url="/tours"), db, ADMIN)
        row.booking_source, row.agent_id, row.affiliate_id = "customer", None, partner.id
        row.affiliate_ref_code = db.query(AffiliateLink).one().ref_code
    else:
        estimate = bookings._agent_payment_summary(db, row)
        assert estimate["commission_amount"] == "20.00"
        assert estimate["commission_payable"] == "0.00"
        assert estimate["agent_price_after_commission"] == "90.03"
    payment = Payment(booking_id=row.id, payment_status="paid")
    db.add(payment)
    for captured, refunded, expected in [
        ("40.05", "0", "8.02"), ("100.03", "0", "20.00"),
        ("100.03", "10", "18.00"), ("100.03", "100.03", "0.00"),
    ]:
        payment.captured_amount = Decimal(captured)
        payment.refunded_amount = Decimal(refunded)
        db.flush()
        payments._sync_booking_payment_fields(db, row)
        db.flush()
        assert getattr(row, f"{channel}_commission_amount") == Decimal(expected)
        if channel == "affiliate":
            conversion = db.query(AffiliateConversion).one()
            assert conversion.currency == "NZD"
            assert conversion.commission_amount == Decimal(expected)
            assert conversion.original_commission == Decimal("8.02")
            partner.commission_percentage = 5
        assert row.supplier_net_payable == supplier_net


def test_stale_link_cannot_credit_another_affiliate_id(db):
    partner = Affiliate(name="Travel", email="partner@example.test", status="active",
                        approval_status="approved", commission_percentage=10)
    db.add(partner)
    db.flush()
    affiliate_links.create_link(AffiliateLinkAdminCreate(
        affiliate_id=partner.id, link_type="custom", destination_url="/tours"), db, ADMIN)
    row = booking(db)
    row.affiliate_id = partner.id + 1
    link = db.query(AffiliateLink).one()
    assert affiliate_tracking.record_conversion(
        db, ref_code=link.ref_code, booking_id=row.id, booking_amount=Decimal("100"),
    ) is None
    assert db.query(AffiliateWalletTransaction).count() == 0


def test_zero_storefront_does_not_fall_back_to_pre_discount_total(db):
    row = booking(db)
    row.final_amount = 0
    row.total_cost = 100
    row.amount_paid = 100
    assert bookings.eligible_partner_amount(row) == 0
    assert bookings.eligible_partner_amount(row, estimate=True) == 0


def test_full_agent_id_rate_for_estimates_and_payments(db):
    db.get(Supplier, 1).commission_percentage = 10
    row = booking(db)
    for amount in (0, row.final_amount):
        row.amount_paid = amount
        bookings.sync_partner_commissions(db, row)
        summary = bookings._agent_payment_summary(db, row)
        assert row.tourvaa_commission_amount == Decimal("111.68")
        assert summary["commission_before_cap"] is None
        assert summary["commission_cap_reduction"] is None
        assert summary["commission_amount"] == "113.91"
        assert summary["commission_base_amount"] == "1139.13"
        assert summary["commission_percentage"] == "10.00"
        assert summary["agent_price_after_commission"] == "1025.22"
        assert summary["commission_estimate"] == (amount == 0)
    assert row.tourvaa_net_revenue == row.tourvaa_gross_revenue - Decimal("113.91")
    assert not reports.audience_report_detail("agent", 1, PERIOD, db, ADMIN)["data"]["bookings"][0]["commission_capped"]


def test_affiliate_id_wins_over_link_and_platform_share(db):
    partner = Affiliate(name="Travel", email="affiliate@example.test", status="active",
                        approval_status="approved", commission_percentage=10)
    db.add(partner)
    db.flush()
    affiliate_links.create_link(AffiliateLinkAdminCreate(
        affiliate_id=partner.id, link_type="custom", destination_url="/tours"), db, ADMIN)
    db.get(Supplier, 1).commission_percentage = 10
    row = booking(db)
    row.booking_source, row.agent_id, row.affiliate_id = "customer", None, partner.id
    link = db.query(AffiliateLink).one()
    link.commission_type_override = "percentage"
    link.commission_percentage_override = 7
    row.affiliate_ref_code = link.ref_code
    db.add(Payment(booking_id=row.id, payment_status="paid", captured_amount=row.final_amount))
    db.flush()
    payments._sync_booking_payment_fields(db, row)
    db.flush()
    conversion = affiliate_tracking.list_conversions(db, partner.id)["items"][0]
    assert conversion["commission_amount"] == "113.91"
    assert conversion["commission_percentage"] == "10.00"
    assert conversion["commission_before_cap"] is None
    assert row.tourvaa_net_revenue == row.tourvaa_gross_revenue - Decimal("113.91")
    preview = affiliates.affiliate_commission_calculator(partner.id, 1139.13, None, db, ADMIN)
    assert preview["data"]["commission_amount"] == "113.91"
    assert preview["data"]["amount_after_commission"] == "1025.22"
    detail = reports.audience_report_detail("affiliate", partner.id, PERIOD, db, ADMIN)["data"]
    assert not detail["bookings"][0]["commission_capped"]


def test_affiliate_bank_selection_survives_rejected_paypal_request(db):
    from app.schemas.affiliate_tracking import AffiliatePayoutMethodCreate, AffiliatePayoutMethodUpdate
    from app.services.affiliate_payouts import create_payout_method, list_payout_methods, update_payout_method

    bank = AffiliatePayoutMethodCreate(method_type="bank_transfer", bank_name="Test Bank", is_default=True)
    create_payout_method(db, 1, bank)
    with pytest.raises(HTTPException) as rejected:
        create_payout_method(db, 1, AffiliatePayoutMethodCreate(method_type="PayPal", is_default=True))
    assert rejected.value.status_code == 422
    methods = list_payout_methods(db, 1)
    assert len(methods) == 1 and methods[0]["is_default"] and methods[0]["bank_name"] == "Test Bank"
    with pytest.raises(HTTPException) as invalid:
        update_payout_method(db, 1, methods[0]["id"], AffiliatePayoutMethodUpdate(paypal_email="test@example.test"))
    assert invalid.value.status_code == 422
    assert list_payout_methods(db, 1) == methods

def test_combined_contact_editor_preserves_both_blocks_and_rejects_stale_changes(db):
    from app.schemas.website_cms import ContentBlockPayload
    from app.services.website_cms import get_content_block, upsert_content_block

    def save_block(key, version, **values):
        return upsert_content_block(db, key, ContentBlockPayload(data=values, expected_version=version))

    save_block("contact_page_channels", 0, phone_hint="Call")
    save_block("contact_page_form", 0, phone_hint="Number")
    key = "contact_page_inquiry"
    snapshot = get_content_block(db, key)
    assert snapshot["data"] == {"phone_hint": "Call", "form_phone_hint": "Number"}
    result = save_block(key, snapshot["version"], phone_hint="Hotline", form_phone_hint="Mobile")
    assert get_content_block(db, "contact_page_channels")["data"]["phone_hint"] == "Hotline"
    assert get_content_block(db, "contact_page_form")["data"]["phone_hint"] == "Mobile"
    with pytest.raises(HTTPException) as invalid:
        save_block(key, result["version"], contact_email="invalid", form_title="Must not save")
    assert invalid.value.status_code == 422
    save_block("contact_page_form", 2, title="Changed")
    with pytest.raises(HTTPException) as conflict:
        save_block(key, result["version"], phone_hint="Stale")
    assert conflict.value.status_code == 409
    assert get_content_block(db, key)["data"] == {"phone_hint": "Hotline", "form_title": "Changed"}

def test_commission_matches_booking_agent_and_locked_rate(db):
    first = booking(db)
    second = booking(db)
    assert second.agent.id == first.agent_id
    agent = Agent(agent_name="Another", user_id=21, discount_type="percentage", discount_value=7.5)
    db.add(agent)
    db.flush()
    second.agent_id = agent.id
    bookings._apply_commission_snapshot(db, second)
    agent.discount_value = 4
    db.flush()
    assert bookings._agent_payment_summary(db, first)["commission_amount"] == "113.91"
    summary = bookings._agent_payment_summary(db, second)
    assert summary["commission_percentage"] == "7.50"
    assert summary["commission_amount"] == "85.43"
    assert summary["agent_price_after_commission"] == "1053.70"
    assert summary["commission_payable"] == "0.00"
    second.amount_paid = Decimal("200")
    bookings.sync_partner_commissions(db, second)
    summary = bookings._agent_payment_summary(db, second)
    assert summary["commission_base_amount"] == "200.00"
    assert summary["commission_amount"] == "15.00"
    assert summary["agent_price_after_commission"] == "1124.13"


def test_agent_summary_never_shows_other_owner_or_reversed_payable(db):
    row = booking(db)
    entry = agent_ledger.create_ledger_entry(db, booking=row, agent_id=1, gross_amount=row.final_amount,
                                             commission_amount=Decimal("12"), commission_percentage=10)
    db.flush()
    entry.status = "refunded"
    row.booking_status = "cancelled"
    summary = bookings._agent_payment_summary(db, row)
    assert summary["commission_reversed"]
    assert summary["commission_amount"] == summary["commission_payable"] == "0.00"
    assert entry.commission_amount == Decimal("12")
    entry.agent_id = 2
    db.flush()
    assert bookings._agent_payment_summary(db, row) is None


@pytest.mark.parametrize("field", ["agent_id", "affiliate_id", "supplier_id"])
def test_booking_edit_cannot_move_financial_owner(db, field):
    row = booking(db)
    with pytest.raises(HTTPException) as exc:
        bookings.update_booking(db, row.id, bookings.BookingUpdate(**{field: 9}), ADMIN)
    assert exc.value.status_code == 409
    assert (row.agent_id, row.affiliate_id, row.supplier_id) == (1, None, 1)


def test_open_commission_preview_reconciles_all_reports_without_mutation(db):
    row = booking(db, total="1259.67", base="2280", currency="NZD")
    row.exchange_rate = Decimal("0.541653")
    row.agent_commission_amount = Decimal("228")
    row.tourvaa_gross_revenue, row.tourvaa_net_revenue = Decimal("273.60"), Decimal("45.60")
    ledger = agent_ledger.create_ledger_entry(db, booking=row, agent_id=1, gross_amount=row.final_amount,
                                             commission_amount=Decimal("228"), commission_percentage=10)
    db.flush()
    db.get(Agent, 1).discount_value = 7
    db.flush()
    summary = bookings._agent_payment_summary(db, row)
    assert summary["checkout_commission"] == "125.97"
    assert summary["agent_price_after_commission"] == "1133.70"
    assert summary["commission_amount"] == "232.57"
    assert summary["commission_payable"] == "0.00"
    for audience in ("supplier", "agent", "customer"):
        values = next(reports._report_values(db, audience, [row], "NZD"))[2]
        assert values["tourvaa_revenue"] == Decimal("273.60")
        if audience == "agent":
            assert values["commission_earned"] == 0
    entry = agent_ledger.get_agent_ledger(db, 1)["items"][0]
    assert entry["earned_amount"] == entry["earned_pending"] == "0.00"
    assert ledger.amount_pending == row.agent_commission_amount == 228
    assert bookings._admin_net_revenue(db, row, summary) == Decimal("273.60")
    assert row.tourvaa_net_revenue == Decimal("45.60")
    assert not db.dirty


def test_exact_checkout_commission_survives_settlement_rounding(db):
    row = booking(db, total="100.05", base="2.00", currency="NZD")
    row.exchange_rate = Decimal("50")
    for paid in (Decimal(0), row.final_amount):
        row.amount_paid = paid
        summary = bookings._agent_payment_summary(db, row)
        assert summary["checkout_commission"] == "10.01"
        assert summary["commission_amount"] == "0.20"
        assert summary["agent_price_after_commission"] == "90.04"
        assert summary["commission_payable"] == ("0.20" if paid else "0.00")
        values = next(reports._report_values(db, "agent", [row], "USD"))[2]
        assert values["commission_earned"] == (Decimal("10.01") if paid else 0)


def test_payment_sync_repairs_only_open_ledger_when_snapshot_already_matches(db):
    row = booking(db)
    row.amount_paid = Decimal("100")
    bookings.sync_partner_commissions(db, row)
    ledger = agent_ledger.create_ledger_entry(db, booking=row, agent_id=1, gross_amount=row.final_amount,
                                             commission_amount=Decimal("90"), commission_percentage=10)
    db.flush()
    bookings.sync_partner_commissions(db, row)
    assert ledger.commission_amount == ledger.amount_pending == ledger.net_payable == 10
    ledger.status = "reserved"
    row.amount_paid = Decimal("200")
    bookings.sync_partner_commissions(db, row)
    assert ledger.amount_pending == 10
    assert bookings._agent_payment_summary(db, row)["commission_payable"] == "10.00"


def test_payout_selection_rejects_different_booking_owner(db):
    from app.models.supplier_ledger import SupplierLedger
    from app.services import supplier_ledger, affiliate_payouts
    row = booking(db, "completed")
    row.completed_at = row.tour_end_date = utcnow() - timedelta(days=10)
    row.affiliate_id = 1
    agent = agent_ledger.create_ledger_entry(db, booking=row, agent_id=1, gross_amount=row.final_amount,
                                            commission_amount=Decimal(20), commission_percentage=10)
    supplier = SupplierLedger(booking_id=row.id, supplier_id=1, gross_amount=200,
                              commission_amount=50, net_payable=150, amount_pending=150, currency="USD")
    referral = AffiliateConversion(booking_id=row.id, affiliate_id=1, link_id=1, commission_amount=5)
    db.add_all([supplier, referral])
    db.flush()
    assert affiliate_payouts._payable_conversions(db, 1) == [referral]
    row.agent_id = row.supplier_id = row.affiliate_id = 2
    db.flush()
    assert not affiliate_payouts._payable_conversions(db, 1)
    assert bookings._agent_payment_summary(db, row) is None
    for service, entry in ((agent_ledger, agent), (supplier_ledger, supplier)):
        with pytest.raises(HTTPException) as exc:
            service._select_payout_ledgers(db, 1, SimpleNamespace(ledger_ids=[entry.id]))
        assert exc.value.status_code in (400, 409)


def test_checkout_rejects_invalid_referral_but_preserves_an_existing_booking(db):
    partner = Affiliate(name="Travel", email="affiliate@example.test", status="active",
                        approval_status="approved", commission_percentage=3)
    db.add(partner)
    db.flush()
    affiliate_links.create_link(AffiliateLinkAdminCreate(
        affiliate_id=partner.id, link_type="custom", destination_url="/tours"), db, ADMIN)
    link = db.query(AffiliateLink).one()
    assert affiliate_tracking.resolve_affiliate_link(db, link.ref_code) == link
    partner.status = "inactive"
    assert affiliate_tracking.resolve_affiliate_link(db, link.ref_code) is None
    partner.status = "active"
    link.valid_until = utcnow() - timedelta(days=1)
    db.flush()
    db.expire(link)
    assert affiliate_tracking.resolve_affiliate_link(db, link.ref_code) is None
    with pytest.raises(HTTPException):
        affiliate_tracking.track_click(db, link.ref_code)
    row = booking(db, total="20.93")
    row.booking_source, row.agent_id, row.affiliate_id = "customer", None, partner.id
    row.affiliate_ref_code, row.amount_paid = link.ref_code, Decimal("6.28")
    conversion = affiliate_tracking.record_conversion(
        db, ref_code=link.ref_code, booking_id=row.id, booking_amount=row.amount_paid)
    assert conversion.commission_amount == Decimal("0.19")


def test_agent_statement_does_not_add_different_settlement_currencies(db):
    for code in ("NZD", "USD"):
        row = booking(db, "completed", total="100", currency=code)
        row.amount_paid = Decimal("100")
        agent_ledger.create_ledger_entry(db, booking=row, agent_id=1, gross_amount=Decimal("100"),
                                         commission_amount=Decimal("10"), commission_percentage=10)
    db.flush()
    statement = agent_ledger.get_agent_statement(db, 1)
    assert statement["total_commission"] is None
    assert [(g["currency"], g["total_pending"]) for g in statement["totals_by_currency"]] == [
        ("NZD", "20.00"), ("USD", "10.00")
    ]


def test_affiliate_payout_rejects_mixed_currency_and_reserved_conversion(db):
    from app.models.affiliate_tracking import AffiliatePayout, AffiliatePayoutItem
    rows = []
    for code in ("USD", "NZD"):
        row = booking(db, "completed")
        row.affiliate_id = 1
        row.tour_end_date = utcnow() - timedelta(days=10)
        rows.append(AffiliateConversion(booking_id=row.id, link_id=1, affiliate_id=1, commission_amount=10,
                                        currency=code, status="confirmed"))
    db.add_all(rows)
    db.flush()
    data = SimpleNamespace(affiliate_id=1, conversion_ids=[r.id for r in rows])
    with pytest.raises(HTTPException) as mixed:
        affiliate_tracking.create_payout(db, data, ADMIN)
    assert mixed.value.status_code == 400
    payout = AffiliatePayout(affiliate_id=1, total_amount=10, currency="USD", status="requested",
                             payment_method="bank_transfer")
    db.add(payout)
    db.flush()
    db.add(AffiliatePayoutItem(conversion_id=rows[0].id, payout_id=payout.id, amount=10))
    db.flush()
    data.conversion_ids = [rows[0].id]
    with pytest.raises(HTTPException) as held:
        affiliate_tracking.create_payout(db, data, ADMIN)
    assert held.value.status_code == 409
    assert not db.query(AffiliateWalletTransaction).count()


def test_agent_deposit_reconciles_without_changing_receipts_or_earnings(db):
    row = booking(db, "confirmed", "100", "200", "NZD")
    row.amount_paid, row.amount_pending = Decimal(30), Decimal(70)
    db.flush()
    note = reports.ReportStatus(audience="agent", party_id=1, status="partially_paid",
                                deposit="40", deposit_currency="USD", reference="AG-40", deposit_reference=" Transfer 40 ")
    for changes in ({"deposit": Decimal(101)}, {"deposit_currency": "NZD"}, {"party_id": 2}):
        with pytest.raises(HTTPException):
            reports.update_report_status(row.id, note.model_copy(update=changes), None, db, ADMIN)
    for deposit, paid, pending in [(40, "80.00", "120.00"), (20, "60.00", "140.00"), (0, "60.00", "140.00")]:
        reports.update_report_status(row.id, note.model_copy(update={"deposit": Decimal(deposit)}), None, db, ADMIN)
        report = reports.audience_report_detail("agent", 1, PERIOD, db, ADMIN, "NZD")["data"]
        line = report["bookings"][0]
        assert line["recorded_payment"].get("deposit_reference") == ("Transfer 40" if deposit else None)
        assert line["deposit_currency"] == "USD"
        assert line["agent_deposit"] == f"{deposit * 2:.2f}"
        assert report["identity"]["commission_percentage"] == "10.00"
        for item in (report["identity"], report["summary"], line):
            assert (item["paid"], item["pending"]) == (paid, pending)
        assert (row.amount_paid, row.amount_pending) == (30, 70)
        assert line["partner_earnings"] == "6.00"


def test_departure_rate_is_identical_for_date_and_start_date(db):
    from app.models.tours import TourDatePrice
    from app.schemas.bookings import BookingCreate

    from app.models.cms import Tour

    db.add(Tour(id=1, title="Departure", slug="departure", status="published", price_start_per_person=1000))
    rate = TourDatePrice(tour_id=1, price_date=datetime(2027, 6, 4).date(), adult_price=1140)
    db.add(rate)
    db.flush()
    for field in ("tour_date", "tour_start_date"):
        details = {}
        data = BookingCreate(tour_id=1, no_of_adults=2, **{field: "2027-06-04"})
        bookings._price_booking(db, data, pricing_details=details)
        assert details["date_price_id"] == rate.id
        assert details["supplier_base_amount"] == Decimal("2280.00")

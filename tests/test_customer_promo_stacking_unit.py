from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.models.tours import TourDiscount
from app.services import bookings, discounts


class _Query:
    def __init__(self, model, row, redeemed=False):
        self.model = model
        self.row = row
        self.redeemed = redeemed

    def filter(self, *_args):
        return self

    def with_for_update(self):
        return self

    def join(self, *_args):
        return self

    def first(self):
        if self.model is TourDiscount:
            return self.row
        return SimpleNamespace(id=1) if self.redeemed else None


class _DB:
    def __init__(self, row, redeemed=False):
        self.row = row
        self.redeemed = redeemed

    def query(self, model):
        return _Query(model, self.row, self.redeemed)


def _quote(*args, departure_date=date(2026, 12, 8), **kwargs):
    return bookings._resolve_discount_components(*args, departure_date=departure_date, **kwargs)


def _discount(*, assigned_customer_id=23, start_date=None, end_date=None, discount_type="percentage", discount_value="2"):
    return SimpleNamespace(
        id=9,
        discount_code="TOURDIS01",
        discount_type=discount_type,
        discount_value=Decimal(discount_value),
        discount_scope="tour",
        tour_id=17,
        category_id=None,
        country_id=None,
        status="active",
        start_date=start_date or datetime(2026, 12, 5, tzinfo=timezone.utc),
        end_date=end_date or datetime(2026, 12, 15, tzinfo=timezone.utc),
        usage_limit=None,
        used_count=0,
        minimum_booking_amount=Decimal("0"),
        funded_by="TOURVAA",
        assigned_customer_id=assigned_customer_id,
        show_on_website=False,
    )


def _activate_automatic_offer(monkeypatch):
    automatic = SimpleNamespace(
        discount_type="percentage",
        discount_value=Decimal("40"),
        start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
        end_date=datetime(2026, 12, 31, tzinfo=timezone.utc),
        minimum_booking_amount=Decimal("0"),
        usage_limit=None,
        used_count=0,
    )
    monkeypatch.setattr(
        discounts,
        "find_active_discount_stack",
        lambda _db, _tour, lock=False: {"supplier": None, "tourvaa": automatic},
    )
    monkeypatch.setattr(bookings, "utcnow", lambda: datetime(2026, 12, 8, 12, tzinfo=timezone.utc))
    return automatic


def test_customer_promo_stacks_after_automatic_offer_and_keeps_funding_separate(monkeypatch):
    automatic = _activate_automatic_offer(monkeypatch)
    promo = _discount()
    rows = []
    result = _quote(
        _DB(promo),
        "TOURDIS01",
        SimpleNamespace(id=17, category_id=3, country_id=4),
        Decimal("1744.20"),
        customer_id=23,
        redemption_rows=rows,
    )

    assert result["automatic_amount"] == Decimal("697.68")
    assert result["manual_amount"] == Decimal("20.93")
    assert result["total_amount"] == Decimal("718.61")
    assert Decimal("1744.20") - result["total_amount"] == Decimal("1025.59")
    assert result["automatic_funded_by"] == "TOURVAA"
    assert result["manual_funded_by"] == "TOURVAA"
    assert rows[0][1] == Decimal("697.68")
    assert rows[1][1] == Decimal("20.93")
    assert rows[1][2] == 23
    assert automatic.used_count == 0  # quote preview never consumes either offer
    assert promo.used_count == 0

    baseline = bookings.compute_booking_financial_split(
        base_amount=Decimal("1744.20"),
        supplier_base_amount=Decimal("1026.00"),
        commission_percentage=Decimal("10"),
    )
    stacked = bookings.compute_booking_financial_split(
        base_amount=Decimal("1744.20"),
        supplier_base_amount=Decimal("1026.00"),
        automatic_discount_amount=result["automatic_amount"],
        automatic_discount_funded_by=result["automatic_funded_by"],
        manual_promo_discount_amount=result["manual_amount"],
        manual_promo_discount_funded_by=result["manual_funded_by"],
        commission_percentage=Decimal("10"),
    )
    assert stacked["supplier_net_payable"] == baseline["supplier_net_payable"]
    assert stacked["commission_amount"] == baseline["commission_amount"]


def test_assigned_promo_rejects_a_different_customer(monkeypatch):
    _activate_automatic_offer(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _quote(
            _DB(_discount()),
            "TOURDIS01",
            SimpleNamespace(id=17, category_id=3, country_id=4),
            Decimal("1744.20"),
            customer_id=24,
        )
    assert "not assigned" in exc.value.detail


def test_assigned_promo_rejects_departure_before_start(monkeypatch):
    _activate_automatic_offer(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _quote(
            _DB(_discount(
                start_date=datetime(2027, 6, 6, tzinfo=timezone.utc),
                end_date=datetime(2027, 7, 31, 23, 59, tzinfo=timezone.utc),
            )),
            "TOURDIS01",
            SimpleNamespace(id=17, category_id=3, country_id=4),
            Decimal("1744.20"),
            customer_id=23,
        )
    assert "not valid for this departure date yet" in exc.value.detail


def test_future_manual_code_does_not_remove_automatic_offer(monkeypatch):
    _activate_automatic_offer(monkeypatch)
    with pytest.raises(HTTPException, match="not valid for this departure date yet"):
        _quote(
            _DB(_discount(start_date=datetime(2026, 12, 9, tzinfo=timezone.utc))),
            "TOURDIS01",
            SimpleNamespace(id=17, category_id=3, country_id=4),
            Decimal("1744.20"),
            customer_id=23,
        )

    automatic_only = _quote(
        _DB(None),
        None,
        SimpleNamespace(id=17, category_id=3, country_id=4),
        Decimal("1744.20"),
        customer_id=23,
    )
    assert automatic_only["automatic_amount"] == Decimal("697.68")
    assert automatic_only["manual_amount"] == Decimal("0.00")


def test_fixed_manual_promo_applies_after_automatic_offer(monkeypatch):
    _activate_automatic_offer(monkeypatch)
    result = _quote(
        _DB(_discount(discount_type="fixed", discount_value="100")),
        "TOURDIS01",
        SimpleNamespace(id=17, category_id=3, country_id=4),
        Decimal("1744.20"),
        customer_id=23,
    )

    assert result["automatic_amount"] == Decimal("697.68")
    assert result["manual_amount"] == Decimal("100.00")
    assert result["total_amount"] == Decimal("797.68")
    assert Decimal("1744.20") - result["total_amount"] == Decimal("946.52")

    baseline = bookings.compute_booking_financial_split(
        base_amount=Decimal("1744.20"),
        supplier_base_amount=Decimal("1026.00"),
        commission_percentage=Decimal("10"),
    )
    stacked = bookings.compute_booking_financial_split(
        base_amount=Decimal("1744.20"),
        supplier_base_amount=Decimal("1026.00"),
        automatic_discount_amount=result["automatic_amount"],
        automatic_discount_funded_by=result["automatic_funded_by"],
        manual_promo_discount_amount=result["manual_amount"],
        manual_promo_discount_funded_by=result["manual_funded_by"],
        commission_percentage=Decimal("10"),
    )
    assert stacked["supplier_net_payable"] == baseline["supplier_net_payable"]
    assert stacked["commission_amount"] == baseline["commission_amount"]


def test_assigned_promo_rejects_duplicate_customer_redemption(monkeypatch):
    _activate_automatic_offer(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _quote(
            _DB(_discount(), redeemed=True),
            "TOURDIS01",
            SimpleNamespace(id=17, category_id=3, country_id=4),
            Decimal("1744.20"),
            customer_id=23,
        )
    assert "already been redeemed" in exc.value.detail


@pytest.mark.parametrize(
    ("supplier_discount_percent", "storefront_subtotal", "automatic_saving", "manual_saving", "final_payable"),
    [
        (Decimal("10"), Decimal("1744.20"), Decimal("697.68"), Decimal("104.65"), Decimal("941.87")),
        (Decimal("0"), Decimal("1938.00"), Decimal("775.20"), Decimal("116.28"), Decimal("1046.52")),
    ],
)
def test_hidden_general_code_takes_ten_percent_after_automatic_offer(
    monkeypatch, supplier_discount_percent, storefront_subtotal, automatic_saving, manual_saving, final_payable,
):
    _activate_automatic_offer(monkeypatch)
    supplier_original = Decimal("1140.00")
    discounted_supplier = supplier_original * (Decimal("1") - supplier_discount_percent / Decimal("100"))
    assert discounted_supplier * Decimal("1.70") == storefront_subtotal

    promo = _discount(assigned_customer_id=None, discount_value="10")
    assert promo.show_on_website is False
    rows = []
    result = _quote(
        _DB(promo), "TOURDIS01", SimpleNamespace(id=17, category_id=3, country_id=4),
        storefront_subtotal, customer_id=24, redemption_rows=rows,
    )

    assert result["automatic_amount"] == automatic_saving
    assert result["manual_amount"] == manual_saving
    assert storefront_subtotal - result["total_amount"] == final_payable
    assert rows[1][2] is None  # A general code has no assigned-customer restriction.

    baseline = bookings.compute_booking_financial_split(
        base_amount=storefront_subtotal,
        supplier_base_amount=discounted_supplier,
        commission_percentage=Decimal("10"),
    )
    stacked = bookings.compute_booking_financial_split(
        base_amount=storefront_subtotal,
        supplier_base_amount=discounted_supplier,
        automatic_discount_amount=automatic_saving,
        automatic_discount_funded_by="TOURVAA",
        manual_promo_discount_amount=manual_saving,
        manual_promo_discount_funded_by="TOURVAA",
        commission_percentage=Decimal("10"),
    )
    assert stacked["supplier_net_payable"] == baseline["supplier_net_payable"]
    assert stacked["commission_amount"] == baseline["commission_amount"]


def test_manual_code_rejects_departure_after_end(monkeypatch):
    _activate_automatic_offer(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _quote(
            _DB(_discount(end_date=datetime(2026, 12, 7, 23, 59, tzinfo=timezone.utc))),
            "TOURDIS01", SimpleNamespace(id=17, category_id=3, country_id=4),
            Decimal("1938.00"), customer_id=23,
        )
    assert "expired" in exc.value.detail


def test_manual_code_can_apply_after_automatic_campaign_expires(monkeypatch):
    monkeypatch.setattr(
        discounts,
        "find_active_discount_stack",
        lambda _db, _tour, lock=False: {"supplier": None, "tourvaa": None},
    )
    monkeypatch.setattr(bookings, "utcnow", lambda: datetime(2027, 6, 10, 12, tzinfo=timezone.utc))
    promo = _discount(
        assigned_customer_id=None,
        start_date=datetime(2027, 6, 6, tzinfo=timezone.utc),
        end_date=datetime(2027, 7, 31, 23, 59, tzinfo=timezone.utc),
        discount_value="10",
    )
    result = _quote(
        _DB(promo), "TOURDIS01", SimpleNamespace(id=17, category_id=3, country_id=4),
        Decimal("1744.20"), customer_id=23, departure_date=date(2027, 6, 10),
    )
    assert result["automatic_amount"] == Decimal("0.00")
    assert result["manual_amount"] == Decimal("174.42")
    assert Decimal("1744.20") - result["total_amount"] == Decimal("1569.78")


def test_manual_code_rejects_wrong_tour(monkeypatch):
    _activate_automatic_offer(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _quote(
            _DB(_discount()), "TOURDIS01", SimpleNamespace(id=18, category_id=3, country_id=4),
            Decimal("1938.00"), customer_id=23,
        )
    assert "not valid for this tour" in exc.value.detail


@pytest.mark.parametrize(
    ("attribute", "value", "message"),
    [
        ("usage_limit", 0, "usage limit"),
        ("minimum_booking_amount", Decimal("2000.00"), "minimum booking amount"),
    ],
)
def test_manual_code_rejects_unmet_limits(monkeypatch, attribute, value, message):
    _activate_automatic_offer(monkeypatch)
    promo = _discount()
    setattr(promo, attribute, value)
    with pytest.raises(HTTPException) as exc:
        _quote(
            _DB(promo), "TOURDIS01", SimpleNamespace(id=17, category_id=3, country_id=4),
            Decimal("1938.00"), customer_id=23,
        )
    assert message in exc.value.detail


@pytest.mark.parametrize(
    ("departure_day", "expected_error"),
    [
        (date(2027, 6, 5), "not valid for this departure date yet"),
        (date(2027, 6, 6), None),
        (date(2027, 6, 10), None),
        (date(2027, 7, 31), None),
        (date(2027, 8, 1), "expired for this departure date"),
    ],
)
def test_manual_promo_uses_inclusive_departure_window_even_when_booked_early(
    monkeypatch, departure_day, expected_error,
):
    _activate_automatic_offer(monkeypatch)  # Booking clock is 8 December 2026.
    promo = _discount(
        assigned_customer_id=None,
        start_date=datetime(2027, 6, 6, tzinfo=timezone.utc),
        end_date=datetime(2027, 7, 31, 23, 59, tzinfo=timezone.utc),
        discount_value="10",
    )
    args = (_DB(promo), "TOURDIS01", SimpleNamespace(id=17, category_id=3, country_id=4), Decimal("1938.00"))
    if expected_error:
        with pytest.raises(HTTPException) as exc:
            _quote(*args, customer_id=24, departure_date=departure_day)
        assert expected_error in exc.value.detail
    else:
        result = _quote(*args, customer_id=24, departure_date=departure_day)
        assert result["automatic_amount"] == Decimal("775.20")
        assert result["manual_amount"] == Decimal("116.28")
        assert Decimal("1938.00") - result["total_amount"] == Decimal("1046.52")


def test_manual_promo_requires_verified_departure_and_rechecks_changed_date(monkeypatch):
    _activate_automatic_offer(monkeypatch)
    promo = _discount(
        assigned_customer_id=None,
        start_date=datetime(2027, 6, 6, tzinfo=timezone.utc),
        end_date=datetime(2027, 7, 31, 23, 59, tzinfo=timezone.utc),
        discount_value="10",
    )
    args = (_DB(promo), "TOURDIS01", SimpleNamespace(id=17, category_id=3, country_id=4), Decimal("1938.00"))
    assert _quote(*args, customer_id=24, departure_date=date(2027, 6, 10))["manual_amount"] == Decimal("116.28")
    with pytest.raises(HTTPException, match="Select an available tour departure date"):
        _quote(*args, customer_id=24, departure_date=None)
    with pytest.raises(HTTPException, match="not valid for this departure date yet"):
        _quote(*args, customer_id=24, departure_date=date(2027, 6, 5))


def test_public_offer_list_keeps_automatic_booking_window_and_uses_manual_departure(monkeypatch):
    class OfferQuery:
        def filter(self, *_conditions):
            return self

        def all(self):
            return [automatic, manual]

    class OfferDB:
        def query(self, _model):
            return OfferQuery()

    automatic = _discount(assigned_customer_id=None, discount_value="40")
    automatic.discount_code = None
    automatic.discount_name = "Today's Deal"
    automatic.start_date = datetime(2026, 12, 8, tzinfo=timezone.utc)
    automatic.end_date = datetime(2027, 5, 31, 23, 59, tzinfo=timezone.utc)
    automatic.show_on_website = True
    manual = _discount(
        assigned_customer_id=None,
        start_date=datetime(2027, 6, 6, tzinfo=timezone.utc),
        end_date=datetime(2027, 7, 31, 23, 59, tzinfo=timezone.utc),
        discount_value="10",
    )
    manual.discount_name = "June code"
    manual.show_on_website = True
    monkeypatch.setattr(discounts, "datetime", SimpleNamespace(now=lambda _tz: datetime(2026, 12, 9, tzinfo=timezone.utc)))
    monkeypatch.setattr(discounts, "_scope_conditions", lambda _tour: [True])
    tour = SimpleNamespace(id=17)

    assert [row["discount_code"] for row in discounts.list_public_offers(OfferDB(), tour)] == [None]
    assert [row["discount_code"] for row in discounts.list_public_offers(OfferDB(), tour, date(2027, 6, 5))] == [None]
    assert [row["discount_code"] for row in discounts.list_public_offers(OfferDB(), tour, date(2027, 6, 10))] == [None, "TOURDIS01"]

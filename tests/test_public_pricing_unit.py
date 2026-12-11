"""The public price ladder (tour page "Group Rate Highlights" and cart) must
show the storefront price -- supplier price + Tourvaa markup -- never the
supplier's own adult_price/child_price. Guards against a regression where
the tour page showed 100/95/90 while admin and checkout used 105/99.75/94.50."""
from types import SimpleNamespace

from app.routers.public import _active_discount_map, _advertised_discount_percent, _public_bookable_slots, _public_pricing_rows
from app.services.discounts import combined_discount_percent


def _slab(pax_from, pax_to, adult, child, store_adult, store_child):
    return SimpleNamespace(
        passenger_from=pax_from, passenger_to=pax_to, currency="USD",
        adult_price=adult, child_price=child,
        storefront_adult_price=store_adult, storefront_child_price=store_child,
    )


def test_multi_slab_ladder_uses_storefront_prices():
    rows = _public_pricing_rows([
        _slab(1, 1, 100, 80, 105, 84),
        _slab(2, 3, 95, 80, 99.75, 84),
        _slab(4, 6, 90, 75, 94.5, 78.75),
    ], [])
    assert [r["price_per_person"] for r in rows] == [105, 99.75, 94.5]
    assert [r["child_price_per_person"] for r in rows] == [84, 84, 78.75]


def test_single_slab_ladder_uses_storefront_price():
    rows = _public_pricing_rows([_slab(1, 10, 100, 80, 120, 96)], [])
    assert rows[0]["price_per_person"] == 120 and rows[0]["child_price_per_person"] == 96


def test_discount_applies_to_storefront_price():
    rows = _public_pricing_rows([_slab(1, 1, 100, 80, 105, 84), _slab(2, 3, 95, 80, 99.75, 84)], [], discount_percentage=10)
    assert rows[0]["original_price_per_person"] == 105 and rows[0]["price_per_person"] == 94.5


def test_supplier_discount_is_applied_before_tourvaa_discount():
    rows = _public_pricing_rows(
        [_slab(1, 4, 100, 0, 150, 0)],
        [],
        {"supplier_discount_percentage": 10, "tourvaa_discount_percentage": 20},
    )
    assert rows[0]["original_price_per_person"] == 135
    assert rows[0]["storefront_original_price_per_person"] == 150
    assert rows[0]["supplier_discounted_price_per_person"] == 135
    assert rows[0]["price_per_person"] == 108


def test_supplier_only_discount_changes_public_rows():
    rows = _public_pricing_rows(
        [_slab(1, 4, 100, 0, 150, 0)],
        [],
        {"supplier_discount_percentage": 10, "tourvaa_discount_percentage": None},
        discount_percentage=10,
    )
    assert rows[0]["price_per_person"] == 135


def test_stacked_discount_badge_uses_sequential_saving():
    assert combined_discount_percent(10, 15) == 23.5


def test_stacked_discount_badge_shows_the_tourvaa_offer():
    assert _advertised_discount_percent(10, 15) == 15
    assert _advertised_discount_percent(10, 40) == 40


def test_stacked_discount_price_rows_use_sequential_calculation():
    rows = _public_pricing_rows(
        [_slab(1, 1, 1140, 0, 1938, 0)],
        [],
        {"supplier_discount_percentage": 10, "tourvaa_discount_percentage": 40},
    )

    assert rows[0]["storefront_original_price_per_person"] == 1938
    assert rows[0]["supplier_discounted_price_per_person"] == 1744.2
    assert rows[0]["price_per_person"] == 1046.52


def test_public_prices_recalculate_from_base_using_current_markup(monkeypatch):
    from app.services import markup

    monkeypatch.setattr(markup, "storefront_price", lambda db, slab, amount: amount * 1.7)
    slab = _slab(1, 2, 100, 80, 54, 45)  # stale stored storefront values

    rows = _public_pricing_rows([slab], [], db=object())

    assert rows[0]["price_per_person"] == 170
    assert rows[0]["child_price_per_person"] == 136


def test_fixed_discount_does_not_fabricate_a_per_person_price_or_percentage():
    rows = _public_pricing_rows(
        [_slab(1, 2, 100, 80, 120, 96)],
        [],
        {"has_fixed_discount": True},
    )

    assert rows[0]["price_per_person"] == 120
    assert rows[0]["child_price_per_person"] == 96
    assert "discounted_price_per_person" not in rows[0]


def test_active_fixed_offer_is_flagged_without_a_percentage_equivalent(monkeypatch):
    from app.services import discounts

    fixed_offer = SimpleNamespace(discount_type="fixed", discount_value=100, discount_name="Fixed offer")
    monkeypatch.setattr(
        discounts,
        "find_active_discount_stack",
        lambda db, tour, effective_at=None: {"supplier": fixed_offer, "tourvaa": None},
    )

    result = _active_discount_map(object(), [SimpleNamespace(id=7, price_start_per_person=500)])

    assert result[7]["has_fixed_discount"] is True
    assert result[7]["discount_percentage"] is None
    assert result[7]["discounted_price_per_person"] is None


def test_public_departure_slots_use_total_calendar_capacity_not_per_booking_limit():
    departure = SimpleNamespace(available_seats=20, booked_seats=0)
    assert _public_bookable_slots(departure, max_group_size=6) == 20


def test_public_departure_slots_preserve_lower_remaining_capacity():
    departure = SimpleNamespace(available_seats=10, booked_seats=7)
    assert _public_bookable_slots(departure, max_group_size=6) == 3


def test_public_departure_slots_decrease_after_a_booking():
    departure = SimpleNamespace(available_seats=20, booked_seats=4)
    assert _public_bookable_slots(departure, max_group_size=6) == 16


def test_public_departure_slots_show_the_remainder_after_two_places_are_booked():
    departure = SimpleNamespace(available_seats=6, booked_seats=2)
    assert _public_bookable_slots(departure, max_group_size=6) == 4


def test_public_group_rate_rows_are_not_truncated_by_vehicle_group_size():
    pricing = [
        SimpleNamespace(passenger_from=1, passenger_to=2, storefront_adult_price=100, adult_price=100, storefront_child_price=80, child_price=80, currency="USD"),
        SimpleNamespace(passenger_from=3, passenger_to=8, storefront_adult_price=90, adult_price=90, storefront_child_price=70, child_price=70, currency="USD"),
        SimpleNamespace(passenger_from=9, passenger_to=12, storefront_adult_price=80, adult_price=80, storefront_child_price=60, child_price=60, currency="USD"),
    ]

    rows = _public_pricing_rows(pricing, [], max_group_size=6)

    assert [(row["persons_from"], row["persons_to"]) for row in rows] == [(1, 2), (3, 8), (9, 12)]

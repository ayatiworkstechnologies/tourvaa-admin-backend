from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main  # noqa: F401 - register all models for the in-memory database
from app.database import Base, get_db
from app.models.tours import TourDiscount
from app.services import tours as tours_service
from app.services.tours import _assert_no_discount_overlap, _discount_dates_overlap
from app.routers.tours import discounts_router


UTC = timezone.utc


class _DiscountQuery:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *_conditions):
        return self

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None


class _DiscountDb:
    def __init__(self, rows):
        self.rows = rows

    def query(self, *_models):
        return _DiscountQuery(self.rows)


def _discount(**overrides):
    values = {
        "id": 1,
        "discount_name": "Existing supplier offer",
        "discount_code": None,
        "changed_by": 2,
        "funded_by": "SUPPLIER",
        "status": "active",
        "start_date": datetime(2026, 10, 1, tzinfo=UTC),
        "end_date": datetime(2026, 10, 31, tzinfo=UTC),
        "discount_scope": "all_tours",
        "tour_id": None,
        "category_id": None,
        "country_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_discount_date_windows_are_inclusive_and_support_open_ended_dates():
    start = datetime(2026, 10, 1, tzinfo=UTC)
    end = datetime(2026, 10, 31, tzinfo=UTC)

    assert _discount_dates_overlap(start, end, end, datetime(2026, 11, 2, tzinfo=UTC))
    assert _discount_dates_overlap(None, end, datetime(2026, 9, 30, tzinfo=UTC), None)
    assert not _discount_dates_overlap(start, end, datetime(2026, 11, 1, tzinfo=UTC), None)


def test_same_source_overlapping_automatic_discount_is_rejected():
    with pytest.raises(HTTPException, match="overlaps an active discount") as error:
        _assert_no_discount_overlap(
            _DiscountDb([_discount()]),
            start_date=datetime(2026, 10, 15, tzinfo=UTC),
            end_date=datetime(2026, 11, 15, tzinfo=UTC),
            scope="all_tours",
            tour_id=None,
            category_id=None,
            country_id=None,
            funded_by="SUPPLIER",
        )

    assert error.value.status_code == 409


def test_manual_code_can_overlap_automatic_discount_but_not_another_manual_code():
    offer = _discount(funded_by="TOURVAA")
    window = dict(
        start_date=datetime(2026, 10, 15, tzinfo=UTC),
        end_date=datetime(2026, 11, 15, tzinfo=UTC),
        scope="all_tours",
        tour_id=None,
        category_id=None,
        country_id=None,
        funded_by="TOURVAA",
    )
    _assert_no_discount_overlap(_DiscountDb([offer]), discount_code="TOURDIS01", **window)
    _assert_no_discount_overlap(_DiscountDb([_discount(discount_code="TOURDIS01", funded_by="TOURVAA")]), **window)
    with pytest.raises(HTTPException, match="overlaps an active discount"):
        _assert_no_discount_overlap(
            _DiscountDb([_discount(discount_code="OTHER", funded_by="TOURVAA")]),
            discount_code="TOURDIS01",
            **window,
        )


def test_admin_promo_start_date_saves_and_reloads_while_automatic_offer_overlaps(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    monkeypatch.setattr(tours_service, "log_audit", lambda *args, **kwargs: None)
    try:
        db.add_all([
            TourDiscount(
                discount_name="Today's Deal", discount_code=None,
                discount_type="percentage", discount_value=40,
                discount_scope="all_tours", funded_by="TOURVAA", status="active",
                start_date=datetime(2026, 12, 8), end_date=datetime(2027, 5, 31, 23, 59),
            ),
            TourDiscount(
                discount_name="Manual code", discount_code="TOURDIS01",
                discount_type="percentage", discount_value=10,
                discount_scope="all_tours", funded_by="TOURVAA", status="active",
                start_date=datetime(2027, 6, 6), end_date=datetime(2027, 7, 31, 23, 59),
            ),
        ])
        db.commit()
        promo = db.query(TourDiscount).filter_by(discount_code="TOURDIS01").one()
        payload = {
            "discount_name": promo.discount_name,
            "discount_code": promo.discount_code,
            "discount_type": promo.discount_type,
            "discount_value": float(promo.discount_value),
            "discount_scope": promo.discount_scope,
            "start_date": "2026-12-08T00:00",
            "end_date": "2027-07-31T23:59",
            "status": "active",
        }
        api = FastAPI()
        api.include_router(discounts_router, prefix="/api")
        api.dependency_overrides[get_db] = lambda: db
        for route in discounts_router.routes:
            if route.path == "/discounts/{discount_id}" and "PUT" in route.methods:
                actor_dependency = next(dep.call for dep in route.dependant.dependencies if dep.name == "current_user")
                api.dependency_overrides[actor_dependency] = lambda: SimpleNamespace(id=1, user_type="ADMIN")
        with TestClient(api) as client:
            saved = client.put(f"/api/discounts/{promo.id}", json=payload)
        assert saved.status_code == 200, saved.text
        response = saved.json()["data"]
        assert response["start_date"] == "2026-12-08T00:00:00"
        assert response["end_date"] == "2027-07-31T23:59:00"
        db.expire_all()
        reloaded = next(row for row in tours_service.list_all_discounts(db) if row["discount_code"] == "TOURDIS01")
        assert reloaded["start_date"].isoformat() == response["start_date"]
        assert reloaded["end_date"].isoformat() == response["end_date"]
    finally:
        db.close()
        engine.dispose()


def test_cross_layer_discount_and_non_overlapping_discount_remain_valid():
    supplier_offer = _discount()
    for funded_by, start_date in [
        ("TOURVAA", datetime(2026, 10, 15, tzinfo=UTC)),
        ("SUPPLIER", datetime(2026, 11, 1, tzinfo=UTC)),
    ]:
        _assert_no_discount_overlap(
            _DiscountDb([supplier_offer]),
            start_date=start_date,
            end_date=datetime(2026, 11, 15, tzinfo=UTC),
            scope="all_tours",
            tour_id=None,
            category_id=None,
            country_id=None,
            funded_by=funded_by,
        )


def test_supplier_overlap_validation_ignores_other_tours():
    """A supplier's date validation is only for their current tour."""
    _assert_no_discount_overlap(
        _DiscountDb([_discount(tour_id=99, discount_scope="tour")]),
        start_date=datetime(2026, 10, 15, tzinfo=UTC),
        end_date=datetime(2026, 10, 20, tzinfo=UTC),
        scope="tour",
        tour_id=3,
        category_id=None,
        country_id=None,
        funded_by="SUPPLIER",
        exact_tour_only=True,
    )


def test_creator_overlap_validation_rejects_same_tour():
    with pytest.raises(HTTPException, match="overlaps the active discount"):
        _assert_no_discount_overlap(
            _DiscountDb([_discount(tour_id=3, discount_scope="tour")]),
            start_date=datetime(2026, 10, 15, tzinfo=UTC),
            end_date=datetime(2026, 10, 20, tzinfo=UTC),
            scope="tour",
            tour_id=3,
            category_id=None,
            country_id=None,
            funded_by="SUPPLIER",
            exact_tour_only=True,
            creator_user_id=2,
        )


def test_supplier_overlap_validation_ignores_admin_created_supplier_funded_discount():
    """Funding source is not the same thing as the user who created it."""
    _assert_no_discount_overlap(
        _DiscountDb([_discount(tour_id=3, discount_scope="tour", changed_by=1)]),
        start_date=datetime(2026, 10, 15, tzinfo=UTC),
        end_date=datetime(2026, 10, 20, tzinfo=UTC),
        scope="tour",
        tour_id=3,
        category_id=None,
        country_id=None,
        funded_by="SUPPLIER",
        exact_tour_only=True,
        creator_user_id=2,
    )

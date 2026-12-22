from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.affiliate_tracking import AffiliateCommissionRule
from app.models.cms import Tour, TourCategory, TourSubcategory, TourSubcategoryMap
from app.models.tours import TourDiscount
from app.models.website_cms import HomepageContentBlock
from app.services.cms import delete_tour_taxonomy


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    for model in (TourCategory, TourSubcategory, Tour, TourSubcategoryMap, TourDiscount,
                  AffiliateCommissionRule, HomepageContentBlock):
        model.__table__.create(engine)
    monkeypatch.setattr("app.services.cms.log_audit", lambda *args, **kwargs: None)
    with Session(engine) as session:
        session.add_all([
            TourCategory(id=1, category_name="Adventure", slug="adventure"),
            TourCategory(id=2, category_name="Scenic", slug="scenic"),
            TourSubcategory(id=1, category_id=1, subcategory_name="Hiking", slug="hiking"),
        ])
        session.commit()
        yield session
    engine.dispose()


def remove(db, item_id, *, subcategory=False, role="super-admin"):
    actor = SimpleNamespace(role=SimpleNamespace(slug=role), user_roles=[])
    delete_tour_taxonomy(db, item_id, actor, None, subcategory=subcategory)


def test_unused_items_can_be_removed(db):
    remove(db, 1, subcategory=True)
    remove(db, 1)
    assert db.get(TourSubcategory, 1) is None
    assert db.get(TourCategory, 1) is None
    assert db.get(TourCategory, 2) is not None


def test_rejects_regular_admin_and_missing_record(db):
    for item, role, status in [(2, "admin", 403), (900, "super-admin", 404)]:
        with pytest.raises(HTTPException) as error:
            remove(db, item, role=role)
        assert error.value.status_code == status
    assert db.get(TourCategory, 2) is not None


@pytest.mark.parametrize("case", ["subcategories", "tours", "supplier tours", "subcategory tours", "discounts", "affiliate commission rules", "popular CMS", "carousel CMS"])
def test_protects_dependencies(db, case):
    item_id, subcategory = 2, False
    key = case
    if case == "subcategories":
        item_id = 1
    elif case in {"tours", "supplier tours", "subcategory tours"}:
        db.add(Tour(id=1, category_id=2, supplier_id=7 if case == "supplier tours" else None, title="Existing tour", slug="existing-tour"))
        key = "tours"
        if case == "subcategory tours":
            db.add(TourSubcategoryMap(tour_id=1, subcategory_id=1))
            item_id, subcategory = 1, True
    elif case == "discounts":
        db.add(TourDiscount(category_id=2, discount_name="Offer", discount_type="percentage", discount_value=10))
    elif case == "affiliate commission rules":
        db.add(AffiliateCommissionRule(category_id=2))
    elif case == "popular CMS":
        db.add(HomepageContentBlock(key="popular_searches", data={"categories": [2]}))
        key = "Homepage CMS"
    else:
        db.add(HomepageContentBlock(key="home_extra_sections", data={"sections": [{"source": "subcategory", "subcategory": "hiking"}]}))
        item_id, subcategory = 1, True
        key = "Homepage CMS"
    db.commit()

    with pytest.raises(HTTPException) as error:
        remove(db, item_id, subcategory=subcategory)
    assert error.value.status_code == 409
    assert key in error.value.detail
    assert db.get(TourSubcategory if subcategory else TourCategory, item_id) is not None
    if key == "tours":
        assert db.get(Tour, 1).category_id == 2

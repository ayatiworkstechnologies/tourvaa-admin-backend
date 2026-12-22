import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session

from app.models.cms import City, Country, TourCategory
from app.models.website_cms import HomepageContentBlock
from app.schemas.website_cms import ContentBlockPayload
from app.services.website_cms import get_content_block, upsert_content_block


def test_popular_searches_saves_ordered_master_ids_and_preserves_empty_selections():
    engine = create_engine("sqlite://")
    for model in (Country, City, TourCategory, HomepageContentBlock):
        model.__table__.create(engine)

    key = "popular_searches"
    with Session(engine) as db:
        db.add_all([
            Country(id=1, country_name="Brazil", slug="brazil", country_code="BR"),
            Country(id=2, country_name="Japan", slug="japan", country_code="JP", status="inactive"),
            City(id=3, city_name="São Paulo", country_id=1, status="inactive"),
            TourCategory(id=4, category_name="Adventure", slug="adventure"),
        ])
        db.commit()
        assert get_content_block(db, key)["data"] == {}

        selected = {"countries": [2, 1], "cities": [3], "categories": [4]}
        upsert_content_block(db, key, ContentBlockPayload(data=selected, expected_version=0))
        assert db.query(HomepageContentBlock).one().data == selected
        published = get_content_block(db, key)["data"]["entries"]
        assert [item["id"] for item in published["countries"]] == [2, 1]
        assert published["countries"][0]["status"] == "inactive"
        assert published["cities"] == [{"id": 3, "name": "São Paulo", "country": "Brazil"}]
        assert published["categories"][0]["slug"] == "adventure"

        for countries in ([1, 1], [999], [True]):
            with pytest.raises(HTTPException) as error:
                upsert_content_block(db, key, ContentBlockPayload(data={**selected, "countries": countries}))
            assert error.value.status_code == 422

        db.execute(delete(TourCategory).where(TourCategory.id == 4))
        db.commit()
        assert get_content_block(db, key)["data"]["entries"]["categories"] == []
        empty = {"countries": [], "cities": [], "categories": []}
        upsert_content_block(db, key, ContentBlockPayload(data=empty, expected_version=1))
        assert get_content_block(db, key)["data"]["entries"] == empty
        with pytest.raises(HTTPException) as stale:
            upsert_content_block(db, key, ContentBlockPayload(data=empty, expected_version=1))
        assert stale.value.status_code == 409
        assert db.get(Country, 2).status == "inactive"
        assert db.get(City, 3).status == "inactive"

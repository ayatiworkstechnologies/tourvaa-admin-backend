"""CMS country selection preserves inactive master records."""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models.cms import Country
from app.schemas.website_cms import PopularDestinationPayload
from app.services.cms import list_countries
from app.services.website_cms import create_destination, list_destinations, update_destination


def test_cms_destination_can_save_and_reload_inactive_country():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Country(id=1, country_name="Canada", country_code="CA", slug="canada", status="active"),
            Country(id=2, country_name="Albania", country_code="AL", slug="albania", status="inactive"),
        ])
        db.commit()
        countries = list_countries(db, 1, 1000)
        assert {row["id"] for row in countries["items"]} == {1, 2}

        created = create_destination(db, PopularDestinationPayload(country_id=2, title="Albania"))
        updated = update_destination(db, created["id"], PopularDestinationPayload(country_id=2, title="Albania", rating=4))
        assert updated["country_id"] == 2
        assert list_destinations(db, 1, 1000)["items"][0]["country_id"] == 2
        assert list_destinations(db, 1, 1000, active_only=True)["items"][0]["country_id"] == 2
        assert db.get(Country, 2).status == "inactive"
    engine.dispose()

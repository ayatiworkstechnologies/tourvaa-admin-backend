import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.website_cms import HomepageContentBlock
from app.schemas.website_cms import ContentBlockPayload
from app.services import website_cms


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    HomepageContentBlock.__table__.create(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.mark.parametrize(("key", "original", "revised"), [
    ("help_centre_page_hero", {"title": "Help Centre", "subtitle": "Find help"},
     {"title": "Customer Support", "subtitle": "Find booking help"}),
    ("help_centre_page_sections",
     {"items": [{"title": "First", "body": "One"}, {"title": "Second", "body": "Two"}]},
     {"items": [{"title": "Second", "body": "Two"}, {"title": "First", "body": "One"}]}),
])
def test_only_published_version_is_public(db, key, original, revised):
    def write(version, data=None, publish=False):
        payload = ContentBlockPayload(data=data or {}, expected_version=version)
        return website_cms.write_help_centre_draft(db, key, payload, publish=publish)

    assert write(0, original)["version"] == 1
    assert website_cms.get_help_centre_draft(db, key)["data"] == original
    assert website_cms.get_content_block(db, key)["data"] == {}
    assert write(1, publish=True)["version"] == 2

    assert write(2, revised)["version"] == 3
    assert website_cms.get_content_block(db, key)["data"] == original
    assert website_cms.get_help_centre_draft(db, key)["data"] == revised
    with pytest.raises(HTTPException) as exc:
        write(2, publish=True)
    assert exc.value.status_code == 409

    with pytest.raises(HTTPException) as exc:
        website_cms.upsert_content_block(db, key, ContentBlockPayload(data=revised))
    assert exc.value.status_code == 404
    write(3, publish=True)
    assert website_cms.get_content_block(db, key)["data"] == revised


def test_help_centre_rejects_invalid_section_data(db):
    payload = ContentBlockPayload(data={"items": [{"title": "Title", "body": 9}]}, expected_version=0)
    with pytest.raises(HTTPException) as exc:
        website_cms.write_help_centre_draft(db, "help_centre_page_sections", payload)
    assert exc.value.status_code == 422


def test_help_centre_draft_and_publish_endpoints_require_authentication():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.database import get_db
    from app.routers.website_cms import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: None
    url = "/cms/content-blocks/help_centre_page_hero"
    with TestClient(app) as client:
        assert client.get(f"{url}/draft").status_code in (401, 403)
        assert client.put(f"{url}/draft", json={"expected_version": 0}).status_code in (401, 403)
        assert client.post(f"{url}/publish", json={"expected_version": 0}).status_code in (401, 403)

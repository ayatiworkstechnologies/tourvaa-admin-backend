import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.config import get_private_docs_root, settings
from app.middleware.api_cache import ApiNoStoreMiddleware
from app.middleware.csrf import CsrfMiddleware
from app.routers import social_auth


def test_private_storage_is_disjoint_from_public_mount(tmp_path, monkeypatch):
    public = tmp_path / "storage"
    monkeypatch.setattr(settings, "STORAGE_ROOT", str(public))
    for private in (tmp_path, public, public / "private", tmp_path / "docs" / ".." / "storage"):
        monkeypatch.setattr(settings, "PRIVATE_DOCS_ROOT", str(private))
        with pytest.raises(ValueError, match="non-overlapping"):
            get_private_docs_root()
    monkeypatch.setattr(settings, "PRIVATE_DOCS_ROOT", str(tmp_path / "private"))
    assert get_private_docs_root() == (tmp_path / "private").resolve()


def test_response_policy_includes_csrf_rejections_and_public_assets():
    app = FastAPI()
    app.add_middleware(CsrfMiddleware)
    app.add_middleware(ApiNoStoreMiddleware)

    @app.get("/storage/example")
    def asset():
        return {"example": True}

    with TestClient(app) as client:
        client.cookies.set("tourvaa_access", "synthetic")
        denied = client.post("/api/example")
        assert denied.status_code == 403
        assert "no-store" in denied.headers["cache-control"]
        assert denied.headers["referrer-policy"] == "no-referrer"
        assert denied.headers["x-content-type-options"] == "nosniff"
        asset_response = client.get("/storage/example")
        assert asset_response.headers["content-security-policy"].startswith("sandbox;")
        assert asset_response.headers["x-content-type-options"] == "nosniff"
        assert "cache-control" not in asset_response.headers


def test_apple_sign_in_verifies_provider_token_locally(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True)
    key["kid"] = "test-key"
    claims = {
        "iss": "https://appleid.apple.com", "aud": "test-client", "sub": "demo",
        "exp": int(time.time()) + 300, "email": "demo@example.test", "email_verified": "true",
    }
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.return_value = httpx.Response(200, json={"keys": [key]})
    monkeypatch.setattr(social_auth.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(social_auth, "decrypt_secret", lambda value: value)
    monkeypatch.setattr(social_auth, "_apple_client_secret", lambda *_: "synthetic")

    def sign_in(**overrides):
        token = jwt.encode({**claims, **overrides}, private, algorithm="RS256", headers={"kid": key["kid"]})
        client.post.return_value = httpx.Response(200, json={"id_token": token})
        return asyncio.run(social_auth._apple_identity(SimpleNamespace(api_key="test-client"), "code", "/callback"))

    assert sign_in()["email"] == claims["email"]
    for override in ({"aud": "other"}, {"iss": "different"}, {"exp": 1}, {"email_verified": False}):
        with pytest.raises(HTTPException) as exc:
            sign_in(**override)
        assert exc.value.status_code == (403 if "email_verified" in override else 401)

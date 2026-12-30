"""
Shared test configuration and fixtures for Tourvaa backend module tests.
All tests hit the live server at http://127.0.0.1:8000/api
Write/destructive tests require TOURVAA_WRITE_TESTS=1
"""
import os
import uuid
import time
import pytest
import requests

def _configured_admin_password() -> str:
    """Resolve the super-admin password the test suite should authenticate with.

    Precedence: TOURVAA_TEST_ADMIN_PASSWORD -> SUPER_ADMIN_PASSWORD (process env)
    -> the app's own configured value from .env -> last-resort default.

    Reading the app settings matters: SUPER_ADMIN_PASSWORD lives in .env, which
    is NOT loaded into the pytest process's environment. Without this fallback the
    suite silently fell back to the hardcoded "Admin@123" default while the real
    super-admin used a different password - every admin login then 401'd, the
    failed-attempt counter climbed to LOGIN_MAX_FAILED_ATTEMPTS, and the account
    locked itself out (HTTP 423) for the whole run.
    """
    for name in ("TOURVAA_TEST_ADMIN_PASSWORD", "SUPER_ADMIN_PASSWORD"):
        value = os.environ.get(name)
        if value:
            return value
    try:
        from app.config import settings
        if settings.SUPER_ADMIN_PASSWORD:
            return settings.SUPER_ADMIN_PASSWORD
    except Exception:  # pragma: no cover - app not importable, fall through
        pass
    return "Admin@123"



BASE_URL = os.environ.get("TOURVAA_TEST_BASE_URL", "http://127.0.0.1:8000/api").rstrip("/")
ADMIN_EMAIL = os.environ.get("TOURVAA_TEST_ADMIN_EMAIL", os.environ.get("SUPER_ADMIN_EMAIL", "admin@tourvaa.com"))
ADMIN_PASSWORD = _configured_admin_password()

WRITE_TESTS = os.environ.get("TOURVAA_WRITE_TESTS", "0") == "1"


def skip_if_readonly(reason="write test - set TOURVAA_WRITE_TESTS=1 to run"):
    return pytest.mark.skipif(not WRITE_TESTS, reason=reason)


def unique(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def unique_email(prefix: str = "qa") -> str:
    """Return a collision-free, validation-safe address for test accounts.

    Registration correctly rejects reserved placeholder domains such as
    example.com. Keep valid account fixtures on a Tourvaa-owned test
    subdomain so policy tests exercise their intended rule instead.
    """
    return f"{unique(prefix)}@qa.tourvaa.com"


def unique_phone(country_code: str = "+91") -> str:
    """A syntactically valid, collision-free phone number for test fixtures."""
    # Indian national numbers are 10 digits and begin with 6-9. Several HTTP
    # registration tests strip the +91 prefix before submitting this value.
    if country_code == "+91":
        digits = "9" + str(uuid.uuid4().int)[:9]
    else:
        digits = str(uuid.uuid4().int)[:10]
    return f"{country_code}{digits}"


def get_admin_token() -> str:
    resp = login_with_retry(ADMIN_EMAIL, ADMIN_PASSWORD)
    assert resp.status_code == 200, f"Login failed: {resp.text}"
    data = resp.json()
    token = data.get("data", {}).get("access_token") or data.get("access_token")
    assert token, f"No token in response: {data}"
    return token


def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def login_with_retry(email: str, password: str, attempts: int = 12, backoff: float = 6.0, *, session=None):
    """POST /auth/login, retrying past transient 429s.

    /auth/login is IP-rate-limited (10 calls/60s). Full-suite runs make far more
    than 10 login calls well within a minute, so any fixture that logs in as a
    freshly-registered role user can get legitimately rate-limited even though
    the login itself would otherwise succeed. This is not a bug to test around
    with a looser assertion (that would mask a real 401/403) - it's a timing
    issue, so retry with backoff instead.

    Defaults (12 attempts x 6s = up to 72s) match what get_admin_token() already
    needed in practice - other role logins (e.g. test_37_agent_portal.py's
    agent_ctx fixture) hit the exact same shared-IP rate-limit bucket during a
    full-suite run and need the same headroom, not just the admin login path.
    """
    client = session if session is not None else requests
    payload = {"email": email, "password": password}
    if session is not None:
        payload["client_type"] = "web-cookie"
    last = None
    for _ in range(attempts):
        resp = client.post(f"{BASE_URL}/auth/login", json=payload, timeout=10)
        if resp.status_code != 429:
            return resp
        last = resp
        time.sleep(backoff)
    return last


# Disposable account used ONLY to exercise the wrong-password branch of
# POST /auth/login. Fixed email (not a unique() one) so repeated full-suite runs
# refresh the same row instead of piling up new users.
NEGATIVE_LOGIN_EMAIL = "pytest.wrongpassword@tourvaa.test"
NEGATIVE_LOGIN_PASSWORD = "CorrectHorse9!"


def ensure_negative_login_account() -> str:
    """Create/refresh a disposable account for bad-password login tests.

    Why this exists: the account lockout policy (LOGIN_MAX_FAILED_ATTEMPTS,
    default 5) is enforced per *user row*, so any test that deliberately posts a
    bad password MUST NOT aim at the shared super-admin account. Doing so
    increments the real admin's failed_login_attempts; once it reaches the
    threshold the admin is locked for LOGIN_LOCKOUT_MINUTES and every
    session-scoped fixture that logs in as the admin (token/headers, and with
    them the whole downstream suite - supplier/agent portals, reports, dashboard,
    reviews) dies at fixture setup with HTTP 423. The suite poisons itself and
    every later run stays broken until the lock expires.

    This account is refreshed (password re-set, lockout counters cleared) on
    every call, so it can absorb an arbitrary number of bad-password attempts
    without affecting any other test.

    Uses a customer-role account: login_user() checks the password BEFORE the
    email-verification gate, so a bad password still returns 401 without the
    account needing to be verified or approved.
    """
    import app.main  # noqa: F401 - ensures every model is registered before mapper configuration
    from app.utils.money import utcnow
    from app.database import SessionLocal
    from app.models.users import User, UserRole
    from app.models.roles import Role
    from app.models.customers import Customer
    from app.auth.security import hash_password

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == NEGATIVE_LOGIN_EMAIL).first()
        if user is None:
            role = db.query(Role).filter(Role.slug == "customer", Role.is_active == True).first()
            assert role, "Role 'customer' is not seeded"
            user = User(
                name="Pytest Wrong Password",
                email=NEGATIVE_LOGIN_EMAIL,
                phone="+919000000001",
                country_code="+91",
                mobile_number="+919000000001",
                password=hash_password(NEGATIVE_LOGIN_PASSWORD),
                role_id=role.id,
                user_type="CUSTOMER",
                is_active=True,
                approval_status="NOT_REQUIRED",
                email_verified=True,
                email_verified_at=utcnow(),
                account_status="ACTIVE",
            )
            db.add(user)
            db.flush()
            db.add(UserRole(user_id=user.id, role_id=role.id))
            db.add(Customer(user_id=user.id, first_name="Pytest", last_name="WrongPassword",
                            full_name="Pytest Wrong Password", email=NEGATIVE_LOGIN_EMAIL,
                            phone="+919000000001", status="active", email_verified=True))
        # Always reset: known password, no lingering lockout from a prior run.
        user.password = hash_password(NEGATIVE_LOGIN_PASSWORD)
        user.failed_login_attempts = 0
        user.locked_until = None
        user.is_active = True
        db.commit()
        return NEGATIVE_LOGIN_EMAIL
    finally:
        db.close()


def create_active_account(role_slug: str, user_type: str, name: str, email: str, phone: str, password: str):
    """Create an already-ACTIVE user (+ profile row) directly in the DB.

    Real self-registration (`register_unified_user`) requires clicking a
    one-way-hashed email verification link before a password can even be set -
    the raw token only ever exists in the outgoing email, so a black-box HTTP
    test can't drive that flow end-to-end. This bypasses registration entirely
    for FIXTURE SETUP only; the actual behavior under test (login, portal
    endpoints, approval endpoints, etc.) still goes through real HTTP against
    BASE_URL exactly as before.
    """
    import app.main  # noqa: F401 - ensures every model is registered before mapper configuration
    from app.utils.money import utcnow
    from app.database import SessionLocal
    from app.models.users import User, UserRole
    from app.models.roles import Role
    from app.models.customers import Customer
    from app.models.suppliers import Supplier
    from app.models.agents import Agent
    from app.models.affiliates import Affiliate
    from app.auth.security import hash_password

    db = SessionLocal()
    try:
        role = db.query(Role).filter(Role.slug == role_slug, Role.is_active == True).first()
        assert role, f"Role {role_slug!r} is not seeded"
        user = User(
            name=name, email=email, phone=phone, country_code="+91", mobile_number=phone,
            # hash_password() (not hash_password_plain()) matches every other
            # test in this suite, which POSTs the raw password directly to
            # /auth/login - same convention as the seeded super-admin account.
            password=hash_password(password), role_id=role.id, user_type=user_type,
            is_active=True, approval_status="NOT_REQUIRED",
            email_verified=True, email_verified_at=utcnow(), account_status="ACTIVE",
        )
        db.add(user)
        db.flush()
        db.add(UserRole(user_id=user.id, role_id=role.id))
        if role_slug == "customer":
            db.add(Customer(user_id=user.id, first_name=name, last_name="", full_name=name, email=email, phone=phone, status="active", email_verified=True))
        elif role_slug == "supplier":
            # Left un-approved on purpose - test_36 exercises the real
            # POST /suppliers/{id}/approve endpoint against this fixture.
            db.add(Supplier(user_id=user.id, supplier_name=name, status="inactive", approval_status="pending"))
        elif role_slug == "agent-reseller":
            db.add(Agent(user_id=user.id, agent_name=name, status="active", approval_status="NOT_REQUIRED"))
        elif role_slug == "affiliate":
            # Left un-approved on purpose, mirroring the supplier fixture -
            # tests that need an approved+active affiliate call the real
            # POST /affiliates/{id}/approve endpoint themselves.
            db.add(Affiliate(user_id=user.id, name=name, email=email, phone=phone, status="inactive", approval_status="pending", commission_percentage=10))
        db.commit()
        db.refresh(user)
        return user
    finally:
        db.close()


@pytest.fixture
def pending_supplier():
    """Give each write test its own verified account awaiting approval."""
    if not WRITE_TESTS:
        pytest.skip("Supplier account setup requires TOURVAA_WRITE_TESTS=1")
    email = unique_email("supplier")
    password = "SupplierTest@123"
    user = create_active_account("supplier", "SUPPLIER", unique("Supplier"), email, unique_phone(), password)

    from app.database import SessionLocal
    from app.models.suppliers import Supplier

    with SessionLocal() as db:
        supplier_id = db.query(Supplier.id).filter(Supplier.user_id == user.id).scalar()
    assert supplier_id
    return supplier_id, email, password


@pytest.fixture(scope="session")
def token():
    return get_admin_token()


@pytest.fixture(scope="session")
def headers(token):
    return auth_headers(token)


@pytest.fixture(scope="session")
def first_tour_id(headers):
    resp = requests.get(f"{BASE_URL}/tours", headers=headers, timeout=10)
    if resp.status_code == 200:
        body = resp.json()
        items = body if isinstance(body, list) else body.get("data", body.get("items", []))
        if items:
            return items[0].get("id") or items[0].get("tour_id")
    return 1


@pytest.fixture(scope="session")
def first_country_id(headers):
    resp = requests.get(f"{BASE_URL}/countries", headers=headers, timeout=10)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    items = body if isinstance(body, list) else body.get("items", body.get("data", []))
    assert items, "Expected seeded countries"
    return items[0]["id"]


@pytest.fixture(scope="session")
def first_booking_id(headers):
    resp = requests.get(f"{BASE_URL}/bookings", headers=headers, timeout=10)
    if resp.status_code == 200:
        items = resp.json().get("items", [])
        if items:
            return items[0]["id"]
    return None


@pytest.fixture(scope="session")
def first_category_id(headers):
    resp = requests.get(f"{BASE_URL}/tour-categories", headers=headers, timeout=10)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    items = body if isinstance(body, list) else body.get("items", body.get("data", []))
    assert items, "Expected seeded tour-categories"
    return items[0]["id"]

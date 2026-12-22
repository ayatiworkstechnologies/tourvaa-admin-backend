import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.auth.permissions import get_current_user
from app.database import Base, get_db
from app.middleware.error_handlers import register_error_handlers
from app.models.affiliates import Affiliate
from app.models.affiliate_tracking import AffiliateConversion, AffiliateLink
from app.models.agent_ledger import AgentLedger, AgentPayout
from app.models.agents import Agent
from app.models.audit import AuditLog
from app.models.bookings import Booking
from app.models.cms import Tour
from app.models.customers import Customer
from app.models.messaging import BookingConversation, Conversation, Message
from app.models.payments import Payment
from app.models.permissions import Permission, RolePermission
from app.models.roles import Role
from app.models.suppliers import Supplier
from app.models.users import User
from app.routers.users import router
from app.services.users import delete_user


@pytest.fixture
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def add(db, row):
    db.add(row)
    db.flush()
    return row


def user(db, suffix="target", **values):
    return add(db, User(name=suffix, email=f"{suffix}@example.invalid", **values))


def assert_conflict(db, target, dependency, message):
    ids = target.id, dependency.id
    db.commit()
    with pytest.raises(HTTPException) as error:
        delete_user(db, ids[0])
    assert error.value.status_code == 409
    assert message in error.value.detail
    assert db.get(User, ids[0]) is not None
    assert db.get(type(dependency), ids[1]) is not None


@pytest.mark.parametrize("with_payment", [False, True])
def test_customer_booking_and_payment_protection(db, with_payment):
    target = user(db)
    customer = add(db, Customer(user_id=target.id, full_name="Fixture customer", email=target.email))
    booking = add(db, Booking(customer_id=None if with_payment else customer.id))
    dependency = add(db, Payment(booking_id=booking.id, customer_id=customer.id)) if with_payment else booking
    assert_conflict(db, target, dependency, "Customers with booking or payment history cannot be deleted. Block the account instead.")


@pytest.mark.parametrize("history", ["booking", "ledger", "payout"])
def test_agent_history_is_protected(db, history):
    target = user(db, user_type="AGENT")
    agent = add(db, Agent(user_id=target.id, agent_name="Fixture"))
    if history == "booking":
        dependency = add(db, Booking(agent_id=agent.id))
    elif history == "ledger":
        booking = add(db, Booking())
        dependency = add(db, AgentLedger(agent_id=agent.id, booking_id=booking.id))
    else:
        dependency = add(db, AgentPayout(agent_id=agent.id))
    assert_conflict(db, target, dependency, "Agent account has linked")
    assert db.get(Agent, agent.id).user_id == target.id


@pytest.mark.parametrize("has_tour", [False, True])
def test_supplier_tours_and_bookings_are_protected(db, has_tour):
    target = user(db)
    supplier = add(db, Supplier(user_id=target.id, supplier_name="Fixture"))
    dependency = add(db, Tour(title="Fixture tour", slug="fixture-tour", supplier_id=supplier.id)) if has_tour else add(db, Booking(supplier_id=supplier.id))
    assert_conflict(db, target, dependency, "Supplier account has linked")


def test_affiliate_referral_and_commission_history_is_protected(db):
    target = user(db)
    affiliate = add(db, Affiliate(user_id=target.id, name="Fixture", email=target.email))
    link = add(db, AffiliateLink(affiliate_id=affiliate.id, ref_code="fixture"))
    booking = add(db, Booking())
    conversion = add(db, AffiliateConversion(affiliate_id=affiliate.id, link_id=link.id, booking_id=booking.id))
    assert_conflict(db, target, conversion, "Affiliate account has linked")
    assert db.get(AffiliateLink, link.id) is not None


@pytest.mark.parametrize("booking_thread", [False, True])
def test_conversation_restriction_returns_conflict(db, booking_thread):
    target = user(db)
    if booking_thread:
        supplier = user(db, "supplier")
        booking = add(db, Booking())
        thread = add(db, BookingConversation(booking_id=booking.id, initiator_user_id=target.id, supplier_user_id=supplier.id, initiator_role="agent"))
    else:
        thread = add(db, Conversation(participant_user_id=target.id, participant_type="agent"))
    assert_conflict(db, target, thread, "linked conversations")


def test_unhandled_foreign_key_conflict_rolls_back_prior_changes_and_audit(db):
    target = user(db)
    other = user(db, "other", admin_verified_by=target.id)
    thread = add(db, Conversation(participant_user_id=other.id, participant_type="agent"))
    message = add(db, Message(conversation_id=thread.id, sender_user_id=target.id, sender_role="admin", body="Fixture"))
    assert_conflict(db, target, message, "linked records that must be retained")
    assert other.admin_verified_by == target.id
    assert db.query(AuditLog.id).filter_by(action="delete_user").count() == 0


def test_unexpected_transaction_failure_rolls_back_and_propagates(db, monkeypatch):
    target = user(db)
    other = user(db, "other", admin_verified_by=target.id)
    db.commit()

    def fail():
        db.flush()
        raise RuntimeError("Fixture transaction failure")

    monkeypatch.setattr(db, "commit", fail)
    with pytest.raises(RuntimeError, match="Fixture transaction failure"):
        delete_user(db, target.id)
    assert other.admin_verified_by == target.id
    assert db.get(User, target.id) is not None
    assert db.query(AuditLog.id).filter_by(action="delete_user").count() == 0


def test_self_delete_and_last_super_admin_are_still_protected(db):
    role = add(db, Role(name="Super Admin", slug="super-admin"))
    target = user(db, role_id=role.id)
    db.commit()
    for actor, message in ((target, "cannot delete themselves"), (None, "last active super admin")):
        with pytest.raises(HTTPException, match=message) as error:
            delete_user(db, target.id, actor=actor)
        assert error.value.status_code == 400


def test_delete_api_permission_success_conflict_and_not_found(db):
    target = user(db, user_type="AGENT")  # Incomplete profile is eligible.
    blocked = user(db, "protected")
    add(db, Conversation(participant_user_id=blocked.id, participant_type="agent"))
    role = add(db, Role(name="Admin", slug="admin"))
    permission = add(db, Permission(name="Delete users", slug="delete-users", module="users"))
    add(db, RolePermission(role_id=role.id, permission_id=permission.id))
    authorized = user(db, "admin", role_id=role.id)
    actor = user(db, "unprivileged")
    target_id, blocked_id = target.id, blocked.id
    db.commit()
    app = FastAPI()
    app.include_router(router, prefix="/api")
    register_error_handlers(app)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: actor
    with TestClient(app) as client:
        assert client.delete(f"/api/users/{target_id}").status_code == 403
        actor = authorized
        assert client.delete("/api/users/invalid").status_code == 422
        conflict = client.delete(f"/api/users/{blocked_id}")
        assert conflict.status_code == 409
        assert "linked conversations" in conflict.json()["message"]
        response = client.delete(f"/api/users/{target_id}")
        assert response.status_code == 200
        assert response.json() == {"status": "success", "message": "User deleted successfully"}
        assert client.delete(f"/api/users/{target_id}").status_code == 404
    assert db.query(AuditLog.id).filter_by(action="delete_user", entity_id=target_id).count() == 1

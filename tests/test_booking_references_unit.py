from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.models.agents import Agent
from app.models.bookings import Booking, BookingReferenceSequence
from app.models.customers import Customer
from app.schemas.bookings import BookingCreate
from app.services import bookings
from app.services.booking_references import allocate_booking_reference, renumber_legacy_bookings


CREATED = datetime(2027, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def engine(tmp_path):
    database = create_engine(f"sqlite:///{tmp_path / 'bookings.db'}")
    Base.metadata.create_all(database)
    yield database
    database.dispose()


def test_create_booking_uses_source_and_utc_creation_year(engine, monkeypatch):
    monkeypatch.setattr(bookings, "utcnow", lambda: CREATED)
    with Session(engine) as db:
        customer = Customer(full_name="Test Traveller", email="traveller@example.test")
        agent = Agent(agent_name="Reference Test Agency", status="active", approval_status="approved")
        db.add_all([customer, agent])
        db.commit()
        for source, prefix in (("agent", "TVAA"), ("customer", "TVAC"), ("admin", "TVAC")):
            for sequence in (1101, 1102):
                booking = bookings.create_booking(db, BookingCreate(
                    booking_source=source,
                    agent_id=agent.id if source == "agent" else None,
                    customer_id=customer.id if source != "agent" else None,
                    tour_date="2029-06-01",
                    agreed_terms=True,
                    travellers=[{
                        "traveller_type": "adult",
                        "full_name": "Test Traveller",
                        "age": 30,
                        "is_primary_contact": True,
                    }],
                ))
                expected = f"{prefix}-{sequence}-27" if source != "admin" else f"TVAC-{booking['id']}"
                stored = db.get(Booking, booking["id"])
                assert booking["booking_code"] == stored.booking_code == expected
                if source != "admin":
                    assert stored.created_at.replace(tzinfo=timezone.utc) == CREATED


def test_existing_codes_rollback_cancellation_and_year_reset(engine):
    with Session(engine) as db:
        db.add_all([
            Booking(booking_code="TVAC-6"),
            Booking(booking_code="TVAC-1101-27", booking_status="cancelled"),
        ])
        db.commit()
        assert allocate_booking_reference(db, "customer", CREATED) == "TVAC-1102-27"
        db.rollback()
        reference = allocate_booking_reference(db, "customer", CREATED)
        assert reference == "TVAC-1102-27"
        db.add(Booking(booking_code=reference, booking_status="cancelled"))
        db.commit()
        assert allocate_booking_reference(db, "customer", CREATED) == "TVAC-1103-27"
        assert allocate_booking_reference(db, "customer", CREATED.replace(year=2028)) == "TVAC-1101-28"
        offset = timezone(timedelta(hours=13))
        assert allocate_booking_reference(db, "agent", datetime(2027, 1, 1, tzinfo=offset)) == "TVAA-1101-26"
        assert db.scalar(select(Booking.booking_code).where(Booking.booking_code == "TVAC-6")) == "TVAC-6"


def test_admin_search_and_id_lookup_preserve_both_formats(engine):
    with Session(engine) as db:
        legacy = Booking(booking_code="TVAC-6", booking_status="confirmed")
        current = Booking(booking_code="TVAC-1101-27", booking_status="confirmed")
        db.add_all([legacy, current])
        db.commit()
        for booking in (legacy, current):
            matches = bookings.get_bookings(db, search=booking.booking_code)["items"]
            assert [item["id"] for item in matches] == [booking.id]
            detail = bookings.get_booking_detail(db, booking.id)
            assert detail["booking_code"] == booking.booking_code


def test_legacy_renumbering_is_atomic_scoped_and_searchable(engine):
    from app.models.payments import Payment
    from app.services.payments import get_payments

    with Session(engine) as db:
        for i, source in enumerate(["customer", "agent", "agent", "customer", "admin"], 1):
            prefix = "TVAA" if source == "agent" else "TVAC"
            db.add(Booking(id=i, booking_code=f"{prefix}-{i}", booking_source=source,
                           created_at=CREATED, booking_status="confirmed"))
        db.flush()
        db.add(Payment(booking_id=1))
        db.commit()
        expected = {"TVAC-1": "TVAC-1101-27", "TVAA-2": "TVAA-1101-27",
                    "TVAA-3": "TVAA-1102-27", "TVAC-4": "TVAC-1102-27"}
        ids = [5, 4, 3, 2, 1]
        assert renumber_legacy_bookings(db, ids) == expected
        db.rollback()
        assert db.get(Booking, 3).booking_code == "TVAA-3"
        assert renumber_legacy_bookings(db, ids) == expected
        db.commit()
        assert renumber_legacy_bookings(db, ids) == {}
        assert db.get(Booking, 5).booking_code == "TVAC-5"
        for old, new in expected.items():
            for term in (old.lower(), new):
                assert [r["booking_code"] for r in bookings.get_bookings(db, search=term)["items"]] == [new]
        assert get_payments(db, search="TVAC-1")["total"] == 1
        assert get_payments(db, search="TVAA-3")["total"] == 0
        assert allocate_booking_reference(db, "agent", CREATED) == "TVAA-1103-27"


def test_sequence_grows_past_four_digits(engine):
    with Session(engine) as db:
        db.add(BookingReferenceSequence(prefix="TVAA", year=2027, last_sequence=9999))
        db.commit()
        assert allocate_booking_reference(db, "agent", CREATED) == "TVAA-10000-27"


def test_concurrent_first_allocations(engine):
    workers = 6
    barrier = Barrier(workers)

    def create(_):
        with Session(engine) as db:
            barrier.wait(timeout=5)
            reference = allocate_booking_reference(db, "customer", CREATED)
            db.add(Booking(booking_code=reference))
            db.commit()
            return reference

    with ThreadPoolExecutor(max_workers=workers) as pool:
        actual = list(pool.map(create, range(workers)))
    assert sorted(actual) == [f"TVAC-{sequence}-27" for sequence in range(1101, 1101 + workers)]

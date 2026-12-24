from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models.bookings import Booking, BookingReferenceSequence
from app.utils.money import as_aware_utc


BOOKING_REFERENCE_PREFIXES = {"agent": "TVAA", "customer": "TVAC"}
FIRST_SEQUENCE = 1101


def allocate_booking_reference(db: Session, source: str, created_at: datetime) -> str:
    """Allocate within the booking transaction, holding the counter lock until commit."""
    prefix = BOOKING_REFERENCE_PREFIXES[source]
    year = as_aware_utc(created_at).astimezone(timezone.utc).year
    table = BookingReferenceSequence.__table__
    values = {"prefix": prefix, "year": year, "last_sequence": FIRST_SEQUENCE - 1}
    dialect = db.get_bind().dialect.name
    if dialect in {"mysql", "mariadb"}:
        insert = mysql_insert(table).values(**values)
        ensure_counter = insert.on_duplicate_key_update(last_sequence=table.c.last_sequence)
    else:
        insert = {"sqlite": sqlite_insert, "postgresql": postgresql_insert}[dialect]
        ensure_counter = insert(table).values(**values).on_conflict_do_nothing(
            index_elements=[table.c.prefix, table.c.year],
        )
    db.execute(ensure_counter)

    counter = (table.c.prefix == prefix, table.c.year == year)
    sequence = db.execute(
        select(table.c.last_sequence).where(*counter).with_for_update(),
    ).scalar_one()
    while True:
        sequence += 1
        reference = f"{prefix}-{sequence:04d}-{year % 100:02d}"
        # Existing rows may already carry the new format, regardless of source.
        if db.scalar(select(Booking.id).where(Booking.booking_code == reference)) is None:
            break

    db.execute(update(table).where(*counter).values(last_sequence=sequence))
    return reference

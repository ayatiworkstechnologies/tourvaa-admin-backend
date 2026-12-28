import re
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models.audit import AuditLog
from app.models.bookings import Booking, BookingReferenceSequence
from app.services.audit import log_audit
from app.utils.money import as_aware_utc


BOOKING_REFERENCE_PREFIXES = {"agent": "TVAA", "customer": "TVAC"}
FIRST_SEQUENCE = 1101
REFERENCE_CHANGE = "renumber_booking_reference"


def booking_reference_match(db: Session, search: str):
    """Resolve a complete historical code inside the caller's scoped query."""
    code = search.strip().upper()
    if re.fullmatch(r"TVA[AC]-[0-9]+", code):
        alias = db.execute(select(AuditLog.entity_id, AuditLog.new_values).where(
            AuditLog.action == REFERENCE_CHANGE,
            AuditLog.entity_type == "booking",
            AuditLog.old_values["booking_code"].as_string() == code,
        ).order_by(AuditLog.id.desc()).limit(1)).first()
        if alias:
            # TVAC-1 would otherwise match every TVAC-110x reference.
            return (Booking.id == alias.entity_id) & (Booking.booking_code == alias.new_values["booking_code"])
    return Booking.booking_code.ilike(f"%{code}%")


def renumber_legacy_bookings(db: Session, booking_ids: list[int]) -> dict[str, str]:
    """Explicit maintenance operation. The caller owns the transaction."""
    changes = {}
    rows = db.scalars(select(Booking).where(Booking.id.in_(booking_ids))
                      .order_by(Booking.created_at, Booking.id).with_for_update()).all()
    for row in rows:
        prefix = BOOKING_REFERENCE_PREFIXES.get(row.booking_source)
        if not prefix or row.booking_code != f"{prefix}-{row.id}" or not row.created_at:
            continue
        old = row.booking_code
        row.booking_code = allocate_booking_reference(db, row.booking_source, row.created_at)
        log_audit(db, actor=None, action=REFERENCE_CHANGE, entity_type="booking", entity_id=row.id,
                  old_values={"booking_code": old}, new_values={"booking_code": row.booking_code})
        changes[old] = row.booking_code
    db.flush()
    return changes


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

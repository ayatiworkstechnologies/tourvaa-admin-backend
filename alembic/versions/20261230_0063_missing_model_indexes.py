"""Add missing lookup indexes and enforce payment idempotency.

Revision ID: 20261230_0063
Revises: 20261210_0062
"""
from alembic import op
import sqlalchemy as sa


revision = "20261230_0063"
down_revision = "20261210_0062"
branch_labels = None
depends_on = None


# Keep this snapshot independent of future ORM changes.
_INDEXES = {
    "affiliate_conversions": ("status",),
    "affiliate_payouts": ("status",),
    "booking_calendar_events": ("ical_uid", "sync_status"),
    "bookings": (
        "affiliate_ref_code", "booking_source", "booking_status",
        "payment_status", "supplier_acceptance_status", "tour_start_date",
    ),
    "cancellation_requests": ("status",),
    "checkout_sessions": ("status",),
    "invoices": ("status",),
    "login_history": ("session_id", "status"),
    "notifications": (
        "entity_id", "entity_type", "is_read", "notification_id", "notification_type", "status",
    ),
    "payment_holds": ("status",),
    "payment_transactions": ("gateway_reference",),
    "payments": ("gateway_order_id", "gateway_payment_id", "idempotency_key", "payment_status"),
    "supplier_ledgers": ("status",),
    "supplier_payouts": ("status",),
    "tour_calendar": ("tour_date_day",),
    "tour_versions": ("status",),
    "user_sessions": ("status",),
}


def upgrade():
    bind = op.get_bind()
    # MySQL commits DDL immediately. Stop before any changes if historical
    # keys need reconciliation, without logging or rewriting payment data.
    duplicate = bind.execute(sa.text(
        "SELECT 1 FROM payments WHERE idempotency_key IS NOT NULL "
        "GROUP BY idempotency_key HAVING COUNT(*) > 1 LIMIT 1"
    )).first()
    if duplicate:
        raise RuntimeError("Resolve duplicate payment idempotency keys before upgrading.")

    inspector = sa.inspect(bind)
    for table, columns in _INDEXES.items():
        existing = {index["name"]: index for index in inspector.get_indexes(table)}
        for column in columns:
            name = f"ix_{table}_{column}"
            unique = (table, column) == ("payments", "idempotency_key")
            if name in existing:
                index = existing[name]
                if index["column_names"] != [column] or bool(index["unique"]) != unique:
                    raise RuntimeError(f"Unexpected definition for index {name}")
                continue
            op.create_index(name, table, [column], unique=unique)


def downgrade():
    for table, columns in reversed(_INDEXES.items()):
        for column in reversed(columns):
            op.drop_index(f"ix_{table}_{column}", table_name=table)

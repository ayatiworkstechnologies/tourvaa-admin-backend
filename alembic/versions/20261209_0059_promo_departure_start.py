"""Add optional departure-date eligibility to discounts.

The existing start_date/end_date remain the booking-date redemption window.
"""
from alembic import op
import sqlalchemy as sa


revision = "20261209_0059"
down_revision = "20261208_0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tour_discounts",
        sa.Column("departure_start_date", sa.Date(), nullable=True),
    )
    op.add_column(
        "tour_discount_history",
        sa.Column("departure_start_date", sa.Date(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tour_discount_history", "departure_start_date")
    op.drop_column("tour_discounts", "departure_start_date")

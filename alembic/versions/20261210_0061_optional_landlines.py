"""Add optional profile and booking contact landlines."""
from alembic import op
import sqlalchemy as sa

revision = "20261210_0061"
down_revision = "20261210_0060"
branch_labels = None
depends_on = None

TABLES = ("customers", "agent_business_info", "supplier_business_info", "affiliates", "booking_travellers")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("landline", sa.String(20), nullable=True))


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_column(table, "landline")

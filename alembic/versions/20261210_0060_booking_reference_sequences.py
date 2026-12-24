"""Add yearly booking reference counters."""
from alembic import op
import sqlalchemy as sa


revision = "20261210_0060"
down_revision = "20261209_0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_reference_sequences",
        sa.Column("prefix", sa.String(4), primary_key=True),
        sa.Column("year", sa.Integer(), primary_key=True),
        sa.Column("last_sequence", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("booking_reference_sequences")

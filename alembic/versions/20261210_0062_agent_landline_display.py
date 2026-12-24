"""Preserve the Agent's entered landline format for display."""
from alembic import op
import sqlalchemy as sa

revision = "20261210_0062"
down_revision = "20261210_0061"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_business_info", sa.Column("landline_display", sa.String(60), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_business_info", "landline_display")

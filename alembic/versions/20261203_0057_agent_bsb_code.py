"""Add a dedicated BSB code to agent invoicing bank details."""
from alembic import op
import sqlalchemy as sa

revision = "20261203_0057"
down_revision = "20261124_0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_invoicing", sa.Column("bsb_code", sa.String(length=20), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("agent_invoicing", "bsb_code")

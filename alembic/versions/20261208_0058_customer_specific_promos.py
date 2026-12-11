"""Support assigned customer promo codes and separate discount snapshots.

No existing customer or booking data is rewritten. Existing discounts remain
unassigned (and therefore retain their current eligibility), and legacy
booking discount snapshots continue to use discount_amount.
"""
from alembic import op
import sqlalchemy as sa


revision = "20261208_0058"
down_revision = "20261203_0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tour_discounts",
        sa.Column("assigned_customer_id", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_tour_discounts_assigned_customer_id",
        "tour_discounts",
        ["assigned_customer_id"],
    )
    op.create_foreign_key(
        "fk_tour_discounts_assigned_customer_id_customers",
        "tour_discounts",
        "customers",
        ["assigned_customer_id"],
        ["id"],
    )

    op.add_column(
        "tour_discount_redemptions",
        sa.Column("customer_id", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_tour_discount_redemptions_customer_id",
        "tour_discount_redemptions",
        ["customer_id"],
    )
    op.create_foreign_key(
        "fk_tour_discount_redemptions_customer_id_customers",
        "tour_discount_redemptions",
        "customers",
        ["customer_id"],
        ["id"],
    )
    op.create_unique_constraint(
        "uq_tour_discount_redemption_customer",
        "tour_discount_redemptions",
        ["discount_id", "customer_id"],
    )

    op.add_column(
        "bookings",
        sa.Column("automatic_discount_amount", sa.Numeric(12, 2), nullable=False, server_default="0"),
    )
    op.add_column(
        "bookings",
        sa.Column("automatic_discount_funded_by", sa.String(length=20), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("manual_promo_discount_amount", sa.Numeric(12, 2), nullable=False, server_default="0"),
    )
    op.add_column(
        "bookings",
        sa.Column("manual_promo_discount_funded_by", sa.String(length=20), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bookings", "manual_promo_discount_funded_by")
    op.drop_column("bookings", "manual_promo_discount_amount")
    op.drop_column("bookings", "automatic_discount_funded_by")
    op.drop_column("bookings", "automatic_discount_amount")
    op.drop_constraint(
        "uq_tour_discount_redemption_customer",
        "tour_discount_redemptions",
        type_="unique",
    )
    op.drop_constraint(
        "fk_tour_discount_redemptions_customer_id_customers",
        "tour_discount_redemptions",
        type_="foreignkey",
    )
    op.drop_index("ix_tour_discount_redemptions_customer_id", table_name="tour_discount_redemptions")
    op.drop_column("tour_discount_redemptions", "customer_id")
    op.drop_constraint(
        "fk_tour_discounts_assigned_customer_id_customers",
        "tour_discounts",
        type_="foreignkey",
    )
    op.drop_index("ix_tour_discounts_assigned_customer_id", table_name="tour_discounts")
    op.drop_column("tour_discounts", "assigned_customer_id")

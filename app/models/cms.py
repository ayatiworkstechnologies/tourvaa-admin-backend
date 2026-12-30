from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, Numeric, String, Table, Text, UniqueConstraint, Index
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base
from app.models.suppliers import Supplier


class Country(Base):
    __tablename__ = "countries"

    id = Column(Integer, primary_key=True, index=True)
    country_name = Column(String(120), nullable=False, unique=True)
    # The public URL is intentionally separate from the editable display name.
    # It is assigned once when the country is created and is never regenerated
    # during a rename, so published /tours/{country} links remain stable.
    slug = Column(String(150), nullable=False, unique=True, index=True)
    country_code = Column(String(10), nullable=False, unique=True)
    phone_code = Column(String(10), default="", nullable=False)
    currency_code = Column(String(10), default="", nullable=False)
    # Unicode regional-indicator flag, derived from country_code at seed
    # time. Stored rather than computed client-side so every consumer gets
    # the same value for all ~250 countries.
    flag_emoji = Column(String(16), default="", nullable=False)
    status = Column(String(20), default="active", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    states = relationship("State", back_populates="country")
    cities = relationship("City", back_populates="country")


class Currency(Base):
    __tablename__ = "currencies"

    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    code = Column(String(10), nullable=False, unique=True)
    symbol = Column(String(10), nullable=False)
    status = Column(String(20), default="active", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class State(Base):
    __tablename__ = "states"
    # Nothing but the primary key used to stop the same state being inserted
    # twice; see migration 20260918_0106.
    __table_args__ = (
        UniqueConstraint("country_id", "state_name", name="uq_states_country_name"),
    )

    id = Column(Integer, primary_key=True)
    country_id = Column(Integer, ForeignKey("countries.id"), nullable=False, index=True)
    state_name = Column(String(150), nullable=False)
    state_code = Column(String(10), default="", nullable=False)
    status = Column(String(20), default="active", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    country = relationship("Country", back_populates="states")
    cities = relationship("City", back_populates="state")


class City(Base):
    __tablename__ = "cities"
    # MySQL treats NULLs as distinct here, so this does not cover cities with
    # no state (city-states); the seeder guards that case explicitly.
    # See migration 20260918_0106.
    __table_args__ = (
        UniqueConstraint("country_id", "state_id", "city_name", name="uq_cities_country_state_name"),
    )

    id = Column(Integer, primary_key=True, index=True)
    country_id = Column(Integer, ForeignKey("countries.id"), nullable=False, index=True)
    state_id = Column(Integer, ForeignKey("states.id"), nullable=True, index=True)
    city_name = Column(String(120), nullable=False)
    status = Column(String(20), default="active", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    country = relationship("Country", back_populates="cities")
    state = relationship("State", back_populates="cities")


class TourCategory(Base):
    __tablename__ = "tour_categories"
    __table_args__ = (
        Index("ix_tour_categories_slug", "slug"),
    )

    id = Column(Integer, primary_key=True, index=True)
    category_name = Column(String(120), nullable=False)
    slug = Column(String(150), nullable=False, unique=True)
    description = Column(Text, default="", nullable=False)
    image = Column(String(255), default="", nullable=False)
    status = Column(String(20), default="active", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    subcategories = relationship("TourSubcategory", back_populates="category")


class TourSubcategory(Base):
    __tablename__ = "tour_subcategories"
    __table_args__ = (
        Index("ix_tour_subcategories_slug", "slug"),
    )

    id = Column(Integer, primary_key=True, index=True)
    category_id = Column(Integer, ForeignKey("tour_categories.id"), nullable=False, index=True)
    subcategory_name = Column(String(120), nullable=False)
    slug = Column(String(150), nullable=False, unique=True)
    description = Column(Text, default="", nullable=False)
    image = Column(String(255), default="", nullable=False)
    status = Column(String(20), default="active", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    category = relationship("TourCategory", back_populates="subcategories")


class TourSubcategoryMap(Base):
    __tablename__ = "tour_subcategory_map"

    id = Column(Integer, primary_key=True, index=True)
    tour_id = Column(Integer, ForeignKey("tours.id"), nullable=False, index=True)
    subcategory_id = Column(Integer, ForeignKey("tour_subcategories.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    subcategory = relationship("TourSubcategory")


class Tour(Base):
    __tablename__ = "tours"
    __table_args__ = (
        Index("ix_tours_slug", "slug"),
        Index("ix_tours_tour_code", "tour_code"),
    )

    id = Column(Integer, primary_key=True, index=True)
    tour_code = Column(String(30), unique=True, nullable=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True, index=True)
    title = Column(String(180), nullable=False)
    slug = Column(String(200), nullable=False, unique=True)
    subtitle = Column(String(255), default="", nullable=False)
    price_start_per_person = Column(Numeric(12, 2, asdecimal=False), default=0, nullable=False)
    currency = Column(String(10), default="USD", nullable=False)
    country_id = Column(Integer, ForeignKey("countries.id"), nullable=True, index=True)
    state_id = Column(Integer, ForeignKey("states.id"), nullable=True)
    city_id = Column(Integer, ForeignKey("cities.id"), nullable=True, index=True)
    category_id = Column(Integer, ForeignKey("tour_categories.id"), nullable=True, index=True)
    start_location = Column(String(150), default="", nullable=False)
    finish_location = Column(String(150), default="", nullable=False)
    number_of_days = Column(Integer, default=1, nullable=False)
    number_of_hours = Column(Integer, nullable=True)
    number_of_nights = Column(Integer, nullable=True)
    max_group_size = Column(Integer, nullable=True)
    min_booking_size = Column(Integer, nullable=True)
    tour_language = Column(String(100), nullable=True)
    suitable_age_range = Column(String(100), nullable=True)
    tour_visibility = Column(String(20), default="public", nullable=False)
    featured = Column(Boolean, default=False, nullable=False)
    short_description = Column(Text, default="", nullable=False)
    long_description = Column(Text, default="", nullable=False)
    pricing_type = Column(String(20), default="per_person", nullable=False)
    offer_price = Column(Numeric(12, 2, asdecimal=False), default=0, nullable=False)
    infant_price = Column(Numeric(12, 2, asdecimal=False), default=0, nullable=False)
    single_supplement = Column(Numeric(12, 2, asdecimal=False), default=0, nullable=False)
    tax_percentage = Column(Float, default=0, nullable=False)
    service_fee = Column(Numeric(12, 2, asdecimal=False), default=0, nullable=False)
    # Percentage payment-gateway/transaction fee, applied on top of
    # service_fee so the total charged to the customer matches what the
    # gateway (Stripe/PayPal) actually deducts -- see bookings._price_booking.
    gateway_fee_percentage = Column(Float, default=0, nullable=False)
    booking_deposit = Column(Numeric(12, 2, asdecimal=False), default=0, nullable=False)
    # "percentage" -> deposit_percentage applies to the booking total; "fixed" (default,
    # preserves existing behavior) -> booking_deposit is a flat currency amount.
    deposit_type = Column(String(20), default="fixed", nullable=False)
    deposit_percentage = Column(Float, nullable=True)
    # How many days before departure a deposit is still offered to the customer; past
    # this cutoff, full payment is required. Distinct from balance_payment_deadline_days,
    # which governs when the remaining balance is due for a deposit already taken.
    deposit_cutoff_days = Column(Integer, nullable=True)
    balance_payment_deadline_days = Column(Integer, nullable=True)
    # When True (default - preserves today's behavior for every existing tour),
    # a paid booking with an assigned supplier still waits on supplier
    # acceptance before confirming. When False, payment alone confirms it.
    requires_supplier_confirmation = Column(Boolean, default=True, nullable=False)
    seo_title = Column(String(180), default="", nullable=False)
    seo_description = Column(String(255), default="", nullable=False)
    seo_keywords = Column(String(255), default="", nullable=False)
    focus_keyword = Column(String(180), nullable=True)
    canonical_url = Column(String(500), nullable=True)
    open_graph_image = Column(String(255), nullable=True)
    search_visibility = Column(Boolean, default=True, nullable=False)
    image_alt_text = Column(String(180), default="", nullable=False)
    banner_image = Column(String(255), default="", nullable=False)
    map_image = Column(String(255), default="", nullable=False)
    mobile_cover_image = Column(String(255), nullable=True)
    tour_video_url = Column(String(500), nullable=True)
    brochure_pdf = Column(String(255), nullable=True)
    status = Column(String(20), default="draft", nullable=False, index=True)
    # Admin-only per-tour override of Tourvaa's own commission (see
    # AppSetting "supplier_commission_percentage", the platform-wide
    # minimum). Null means "use the supplier's own commission_percentage,
    # falling back to the platform minimum" - see
    # services.bookings.supplier_accept_booking's resolution order. Always
    # bound at write time to be >= the current platform minimum.
    commission_percentage = Column(Numeric(5, 2), nullable=True)
    # Admin-only Tourvaa markup % for every pricing slab of this tour that has
    # no markup of its own. Null = use the platform default
    # (default_admin_markup_percentage). Order: slab > tour > default -- see
    # services/markup.py. Never exposed to suppliers.
    admin_markup_percentage = Column(Numeric(5, 2), nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    supplier = relationship("Supplier")
    country = relationship("Country")
    state = relationship("State")
    city = relationship("City")
    category = relationship("TourCategory")
    subcategory_links = relationship("TourSubcategoryMap", cascade="all, delete-orphan")

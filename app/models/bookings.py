from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Integer, JSON, Numeric, String, Text
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base


class BookingReferenceSequence(Base):
    __tablename__ = "booking_reference_sequences"

    prefix = Column(String(4), primary_key=True)
    year = Column(Integer, primary_key=True)
    last_sequence = Column(BigInteger, nullable=False)


class Booking(Base):
    __tablename__ = "bookings"

    id = Column(Integer, primary_key=True, index=True)
    booking_code = Column(String(30), unique=True, nullable=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=True, index=True)
    tour_id = Column(Integer, ForeignKey("tours.id"), nullable=True, index=True)
    tour_calendar_id = Column(Integer, ForeignKey("tour_calendar.id"), nullable=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True, index=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=True, index=True)
    affiliate_id = Column(Integer, ForeignKey("affiliates.id"), nullable=True, index=True)
    affiliate_ref_code = Column(String(60), nullable=True, index=True)
    affiliate_attribution_id = Column(Integer, ForeignKey("affiliate_attributions.id"), nullable=True, index=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    booked_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    booking_source = Column(String(30), default="admin", nullable=False, index=True)
    country_id = Column(Integer, ForeignKey("countries.id"), nullable=True, index=True)
    city_id = Column(Integer, ForeignKey("cities.id"), nullable=True, index=True)

    tour_name = Column(String(255), default="", nullable=False)
    tour_date = Column(String(30), default="", nullable=False)
    country = Column(String(100), default="", nullable=False)
    supplier_name = Column(String(150), default="", nullable=False)
    tour_start_date = Column(DateTime(timezone=True), nullable=True, index=True)
    tour_end_date = Column(DateTime(timezone=True), nullable=True)
    # Actual completion time (distinct from the planned tour_end_date).
    completed_at = Column(DateTime(timezone=True), nullable=True, index=True)

    no_of_adults = Column(Integer, default=1, nullable=False)
    no_of_children = Column(Integer, default=0, nullable=False)
    no_of_infants = Column(Integer, default=0, nullable=False)
    no_of_rooms = Column(Integer, nullable=True)
    adults_count = Column(Integer, default=1, nullable=False)
    children_count = Column(Integer, default=0, nullable=False)
    total_travellers = Column(Integer, default=1, nullable=False)
    currency = Column(String(10), default="USD", nullable=False)

    total_cost = Column(Numeric(12, 2), default=0, nullable=False)
    base_amount = Column(Numeric(12, 2), default=0, nullable=False)
    optional_activity_amount = Column(Numeric(12, 2), default=0, nullable=False)
    accommodation_amount = Column(Numeric(12, 2), default=0, nullable=False)
    extension_amount = Column(Numeric(12, 2), default=0, nullable=False)
    # Snapshot (at booking creation/edit time) of the portion of
    # optional_activity_amount/accommodation_amount/extension_amount whose
    # underlying TourOptionalActivity/TourAccommodationExtra/TourExtension
    # row had commissionable == False. Excluded from the amount Tourvaa
    # commission is computed on in services.bookings.
    # compute_booking_supplier_financials, but still paid to the supplier in
    # full. Nullable/defaulted so existing rows (all commissionable) net 0.
    non_commissionable_addon_amount = Column(Numeric(12, 2), default=0, nullable=False)
    # Snapshot (at booking creation/edit time) of the CUSTOMER-facing price
    # portion contributed by every addon line item priced under the
    # cost-plus model (TourOptionalActivity/TourAccommodationExtra/
    # TourExtension.supplier_cost set). Carved out of the commissionable base
    # in services.bookings.compute_booking_supplier_financials exactly like
    # non_commissionable_addon_amount is -- a cost-plus item's customer price
    # must never also have commission% applied to it. Defaulted so existing
    # rows (no cost-plus items) net 0.
    cost_plus_customer_amount = Column(Numeric(12, 2), default=0, nullable=False)
    # Snapshot (at booking creation/edit time) of what the supplier is owed,
    # in full, for every addon line item priced under the cost-plus model --
    # sum of quantity * supplier_cost across those items. Added back
    # directly onto net_payable/gross_amount in
    # services.bookings.compute_booking_supplier_financials, the same way
    # non_commissionable_addon_amount is, and those same line items are
    # excluded from the commissionable base (via cost_plus_customer_amount
    # above) so they're never also subject to a commission percentage.
    # Defaulted so existing rows (no cost-plus items) net 0.
    cost_plus_supplier_payable = Column(Numeric(12, 2), default=0, nullable=False)
    discount_amount = Column(Numeric(12, 2), default=0, nullable=False)
    automatic_discount_amount = Column(Numeric(12, 2), default=0, nullable=False)
    automatic_discount_funded_by = Column(String(20), nullable=True)
    manual_promo_discount_amount = Column(Numeric(12, 2), default=0, nullable=False)
    manual_promo_discount_funded_by = Column(String(20), nullable=True)
    promo_code = Column(String(100), nullable=True)
    # Supplier-defined group-size discount actually applied to this booking's
    # base_amount (see TourGroupDiscountTier / services.bookings._price_booking).
    # Kept separate from discount_amount/promo_code (TourDiscount promo codes)
    # since group discounts are tour-scoped and auto-applied by pax count,
    # not code-redeemed.
    group_discount_tier_id = Column(Integer, ForeignKey("tour_group_discount_tiers.id"), nullable=True)
    group_discount_amount = Column(Numeric(12, 2), default=0, nullable=False)
    # Snapshot of which side actually absorbed each discount at the moment
    # this booking was priced (see TourGroupDiscountTier.funded_by /
    # TourDiscount.funded_by and services.bookings._price_booking) --
    # "SUPPLIER", "TOURVAA", or None when no discount of that kind applied.
    # Immutable like the commission snapshot below: later changes to the
    # discount row's funded_by must never retroactively change what this
    # booking already charged/paid out.
    group_discount_funded_by = Column(String(20), nullable=True)
    promo_discount_funded_by = Column(String(20), nullable=True)
    tax_amount = Column(Numeric(12, 2), default=0, nullable=False)
    surcharge_amount = Column(Numeric(12, 2), default=0, nullable=False)
    # Granular breakdown of surcharge_amount (kept as-is for backward
    # compatibility with existing readers) -- see services.bookings._price_booking.
    service_fee_amount = Column(Numeric(12, 2), nullable=True)
    gateway_fee_amount = Column(Numeric(12, 2), nullable=True)
    final_amount = Column(Numeric(12, 2), default=0, nullable=False)
    agent_net_price = Column(Numeric(12, 2), default=0, nullable=False)
    agent_markup = Column(Numeric(12, 2), default=0, nullable=False)
    customer_selling_price = Column(Numeric(12, 2), default=0, nullable=False)
    amount_paid = Column(Numeric(12, 2), default=0, nullable=False)
    amount_pending = Column(Numeric(12, 2), default=0, nullable=False)

    # Booking financial snapshot. The supplier/Tourvaa split and the agent
    # commission are established at booking creation (see
    # services.bookings._apply_commission_snapshot); affiliate commission is
    # added when the referral conversion is recorded (supplier acceptance or
    # payment confirmation). Once financials_locked_at is set these values
    # are authoritative: supplier/agent/affiliate ledgers, the admin
    # breakdown and reports read them and never re-derive money from the
    # tour's current slab, date price or commission settings. The only
    # re-lock is an admin re-price of a still-unpaid booking (update_booking).
    #
    # Commission-deduction model: the commission base is the tour selling
    # amount (traveller price + commissionable add-ons, less the supplier's
    # share of discounts) -- never tax, service fee, gateway fee or agent
    # markup. tourvaa_commission_amount = base x %; supplier_net_payable =
    # base - commission + non-commissionable add-ons + cost-plus supplier
    # cost. Agent/affiliate commission is carved OUT of Tourvaa's share:
    # tourvaa_net_revenue = tourvaa_gross_revenue - agent - affiliate.
    price_source = Column(String(20), nullable=True)  # SLAB | DATE_OVERRIDE | TOUR_BASE
    date_price_id = Column(Integer, nullable=True)
    adult_unit_price = Column(Numeric(12, 2), nullable=True)
    child_unit_price = Column(Numeric(12, 2), nullable=True)
    infant_unit_price = Column(Numeric(12, 2), nullable=True)
    single_supplement_amount = Column(Numeric(12, 2), nullable=True)
    # Adult+child amount the group tier was applied to (never infants or the
    # single supplement), and the effective percentage it removed.
    group_discount_base_amount = Column(Numeric(12, 2), nullable=True)
    group_discount_percentage = Column(Numeric(7, 4), nullable=True)
    # Tourvaa admin markup snapshot. base_amount / adult_unit_price etc. are
    # the storefront (marked-up) amounts the customer was charged;
    # supplier_base_amount is the same traveller amount at the supplier's
    # own prices, which settlement uses. admin_markup_amount =
    # base_amount - supplier_base_amount (before discounts). Null on bookings
    # made before the markup existed = no markup.
    admin_markup_percentage = Column(Numeric(5, 2), nullable=True)
    supplier_base_amount = Column(Numeric(12, 2), nullable=True)
    admin_markup_amount = Column(Numeric(12, 2), nullable=True)
    commission_base_amount = Column(Numeric(12, 2), nullable=True)
    supplier_gross_amount = Column(Numeric(12, 2), nullable=True)
    # How the group + promo discounts were split between supplier and
    # Tourvaa according to their funded_by values.
    supplier_discount_share_amount = Column(Numeric(12, 2), nullable=True)
    tourvaa_discount_share_amount = Column(Numeric(12, 2), nullable=True)
    # Commission + admin markup + cost-plus margin - Tourvaa-absorbed
    # discounts, before any agent/affiliate payout.
    tourvaa_gross_revenue = Column(Numeric(12, 2), nullable=True)
    agent_commission_base_amount = Column(Numeric(12, 2), nullable=True)
    affiliate_commission_base_amount = Column(Numeric(12, 2), nullable=True)
    financials_locked_at = Column(DateTime(timezone=True), nullable=True)
    tourvaa_commission_percentage = Column(Numeric(5, 2), nullable=True)
    tourvaa_commission_amount = Column(Numeric(12, 2), nullable=True)
    supplier_net_payable = Column(Numeric(12, 2), nullable=True)
    agent_commission_percentage = Column(Numeric(5, 2), nullable=True)
    agent_commission_amount = Column(Numeric(12, 2), nullable=True)
    affiliate_commission_percentage = Column(Numeric(5, 2), nullable=True)
    affiliate_commission_amount = Column(Numeric(12, 2), nullable=True)
    tourvaa_net_revenue = Column(Numeric(12, 2), nullable=True)

    # Pricing/currency snapshot at the moment of booking -- kept even if the
    # tour's pricing, commission, or exchange rates change later, so a
    # booking can always be traced back to exactly what was charged and why.
    pricing_slab_id = Column(Integer, ForeignKey("tour_pricing.id"), nullable=True)
    supplier_price = Column(Numeric(12, 2), nullable=True)
    supplier_currency = Column(String(10), nullable=True)
    tourvaa_selling_price = Column(Numeric(12, 2), nullable=True)
    display_currency = Column(String(10), nullable=True)
    exchange_rate = Column(Numeric(14, 6), nullable=True)
    exchange_rate_source = Column(String(30), nullable=True)
    exchange_rate_captured_at = Column(DateTime(timezone=True), nullable=True)
    converted_customer_amount = Column(Numeric(12, 2), nullable=True)

    booking_status = Column(String(30), default="draft", nullable=False, index=True)
    supplier_acceptance_status = Column(String(30), default="not_assigned", nullable=False, index=True)
    payment_status = Column(String(30), default="unpaid", nullable=False, index=True)
    payment_type = Column(String(30), default="full", nullable=False)
    agent_payment_method = Column(String(30), nullable=True)
    agent_reference = Column(String(100), nullable=True)
    # An unpaid gateway return can be dismissed by the booking agent without
    # altering the operational booking record for Tourvaa.
    agent_hidden_at = Column(DateTime(timezone=True), nullable=True, index=True)

    notes = Column(Text, nullable=True)
    customer_notes = Column(Text, nullable=True)
    admin_notes = Column(Text, nullable=True)
    cancellation_reason = Column(String(255), nullable=True)
    # Who/what initiated the cancellation, distinct from cancelled_by (the
    # user id): "customer_request" (tiered RefundRule via
    # services.cancellations), "admin" (direct cancel_booking), "supplier"
    # (supplier_cancel_booking), or "system_expiry" (expire_stale_pending_bookings).
    # Every admin/supplier/system-initiated path always refunds 100% of the
    # captured amount (see _settle_cancelled_booking_payments) -- only
    # customer_request consults RefundRule tiers. This column exists so that
    # distinction is auditable per-booking, not just implied by which
    # function happened to run.
    cancellation_source = Column(String(30), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    # Supplier-set date the remaining balance is due, distinct from
    # Invoice.balance_due_date (which is auto-calculated) -- suppliers set
    # this manually via PATCH /supplier/bookings/{id}/due-date.
    payment_due_date = Column(DateTime(timezone=True), nullable=True)
    # Immutable policy text accepted with this booking. Later supplier/admin
    # edits must never rewrite the customer's financial documents.
    cancellation_policy_snapshot = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    customer = relationship("Customer", foreign_keys=[customer_id])
    agent = relationship("Agent", foreign_keys=[agent_id])
    tour = relationship("Tour", foreign_keys=[tour_id])
    calendar = relationship("TourCalendar", foreign_keys=[tour_calendar_id])
    supplier = relationship("Supplier", foreign_keys=[supplier_id])
    creator = relationship("User", foreign_keys=[created_by])
    payments = relationship("Payment", back_populates="booking", cascade="all, delete-orphan")
    travellers = relationship("BookingTraveller", back_populates="booking", cascade="all, delete-orphan")
    optional_activities = relationship("BookingOptionalActivity", back_populates="booking", cascade="all, delete-orphan")
    accommodations = relationship("BookingAccommodation", back_populates="booking", cascade="all, delete-orphan")
    extensions = relationship("BookingExtension", back_populates="booking", cascade="all, delete-orphan")
    status_history = relationship("BookingStatusHistory", back_populates="booking", cascade="all, delete-orphan")
    communications = relationship("BookingCommunication", back_populates="booking", cascade="all, delete-orphan")


class BookingTraveller(Base):
    __tablename__ = "booking_travellers"

    landline = Column(String(20), nullable=True)

    id = Column(Integer, primary_key=True, index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id"), nullable=False, index=True)
    traveller_type = Column(String(20), nullable=False)
    first_name = Column(String(100), default="", nullable=False)
    last_name = Column(String(100), default="", nullable=False)
    full_name = Column(String(220), default="", nullable=False)
    date_of_birth = Column(DateTime(timezone=True), nullable=True)
    age = Column(Integer, nullable=True)
    gender = Column(String(30), nullable=True)
    nationality = Column(String(100), nullable=True)
    passport_number = Column(String(100), nullable=True)
    passport_expiry_date = Column(DateTime(timezone=True), nullable=True)
    email = Column(String(150), nullable=True)
    phone = Column(String(50), nullable=True)
    is_primary_contact = Column(Integer, default=0, nullable=False)
    special_requirements = Column(Text, nullable=True)
    pickup_location = Column(String(255), nullable=True)
    emergency_contact = Column(String(150), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    booking = relationship("Booking", back_populates="travellers")


class BookingOptionalActivity(Base):
    __tablename__ = "booking_optional_activities"

    id = Column(Integer, primary_key=True, index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id"), nullable=False, index=True)
    tour_optional_activity_id = Column(Integer, ForeignKey("tour_optional_activities.id"), nullable=True)
    activity_name_snapshot = Column(String(255), nullable=False)
    quantity = Column(Integer, default=1, nullable=False)
    unit_price = Column(Numeric(12, 2), default=0, nullable=False)
    total_price = Column(Numeric(12, 2), default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    booking = relationship("Booking", back_populates="optional_activities")


class BookingAccommodation(Base):
    __tablename__ = "booking_accommodations"

    id = Column(Integer, primary_key=True, index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id"), nullable=False, index=True)
    tour_accommodation_extra_id = Column(Integer, ForeignKey("tour_accommodation_extras.id"), nullable=True)
    accommodation_name_snapshot = Column(String(255), nullable=False)
    quantity = Column(Integer, default=1, nullable=False)
    price_type = Column(String(30), default="per_person", nullable=False)
    unit_price = Column(Numeric(12, 2), default=0, nullable=False)
    total_price = Column(Numeric(12, 2), default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    booking = relationship("Booking", back_populates="accommodations")


class BookingExtension(Base):
    __tablename__ = "booking_extensions"

    id = Column(Integer, primary_key=True, index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id"), nullable=False, index=True)
    tour_extension_id = Column(Integer, ForeignKey("tour_extensions.id"), nullable=True)
    extension_tour_id = Column(Integer, ForeignKey("tours.id"), nullable=True)
    extension_name_snapshot = Column(String(255), nullable=False)
    quantity = Column(Integer, default=1, nullable=False)
    unit_price = Column(Numeric(12, 2), default=0, nullable=False)
    total_price = Column(Numeric(12, 2), default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    booking = relationship("Booking", back_populates="extensions")


class BookingStatusHistory(Base):
    __tablename__ = "booking_status_history"

    id = Column(Integer, primary_key=True, index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id"), nullable=False, index=True)
    old_status = Column(String(30), nullable=True)
    new_status = Column(String(30), nullable=False)
    changed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    change_source = Column(String(30), default="admin", nullable=False)
    reason = Column(Text, nullable=True)
    metadata_json = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    booking = relationship("Booking", back_populates="status_history")


class BookingCommunication(Base):
    __tablename__ = "booking_communications"

    id = Column(Integer, primary_key=True, index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id"), nullable=False, index=True)
    sender_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    sender_type = Column(String(30), default="admin", nullable=False)
    message_type = Column(String(30), default="admin_message", nullable=False)
    subject = Column(String(255), default="", nullable=False)
    message = Column(Text, nullable=False)
    visibility = Column(String(30), default="internal", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    booking = relationship("Booking", back_populates="communications")
    replies = relationship("MessageReply", back_populates="communication", cascade="all, delete-orphan")


class MessageReply(Base):
    __tablename__ = "message_replies"

    id = Column(Integer, primary_key=True, index=True)
    communication_id = Column(Integer, ForeignKey("booking_communications.id"), nullable=False, index=True)
    sender_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    sender_type = Column(String(30), default="admin", nullable=False)
    message = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    communication = relationship("BookingCommunication", back_populates="replies")


class EmailLog(Base):
    __tablename__ = "email_logs"

    id = Column(Integer, primary_key=True, index=True)
    recipient_email = Column(String(180), nullable=False)
    subject = Column(String(255), nullable=False)
    template_key = Column(String(100), nullable=True)
    entity_type = Column(String(60), nullable=True)
    entity_id = Column(Integer, nullable=True)
    status = Column(String(30), default="pending", nullable=False)
    error_message = Column(Text, nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

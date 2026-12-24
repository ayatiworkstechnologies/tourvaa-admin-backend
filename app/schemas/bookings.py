from decimal import Decimal
from typing import Any, Optional
from pydantic import BaseModel, Field, field_validator
import re

from app.schemas.landline import LandlineNumber

BOOKING_STATUSES = {"draft", "pending_payment", "pending_supplier_assignment", "payment_authorized", "pending_supplier_acceptance", "supplier_accepted", "supplier_reassignment_required", "confirmed", "ready_to_travel", "ongoing", "completed", "cancellation_requested", "cancelled", "declined", "refunded", "upcoming", "postponed"}
SUPPLIER_ACCEPTANCE_STATUSES = {"not_assigned", "pending", "accepted", "declined", "expired"}
PAYMENT_STATUSES = {"unpaid", "pending", "authorized", "partially_paid", "paid", "failed", "refund_pending", "refunded", "partially_refunded", "voided", "partial"}
PAYMENT_TYPES = {"partial", "full"}
BOOKING_SOURCES = {"customer", "agent", "admin"}
TRAVELLER_TYPES = {"adult", "child"}
CHANGE_SOURCES = {"customer", "agent", "supplier", "admin", "system", "payment_gateway"}
MESSAGE_VISIBILITIES = {"internal", "customer", "supplier", "agent", "all"}
MESSAGE_TYPES = {"admin_message", "customer_reply", "supplier_update", "agent_message", "system_notification"}


class BookingTravellerPayload(BaseModel):
    landline: LandlineNumber | None = None
    traveller_type: str
    first_name: str = ""
    last_name: str = ""
    full_name: str = ""
    date_of_birth: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    nationality: Optional[str] = None
    passport_number: Optional[str] = None
    passport_expiry_date: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    is_primary_contact: bool = False
    special_requirements: Optional[str] = None

    @field_validator("traveller_type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in TRAVELLER_TYPES:
            raise ValueError("Invalid traveller_type")
        return v

    @field_validator("first_name", "last_name", "full_name")
    @classmethod
    def validate_names(cls, v: str) -> str:
        value = " ".join((v or "").split())
        if value and (len(value) < 2 or len(value) > 120):
            raise ValueError("Traveller names must be between 2 and 120 characters")
        return value

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        value = v.strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            raise ValueError("Invalid traveller email address")
        return value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        value = v.strip()
        digits = re.sub(r"\D", "", value)
        if len(digits) < 7 or len(digits) > 15:
            raise ValueError("Invalid traveller phone number")
        return value


class BookingAddonPayload(BaseModel):
    id: Optional[int] = None
    quantity: int = Field(default=1, ge=1)


class BookingCreate(BaseModel):
    # Customer identity is required only for self-service customer bookings.
    # Agent bookings use BookingTraveller records as their lead/traveller data.
    customer_id: Optional[int] = None
    tour_id: Optional[int] = None
    tour_calendar_id: Optional[int] = None
    supplier_id: Optional[int] = None
    agent_id: Optional[int] = None
    affiliate_id: Optional[int] = None
    affiliate_ref_code: Optional[str] = Field(default=None, max_length=60)
    booking_source: str = "admin"
    country_id: Optional[int] = None
    city_id: Optional[int] = None
    tour_name: str = ""
    tour_date: str = ""
    tour_start_date: Optional[str] = None
    tour_end_date: Optional[str] = None
    country: str = ""
    supplier_name: str = ""
    no_of_adults: int = Field(default=1, ge=0)
    no_of_children: int = Field(default=0, ge=0)
    no_of_infants: int = Field(default=0, ge=0)
    no_of_rooms: Optional[int] = Field(default=None, ge=1)
    adults_count: Optional[int] = Field(default=None, ge=0)
    children_count: Optional[int] = Field(default=None, ge=0)
    currency: str = "USD"
    # Customer and agent checkout may request the storefront currency currently
    # shown in the browser. The server validates and rate-locks this value;
    # tour and supplier pricing remain authoritative in their original currency.
    display_currency: Optional[str] = Field(default=None, min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")
    payment_type: str = "full"
    # Deprecated: agents are commission-only now (see services.bookings.
    # compute_agent_commission) -- this is accepted for backward
    # compatibility with older frontend builds but always ignored, forced to
    # 0 server-side in calculate_booking_price/create_booking/update_booking.
    agent_markup: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("1000000"))
    agent_payment_method: Optional[str] = None
    agent_reference: Optional[str] = Field(default=None, max_length=100)
    promo_code: Optional[str] = None
    optional_activities: list[BookingAddonPayload] = Field(default_factory=list)
    accommodations: list[BookingAddonPayload] = Field(default_factory=list)
    extensions: list[BookingAddonPayload] = Field(default_factory=list)
    travellers: list[BookingTravellerPayload] = Field(default_factory=list)
    total_cost: Decimal = Decimal("0")
    customer_notes: Optional[str] = None
    admin_notes: Optional[str] = None
    notes: Optional[str] = None
    # Explicit accept/agree checkboxes from the booking flow's Review step --
    # enforced server-side in services.bookings.create_booking so a booking
    # can't be created without them (the frontend already disables the
    # submit button on this, but that alone doesn't stop a direct API call).
    agreed_terms: bool = False
    agreed_cancellation_policy: bool = False

    @field_validator("booking_source")
    @classmethod
    def validate_source(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in BOOKING_SOURCES:
            raise ValueError("Invalid booking_source")
        return v

    @field_validator("payment_type")
    @classmethod
    def validate_payment_type(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in PAYMENT_TYPES:
            raise ValueError("Invalid payment_type")
        return v

    @field_validator("agent_payment_method")
    @classmethod
    def validate_agent_payment_method(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        value = v.strip().lower()
        allowed = {"online", "wallet", "credit", "bank_transfer", "pay_later"}
        if value not in allowed:
            raise ValueError(f"agent_payment_method must be one of: {', '.join(sorted(allowed))}")
        return value


class BookingUpdate(BaseModel):
    tour_name: Optional[str] = None
    tour_date: Optional[str] = None
    country: Optional[str] = None
    supplier_name: Optional[str] = None
    no_of_adults: Optional[int] = None
    no_of_children: Optional[int] = None
    no_of_infants: Optional[int] = None
    optional_activities: Optional[list[BookingAddonPayload]] = None
    accommodations: Optional[list[BookingAddonPayload]] = None
    extensions: Optional[list[BookingAddonPayload]] = None
    promo_code: Optional[str] = None
    total_cost: Optional[Decimal] = None
    notes: Optional[str] = None
    customer_notes: Optional[str] = None
    admin_notes: Optional[str] = None
    supplier_id: Optional[int] = None
    agent_id: Optional[int] = None
    affiliate_id: Optional[int] = None


class BookingModificationCreate(BaseModel):
    proposed_changes: BookingUpdate
    reason: str = Field(min_length=3, max_length=1000)


class BookingModificationDecision(BaseModel):
    reason: str = Field(default="", max_length=1000)


class BookingTravelDateUpdate(BaseModel):
    tour_date: str = Field(min_length=10, max_length=32)
    reason: str = Field(min_length=3, max_length=500)


class BookingStatusUpdate(BaseModel):
    booking_status: str
    reason: Optional[str] = None
    metadata: dict[str, Any] | None = None

    @field_validator("booking_status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in BOOKING_STATUSES:
            raise ValueError(f"booking_status must be one of: {', '.join(sorted(BOOKING_STATUSES))}")
        return v


class BookingCancelRequest(BaseModel):
    reason: Optional[str] = "Cancelled by admin"


class AssignSupplierRequest(BaseModel):
    supplier_id: int
    reason: Optional[str] = None


class SupplierDecisionRequest(BaseModel):
    reason: Optional[str] = None


class SupplierDueDateUpdate(BaseModel):
    due_date: str = Field(min_length=1)


class SupplierPostponeRequest(BaseModel):
    reason: str = Field(min_length=1)
    new_tour_date: Optional[str] = None
    new_tour_calendar_id: Optional[int] = Field(default=None, gt=0)


class SupplierNotifyRequest(BaseModel):
    message: str = Field(min_length=1)
    notify_customer: bool = True
    notify_agent: bool = True


class BookingCommunicationCreate(BaseModel):
    subject: str = Field(default="", max_length=255)
    message: str = Field(min_length=1, max_length=10000)
    visibility: str = Field(default="internal", max_length=30)
    message_type: str = Field(default="admin_message", max_length=30)

    @field_validator("subject", "message", "visibility", "message_type", mode="before")
    @classmethod
    def trim_communication_text(cls, value: str):
        return value.strip()

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, value: str):
        if value not in MESSAGE_VISIBILITIES:
            raise ValueError("Invalid message visibility")
        return value

    @field_validator("message_type")
    @classmethod
    def validate_message_type(cls, value: str):
        if value not in MESSAGE_TYPES:
            raise ValueError("Invalid message type")
        return value

class MessageReplyCreate(BaseModel):
    message: str = Field(min_length=1, max_length=10000)

    @field_validator("message", mode="before")
    @classmethod
    def trim_reply(cls, value: str):
        return value.strip()

import phonenumbers
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.schemas.auth import validate_strong_password
from app.schemas.landline import LandlineNumber
from app.schemas.validation import normalize_e164_phone
from app.utils.operations import ACTIVE_STATUSES, APPROVAL_STATUSES, VALUE_TYPES


class AgentCreate(BaseModel):
    agent_name: str = Field(min_length=1, max_length=150)
    agent_type: str = Field(default="", max_length=75)
    email: EmailStr | None = None
    password: str | None = Field(default=None, min_length=8)
    user_id: int | None = None
    country_id: int | None = None
    city_id: int | None = None
    currency: str | None = Field(default=None, max_length=10)
    years_in_operation: int = Field(default=0, ge=0)
    status: str = Field(default="inactive", max_length=20)
    approval_status: str = Field(default="pending", max_length=30)

    @field_validator("agent_name", "agent_type", "status", "approval_status")
    @classmethod
    def trim_text(cls, value: str):
        return value.strip()

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str | None):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str):
        value = value.lower()
        if value not in ACTIVE_STATUSES:
            raise ValueError("Invalid agent status")
        return value

    @field_validator("approval_status")
    @classmethod
    def validate_approval_status(cls, value: str):
        value = value.lower()
        if value not in APPROVAL_STATUSES:
            raise ValueError("Invalid approval status")
        return value

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: EmailStr | None):
        return str(value).strip().lower() if value is not None else value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str | None):
        return validate_strong_password(value) if value is not None else value

    @model_validator(mode="after")
    def require_complete_login_details(self):
        if bool(self.email) != bool(self.password):
            raise ValueError("Email and password must be provided together")
        if self.user_id is not None and self.email is not None:
            raise ValueError("Choose an existing user or provide new login details, not both")
        return self


class AgentContactUpdate(BaseModel):
    contact_name: str | None = Field(default=None, max_length=150)
    first_name: str | None = Field(default=None, max_length=75)
    last_name: str | None = Field(default=None, max_length=75)
    designation: str | None = Field(default=None, max_length=100)
    phone: str | None = Field(default=None, max_length=30)
    email: EmailStr | None = None
    alternate_phone: str | None = Field(default=None, max_length=30)
    preferred_contact_method: str | None = Field(default=None, max_length=20)

    @field_validator("contact_name", "first_name", "last_name", "designation", "phone", "email", "alternate_phone", "preferred_contact_method")
    @classmethod
    def trim_optional_text(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value

    @field_validator("phone", "alternate_phone")
    @classmethod
    def validate_phone(cls, value: str | None):
        return normalize_e164_phone(value)


class AgentBusinessInfoUpdate(BaseModel):
    landline: LandlineNumber | None = None
    landline_display: str | None = Field(default=None, max_length=60)
    years_in_business: int | None = Field(default=None, ge=0)
    certificate_of_incorporation: str | None = Field(default=None, max_length=255)
    monthly_customers_count: int | None = Field(default=None, ge=0)
    target_market: str | None = Field(default=None, max_length=255)
    destinations_sold: str | None = None
    iata_registration_number: str | None = Field(default=None, max_length=100)
    gst_tax_number: str | None = Field(default=None, max_length=100)
    trading_name: str | None = Field(default=None, max_length=150)
    business_email: EmailStr | None = None
    website_url: str | None = Field(default=None, max_length=255)
    business_registration_number: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def validate_landline_display(self):
        if self.landline_display is None:
            return self

        message = "The displayed landline must match the validated landline number."
        if not self.landline:
            raise ValueError(message)
        canonical = phonenumbers.parse(self.landline, None)
        try:
            entered = phonenumbers.parse(
                self.landline_display, phonenumbers.region_code_for_number(canonical),
            )
        except phonenumbers.NumberParseException as exc:
            raise ValueError(message) from exc
        if entered.extension or phonenumbers.format_number(entered, phonenumbers.PhoneNumberFormat.E164) != self.landline:
            raise ValueError(message)
        return self

    @field_validator("business_email", mode="before")
    @classmethod
    def blank_business_email_is_none(cls, value: str | None):
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("certificate_of_incorporation", "target_market", "destinations_sold", "iata_registration_number", "gst_tax_number", "trading_name", "business_email", "website_url", "business_registration_number")
    @classmethod
    def trim_optional_text(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value


class AgentInvoicingUpdate(BaseModel):
    contact_name: str | None = Field(default=None, max_length=150)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=30)
    preferred_payment_method: str | None = Field(default=None, max_length=30)
    account_name: str | None = Field(default=None, max_length=150)
    account_number: str | None = Field(default=None, max_length=100)
    bank_name: str | None = Field(default=None, max_length=150)
    bank_branch: str | None = Field(default=None, max_length=150)
    swift_code: str | None = Field(default=None, max_length=50)
    iban: str | None = Field(default=None, max_length=100)
    bsb_code: str | None = Field(default=None, max_length=20)
    country_id: int | None = None
    bank_country_id: int | None = None
    tax_number: str | None = Field(default=None, max_length=100)
    billing_address: str | None = Field(default=None, max_length=500)
    billing_city: str | None = Field(default=None, max_length=100)
    billing_state: str | None = Field(default=None, max_length=100)
    billing_postal_code: str | None = Field(default=None, max_length=30)

    @field_validator("contact_name", "email", "phone", "preferred_payment_method", "account_name", "account_number", "bank_name", "bank_branch", "swift_code", "iban", "bsb_code", "tax_number", "billing_address", "billing_city", "billing_state", "billing_postal_code")
    @classmethod
    def trim_optional_text(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str | None):
        return normalize_e164_phone(value)


class AgentUpdate(BaseModel):
    agent_name: str | None = Field(default=None, max_length=150)
    agent_type: str | None = Field(default=None, max_length=75)
    country_id: int | None = None
    city_id: int | None = None
    currency: str | None = Field(default=None, max_length=10)
    years_in_operation: int | None = Field(default=None, ge=0)
    status: str | None = Field(default=None, max_length=20)
    admin_comments: str | None = Field(default=None, max_length=5000)
    contact: AgentContactUpdate | None = None
    business_info: AgentBusinessInfoUpdate | None = None
    invoicing: AgentInvoicingUpdate | None = None

    @field_validator("agent_name", "agent_type", "status", "admin_comments")
    @classmethod
    def trim_optional_text(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str | None):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str | None):
        if value is None:
            return value
        value = value.lower()
        if value not in ACTIVE_STATUSES:
            raise ValueError("Invalid agent status")
        return value


class AgentSelfUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_name: str | None = Field(default=None, max_length=150)
    agent_type: str | None = Field(default=None, max_length=75)
    country_id: int | None = None
    city_id: int | None = None
    years_in_operation: int | None = Field(default=None, ge=0)
    contact: AgentContactUpdate | None = None
    business_info: AgentBusinessInfoUpdate | None = None
    invoicing: AgentInvoicingUpdate | None = None

    @field_validator("agent_name", "agent_type")
    @classmethod
    def trim_self_text(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value


class AgentDiscountRequest(BaseModel):
    discount_type: str = Field(max_length=20)
    discount_value: float = Field(ge=0)

    @field_validator("discount_type")
    @classmethod
    def validate_discount_type(cls, value: str):
        value = value.strip().lower()
        if value not in VALUE_TYPES:
            raise ValueError("Invalid discount type")
        return value

    @model_validator(mode="after")
    def validate_percentage_bound(self) -> "AgentDiscountRequest":
        if self.discount_type == "percentage" and self.discount_value > 100:
            raise ValueError("A percentage discount_value cannot exceed 100")
        return self


class AgentDocumentReviewRequest(BaseModel):
    status: str = Field(max_length=20)
    rejection_reason: str | None = Field(default=None, max_length=255)

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str):
        value = value.strip().lower()
        if value not in {"approved", "rejected"}:
            raise ValueError("Status must be 'approved' or 'rejected'")
        return value

    @field_validator("rejection_reason")
    @classmethod
    def trim_rejection_reason(cls, value: str | None):
        value = value.strip() if isinstance(value, str) else value
        return value or None

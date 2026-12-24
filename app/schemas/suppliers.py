from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.schemas.auth import validate_strong_password
from app.schemas.landline import LandlineNumber
from app.schemas.validation import normalize_e164_phone
from app.utils.operations import ACTIVE_STATUSES

# The supplier domain was migrated (20260724_0034) onto its own canonical,
# uppercase approval-status set -- it no longer shares the generic
# lowercase APPROVAL_STATUSES used by agents/affiliates.
SUPPLIER_APPROVAL_STATUSES = {"PENDING", "APPROVED", "MORE_INFORMATION_REQUIRED"}


class SupplierCreate(BaseModel):
    supplier_name: str = Field(min_length=1, max_length=150)
    supplier_type: str = Field(default="", max_length=75)
    email: EmailStr | None = None
    password: str | None = Field(default=None, min_length=8)
    user_id: int | None = None
    country_id: int | None = None
    city_id: int | None = None
    # Operating currency. When omitted, services.suppliers.create_supplier
    # auto-derives it from the country's currency_code.
    currency: str | None = Field(default=None, max_length=10)
    years_in_operation: int = Field(default=0, ge=0)
    status: str = Field(default="inactive", max_length=20)
    approval_status: str = Field(default="pending", max_length=30)

    @field_validator("supplier_name", "supplier_type", "status", "approval_status")
    @classmethod
    def trim_text(cls, value: str):
        return value.strip()

    @field_validator("currency")
    @classmethod
    def trim_currency(cls, value: str | None):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str):
        value = value.lower()
        if value not in ACTIVE_STATUSES:
            raise ValueError("Invalid supplier status")
        return value

    @field_validator("approval_status")
    @classmethod
    def validate_approval_status(cls, value: str):
        value = value.upper()
        if value not in SUPPLIER_APPROVAL_STATUSES:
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


class SupplierContactUpdate(BaseModel):
    contact_name: str | None = Field(default=None, max_length=150)
    first_name: str | None = Field(default=None, max_length=75)
    last_name: str | None = Field(default=None, max_length=75)
    designation: str | None = Field(default=None, max_length=100)
    phone: str | None = Field(default=None, max_length=30)
    email: EmailStr | None = None
    alternate_phone: str | None = Field(default=None, max_length=30)
    preferred_contact_method: str | None = Field(default=None, max_length=20)

    @field_validator("phone", "alternate_phone")
    @classmethod
    def validate_phone(cls, value: str | None):
        return normalize_e164_phone(value)

class SupplierBusinessInfoUpdate(BaseModel):
    landline: LandlineNumber | None = None
    years_in_business: int | None = Field(default=None, ge=0)
    certificate_of_incorporation: str | None = Field(default=None, max_length=255)
    monthly_customers_count: int | None = Field(default=None, ge=0)
    target_market: str | None = Field(default=None, max_length=255)
    destinations_sold: str | None = Field(default=None)
    gst_tax_number: str | None = Field(default=None, max_length=100)
    business_registration_number: str | None = Field(default=None, max_length=100)
    trading_name: str | None = Field(default=None, max_length=150)
    business_email: EmailStr | None = None
    website_url: str | None = Field(default=None, max_length=255)

class SupplierInvoicingUpdate(BaseModel):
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
    bank_country_id: int | None = None
    country_id: int | None = None
    tax_number: str | None = Field(default=None, max_length=100)
    billing_address: str | None = Field(default=None, max_length=500)
    billing_city: str | None = Field(default=None, max_length=100)
    billing_state: str | None = Field(default=None, max_length=100)
    billing_postal_code: str | None = Field(default=None, max_length=30)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str | None):
        return normalize_e164_phone(value)

class SupplierUpdate(BaseModel):
    supplier_name: str | None = Field(default=None, max_length=150)
    supplier_type: str | None = Field(default=None, max_length=75)
    country_id: int | None = None
    city_id: int | None = None
    currency: str | None = Field(default=None, max_length=10)
    years_in_operation: int | None = Field(default=None, ge=0)
    status: str | None = Field(default=None, max_length=20)
    admin_comments: str | None = Field(default=None, max_length=5000)
    # Supplier-visible commission rate. Null clears the supplier's own rate
    # (falls back to the admin platform minimum). A non-null value must be
    # >= the current platform minimum - enforced in services.suppliers.update_supplier,
    # not here, since the floor is a runtime AppSetting rather than a constant.
    commission_percentage: float | None = Field(default=None, ge=0, le=100)
    contact: SupplierContactUpdate | None = None
    business_info: SupplierBusinessInfoUpdate | None = None
    invoicing: SupplierInvoicingUpdate | None = None

    @field_validator("supplier_name", "supplier_type", "status", "admin_comments")
    @classmethod
    def trim_optional_text(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value

    @field_validator("currency")
    @classmethod
    def trim_currency(cls, value: str | None):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str | None):
        if value is None:
            return value
        value = value.lower()
        if value not in ACTIVE_STATUSES:
            raise ValueError("Invalid supplier status")
        return value


class SupplierSelfUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supplier_name: str | None = Field(default=None, max_length=150)
    supplier_type: str | None = Field(default=None, max_length=75)
    country_id: int | None = None
    city_id: int | None = None
    currency: str | None = Field(default=None, max_length=10)
    years_in_operation: int | None = Field(default=None, ge=0)
    # Suppliers may raise their own commission above the admin-set platform
    # minimum, but never lower it below that minimum - see SupplierUpdate's
    # commission_percentage and services.suppliers.update_supplier.
    commission_percentage: float | None = Field(default=None, ge=0, le=100)
    contact: SupplierContactUpdate | None = None
    business_info: SupplierBusinessInfoUpdate | None = None
    invoicing: SupplierInvoicingUpdate | None = None

    @field_validator("supplier_name", "supplier_type")
    @classmethod
    def trim_self_text(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value

    @field_validator("currency")
    @classmethod
    def trim_currency(cls, value: str | None):
        return value.strip().upper() if isinstance(value, str) else value


class VehicleCreate(BaseModel):
    make: str = Field(min_length=1, max_length=100)
    model: str = Field(default="", max_length=100)
    vehicle_type: str = Field(default="", max_length=75)
    registration_number: str = Field(default="", max_length=100)
    year: int | None = Field(default=None, ge=1900, le=2100)
    capacity: int | None = Field(default=None, ge=1)

    @field_validator("make", "model", "vehicle_type", "registration_number")
    @classmethod
    def trim_text(cls, value: str):
        return value.strip()


class VehicleUpdate(BaseModel):
    make: str | None = Field(default=None, max_length=100)
    model: str | None = Field(default=None, max_length=100)
    vehicle_type: str | None = Field(default=None, max_length=75)
    registration_number: str | None = Field(default=None, max_length=100)
    year: int | None = Field(default=None, ge=1900, le=2100)
    capacity: int | None = Field(default=None, ge=1)

    @field_validator("make", "model", "vehicle_type", "registration_number")
    @classmethod
    def trim_optional_text(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value


class DocumentReviewRequest(BaseModel):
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
    def trim_reason(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value


class VehicleReviewRequest(BaseModel):
    approval_status: str = Field(max_length=20)
    rejection_reason: str | None = Field(default=None, max_length=255)

    @field_validator("approval_status")
    @classmethod
    def validate_approval_status(cls, value: str):
        value = value.strip().lower()
        if value not in {"approved", "rejected"}:
            raise ValueError("Approval status must be 'approved' or 'rejected'")
        return value

    @field_validator("rejection_reason")
    @classmethod
    def trim_reason(cls, value: str | None):
        return value.strip() if isinstance(value, str) else value


class SupplierAccountAction(BaseModel):
    reason: str = Field(default="", max_length=500)
    admin_notes: str = Field(default="", max_length=5000)

    @field_validator("reason", "admin_notes")
    @classmethod
    def trim_action_text(cls, value: str):
        return value.strip()

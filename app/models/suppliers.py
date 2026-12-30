from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, Numeric, String, Text, Index
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base


class Supplier(Base):
    __tablename__ = "suppliers"
    __table_args__ = (
        Index("ix_suppliers_supplier_code", "supplier_code"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    supplier_code = Column(String(30), unique=True, nullable=True)
    supplier_name = Column(String(150), nullable=False)
    supplier_type = Column(String(75), default="", nullable=False)
    country_id = Column(Integer, ForeignKey("countries.id"), nullable=True, index=True)
    city_id = Column(Integer, ForeignKey("cities.id"), nullable=True, index=True)
    # Supplier's operating currency. Auto-derived from the country's
    # currency_code when country_id is set/changed and no explicit value was
    # given, but a supplier may override it manually - see
    # services.suppliers.create_supplier/update_supplier.
    currency = Column(String(10), nullable=True)
    years_in_operation = Column(Integer, default=0, nullable=False)
    status = Column(String(20), default="inactive", nullable=False, index=True)
    approval_status = Column(String(30), default="pending", nullable=False, index=True)
    rejection_reason = Column(String(255), nullable=True)
    admin_comments = Column(Text, nullable=True)
    pending_requirements = Column(Text, nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    approved_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    rejected_at = Column(DateTime(timezone=True), nullable=True)
    rejected_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    # Supplier-visible commission rate Tourvaa deducts from the supplier's own
    # share of a booking. Null means "use the admin-configured platform
    # minimum" (see AppSetting key "supplier_commission_percentage",
    # app/services/settings.py:get_commission_percentage). Suppliers may
    # raise this above the platform minimum but a write can never lower it
    # below the minimum in force at write time.
    commission_percentage = Column(Numeric(5, 2), nullable=True)
    # Set once the supplier finishes the first-login onboarding wizard
    # (src/app/supplier/onboarding). Null means "show the wizard on next
    # login" - see supplier/layout.tsx's redirect check.
    onboarding_completed_at = Column(DateTime(timezone=True), nullable=True)
    # Set the first time the supplier clicks "Yes" on the mandatory
    # commission-consent popup shown right after login (see
    # supplier/layout.tsx and CommissionConsentModal). Null blocks document
    # upload / general portal access - see the gate in
    # routers/suppliers.py's upload_supplier_document.
    commission_accepted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", foreign_keys=[user_id])
    country = relationship("Country")
    city = relationship("City")
    contacts = relationship("SupplierContact", back_populates="supplier", cascade="all, delete-orphan")
    business_info = relationship("SupplierBusinessInfo", back_populates="supplier", uselist=False, cascade="all, delete-orphan")
    vehicles = relationship("SupplierVehicle", back_populates="supplier", cascade="all, delete-orphan")
    invoicing = relationship("SupplierInvoicing", back_populates="supplier", uselist=False, cascade="all, delete-orphan")
    documents = relationship("SupplierDocument", back_populates="supplier", cascade="all, delete-orphan")
    approval_history = relationship(
        "SupplierApprovalHistory",
        back_populates="supplier",
        cascade="all, delete-orphan",
        order_by="SupplierApprovalHistory.id.desc()",
    )


class SupplierApprovalHistory(Base):
    __tablename__ = "supplier_approval_history"

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=False, index=True)
    from_status = Column(String(30), nullable=True)
    to_status = Column(String(30), nullable=False, index=True)
    notes = Column(Text, nullable=True)
    changed_by = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    supplier = relationship("Supplier", back_populates="approval_history")
    administrator = relationship("User", foreign_keys=[changed_by])


class SupplierContact(Base):
    __tablename__ = "supplier_contacts"

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=False, index=True)
    contact_name = Column(String(150), nullable=False)
    first_name = Column(String(75), default="", nullable=False)
    last_name = Column(String(75), default="", nullable=False)
    designation = Column(String(100), default="", nullable=False)
    phone = Column(String(30), default="", nullable=False)
    email = Column(String(150), default="", nullable=False)
    alternate_phone = Column(String(30), default="", nullable=False)
    preferred_contact_method = Column(String(20), default="", nullable=False)
    is_primary = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    supplier = relationship("Supplier", back_populates="contacts")


class SupplierBusinessInfo(Base):
    __tablename__ = "supplier_business_info"
    __table_args__ = (
        Index("ix_supplier_business_info_supplier_id", "supplier_id"),
    )

    landline = Column(String(20), nullable=True)

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=False, unique=True)
    years_in_business = Column(Integer, default=0, nullable=False)
    certificate_of_incorporation = Column(String(255), default="", nullable=False)
    monthly_customers_count = Column(Integer, default=0, nullable=False)
    target_market = Column(String(255), default="", nullable=False)
    destinations_sold = Column(Text, default="", nullable=False)
    gst_tax_number = Column(String(100), default="", nullable=False)
    business_registration_number = Column(String(100), default="", nullable=False)
    trading_name = Column(String(150), default="", nullable=False)
    business_email = Column(String(150), default="", nullable=False)
    website_url = Column(String(255), default="", nullable=False)
    approval_status = Column(String(30), default="pending", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    supplier = relationship("Supplier", back_populates="business_info")


class SupplierVehicle(Base):
    __tablename__ = "supplier_vehicles"

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=False, index=True)
    make = Column(String(100), default="", nullable=False)
    model = Column(String(100), default="", nullable=False)
    vehicle_type = Column(String(75), default="", nullable=False)
    registration_number = Column(String(100), default="", nullable=False)
    year = Column(Integer, nullable=True)
    capacity = Column(Integer, nullable=True)
    fitness_certificate = Column(String(255), default="", nullable=False)
    insurance_document = Column(String(255), default="", nullable=False)
    vehicle_photos = Column(Text, default="", nullable=False)
    approval_status = Column(String(30), default="pending", nullable=False)
    rejection_reason = Column(String(255), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    supplier = relationship("Supplier", back_populates="vehicles")


class SupplierInvoicing(Base):
    __tablename__ = "supplier_invoicing"
    __table_args__ = (
        Index("ix_supplier_invoicing_supplier_id", "supplier_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=False, unique=True)
    contact_name = Column(String(150), default="", nullable=False)
    email = Column(String(150), default="", nullable=False)
    phone = Column(String(30), default="", nullable=False)
    preferred_payment_method = Column(String(30), default="", nullable=False)
    account_name = Column(String(150), default="", nullable=False)
    account_number = Column(String(100), default="", nullable=False)
    bank_name = Column(String(150), default="", nullable=False)
    bank_branch = Column(String(150), default="", nullable=False)
    swift_code = Column(String(50), default="", nullable=False)
    iban = Column(String(100), default="", nullable=False)
    # Bank country is deliberately separate from the billing country. A
    # supplier can be paid in a country other than their invoice address.
    bank_country_id = Column(Integer, ForeignKey("countries.id"), nullable=True)
    country_id = Column(Integer, ForeignKey("countries.id"), nullable=True)
    tax_number = Column(String(100), default="", nullable=False)
    billing_address = Column(Text, nullable=True)
    billing_city = Column(String(100), default="", nullable=False)
    billing_state = Column(String(100), default="", nullable=False)
    billing_postal_code = Column(String(30), default="", nullable=False)
    bank_edit_requested_at = Column(DateTime(timezone=True), nullable=True)
    bank_edit_unlocked_at = Column(DateTime(timezone=True), nullable=True)
    bank_edit_unlocked_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    supplier = relationship("Supplier", back_populates="invoicing")


class SupplierDocument(Base):
    __tablename__ = "supplier_documents"

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=False, index=True)
    document_type = Column(String(100), nullable=False)
    document_name = Column(String(150), nullable=False)
    file_path = Column(String(255), nullable=False)
    file_size = Column(Integer, default=0, nullable=False)
    mime_type = Column(String(100), default="", nullable=False)
    status = Column(String(20), default="pending", nullable=False)
    rejection_reason = Column(String(255), nullable=True)
    uploaded_at = Column(DateTime(timezone=True), server_default=func.now())
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_by = Column(Integer, ForeignKey("users.id"), nullable=True)

    supplier = relationship("Supplier", back_populates="documents")

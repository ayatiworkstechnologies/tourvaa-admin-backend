from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, Numeric, String, Text, Index
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (
        Index("ix_agents_agent_code", "agent_code"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    agent_code = Column(String(30), unique=True, nullable=True)
    agent_name = Column(String(150), nullable=False)
    agent_type = Column(String(75), default="", nullable=False)
    country_id = Column(Integer, ForeignKey("countries.id"), nullable=True, index=True)
    city_id = Column(Integer, ForeignKey("cities.id"), nullable=True, index=True)
    # The agency's accounting/settlement currency. This can differ from its
    # country default when an administrator explicitly selects one.
    currency = Column(String(10), nullable=True)
    years_in_operation = Column(Integer, default=0, nullable=False)
    status = Column(String(20), default="inactive", nullable=False, index=True)
    approval_status = Column(String(30), default="pending", nullable=False, index=True)
    rejection_reason = Column(String(255), nullable=True)
    admin_comments = Column(Text, nullable=True)
    pending_requirements = Column(Text, nullable=True)
    discount_type = Column(String(20), nullable=True)
    discount_value = Column(Numeric(12, 2, asdecimal=False), default=0, nullable=False)
    commission_request_type = Column(String(20), nullable=True)
    commission_request_value = Column(Numeric(12, 2, asdecimal=False), nullable=True)
    commission_request_status = Column(String(20), nullable=True, index=True)
    commission_requested_at = Column(DateTime(timezone=True), nullable=True)
    commission_reviewed_at = Column(DateTime(timezone=True), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    approved_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    rejected_at = Column(DateTime(timezone=True), nullable=True)
    rejected_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    # Set the first time the agent clicks "Yes" on the mandatory
    # commission-consent popup shown right after login (see
    # agent/layout.tsx and CommissionConsentModal). Null blocks document
    # upload / general portal access - see the gate in
    # routers/agents.py's document upload handler.
    commission_accepted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", foreign_keys=[user_id])
    country = relationship("Country")
    city = relationship("City")
    contacts = relationship("AgentContact", back_populates="agent", cascade="all, delete-orphan")
    business_info = relationship("AgentBusinessInfo", back_populates="agent", uselist=False, cascade="all, delete-orphan")
    invoicing = relationship("AgentInvoicing", back_populates="agent", uselist=False, cascade="all, delete-orphan")
    documents = relationship("AgentDocument", back_populates="agent", cascade="all, delete-orphan")


class AgentContact(Base):
    __tablename__ = "agent_contacts"

    id = Column(Integer, primary_key=True, index=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False, index=True)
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

    agent = relationship("Agent", back_populates="contacts")


class AgentBusinessInfo(Base):
    __tablename__ = "agent_business_info"
    __table_args__ = (
        Index("ix_agent_business_info_agent_id", "agent_id"),
    )

    landline = Column(String(20), nullable=True)
    landline_display = Column(String(60), nullable=True)

    id = Column(Integer, primary_key=True, index=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False, unique=True)
    years_in_business = Column(Integer, default=0, nullable=False)
    certificate_of_incorporation = Column(String(255), default="", nullable=False)
    monthly_customers_count = Column(Integer, default=0, nullable=False)
    target_market = Column(String(255), default="", nullable=False)
    destinations_sold = Column(Text, default="", nullable=False)
    iata_registration_number = Column(String(100), default="", nullable=False)
    gst_tax_number = Column(String(100), default="", nullable=False)
    trading_name = Column(String(150), default="", nullable=False)
    business_email = Column(String(150), default="", nullable=False)
    website_url = Column(String(255), default="", nullable=False)
    business_registration_number = Column(String(100), default="", nullable=False)
    approval_status = Column(String(30), default="pending", nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    agent = relationship("Agent", back_populates="business_info")


class AgentInvoicing(Base):
    __tablename__ = "agent_invoicing"
    __table_args__ = (
        Index("ix_agent_invoicing_agent_id", "agent_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False, unique=True)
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
    bsb_code = Column(String(20), default="", nullable=False)
    country_id = Column(Integer, ForeignKey("countries.id"), nullable=True)
    bank_country_id = Column(Integer, ForeignKey("countries.id"), nullable=True)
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

    agent = relationship("Agent", back_populates="invoicing")


class AgentDocument(Base):
    __tablename__ = "agent_documents"

    id = Column(Integer, primary_key=True, index=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False, index=True)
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

    agent = relationship("Agent", back_populates="documents")

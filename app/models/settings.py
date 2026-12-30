from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, Index
from sqlalchemy.sql import func

from app.database import Base


class AppSetting(Base):
    __tablename__ = "app_settings"
    __table_args__ = (
        Index("ix_app_settings_key", "key"),
    )

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(100), unique=True, nullable=False)
    value = Column(Text, nullable=True)
    label = Column(String(150), nullable=False)
    group = Column(String(80), default="general", nullable=False)
    is_public = Column(Boolean, default=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PaymentSetting(Base):
    __tablename__ = "payment_settings"
    __table_args__ = (
        Index("ix_payment_settings_provider_name", "provider_name"),
    )

    id = Column(Integer, primary_key=True, index=True)
    provider_name = Column(String(100), unique=True, nullable=False)
    is_enabled = Column(Boolean, default=False, nullable=False)
    public_key = Column(Text, nullable=True)
    secret_key = Column(Text, nullable=True)
    webhook_id = Column(String(150), nullable=True)
    # PayPal keeps isolated Sandbox and Live applications. The legacy
    # public_key/secret_key pair remains for backwards compatibility.
    sandbox_client_id = Column(Text, nullable=True)
    sandbox_secret = Column(Text, nullable=True)
    live_client_id = Column(Text, nullable=True)
    live_secret = Column(Text, nullable=True)
    surcharge_percentage = Column(String(20), default="0", nullable=False)
    mode = Column(String(20), default="test", nullable=False)
    last_test_status = Column(String(20), nullable=True)
    last_test_at = Column(DateTime(timezone=True), nullable=True)
    last_test_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ApiSetting(Base):
    __tablename__ = "api_settings"
    __table_args__ = (
        Index("ix_api_settings_api_name", "api_name"),
    )

    id = Column(Integer, primary_key=True, index=True)
    api_name = Column(String(100), unique=True, nullable=False)
    api_key = Column(Text, nullable=True)
    api_secret = Column(Text, nullable=True)
    api_url = Column(Text, nullable=True)
    is_enabled = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SmtpSetting(Base):
    __tablename__ = "smtp_settings"

    id = Column(Integer, primary_key=True, index=True)
    is_enabled = Column(Boolean, default=False, nullable=False)
    host = Column(String(255), nullable=True)
    port = Column(Integer, default=465, nullable=False)
    username = Column(String(255), nullable=True)
    password = Column(Text, nullable=True)
    from_name = Column(String(150), default="Tourvaa", nullable=False)
    from_email = Column(String(255), nullable=True)
    reply_to = Column(String(255), nullable=True)
    admin_notification_to = Column(Text, nullable=True)
    admin_notification_cc = Column(Text, nullable=True)
    admin_notification_bcc = Column(Text, nullable=True)
    use_ssl = Column(Boolean, default=True, nullable=False)
    use_starttls = Column(Boolean, default=False, nullable=False)
    timeout_seconds = Column(Integer, default=20, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

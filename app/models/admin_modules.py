from sqlalchemy import Boolean, Column, DateTime, Integer, String, Index
from sqlalchemy.sql import func

from app.database import Base


class AdminModule(Base):
    __tablename__ = "admin_modules"
    __table_args__ = (
        Index("ix_admin_modules_slug", "slug"),
    )

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    slug = Column(String(100), unique=True, nullable=False)
    description = Column(String(255), nullable=False, default="")
    is_active = Column(Boolean, default=True, nullable=False)
    is_system = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

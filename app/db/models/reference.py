"""Reference tables: departments and categories (schema.sql, spec 13)."""

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Department(Base):
    __tablename__ = "departments"

    department_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    jurisdiction_type: Mapped[str | None] = mapped_column(Text)
    jurisdiction_mapping: Mapped[str | None] = mapped_column(Text)
    contact_channel: Mapped[str | None] = mapped_column(Text)
    webhook_id: Mapped[str | None] = mapped_column(Text)
    active: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    service_scope: Mapped[str | None] = mapped_column(Text)
    contact_email_demo: Mapped[str | None] = mapped_column(Text)


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (CheckConstraint("sensitive = 0 OR auto_resolution_allowed = 0"),)

    category_id: Mapped[str] = mapped_column(Text, primary_key=True)
    category: Mapped[str] = mapped_column(Text)
    subcategory: Mapped[str | None] = mapped_column(Text)
    responsible_department_id: Mapped[str] = mapped_column(
        Text, ForeignKey("departments.department_id"), index=True
    )
    default_assignee: Mapped[str | None] = mapped_column(Text)
    sla_days: Mapped[int] = mapped_column(Integer)
    sensitive: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    identity_hiding: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    priority: Mapped[str | None] = mapped_column(Text)
    auto_resolution_allowed: Mapped[int] = mapped_column(Integer, server_default=text("0"))

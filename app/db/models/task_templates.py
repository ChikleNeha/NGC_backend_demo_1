"""Task templates (Extension E8 / addendum A6). Seeded demo data."""

from sqlalchemy import Boolean, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TaskTemplate(Base):
    __tablename__ = "task_templates"
    __table_args__ = (
        UniqueConstraint("category_id", "task_key", name="uq_task_templates_category_task_key"),
    )

    template_id: Mapped[str] = mapped_column(Text, primary_key=True)
    category_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    task_key: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    department_id: Mapped[str] = mapped_column(Text, nullable=False)
    is_required: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    depends_on: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )

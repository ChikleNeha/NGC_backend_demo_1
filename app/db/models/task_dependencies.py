"""Task dependencies (Extension E8 / addendum A6)."""

from sqlalchemy import CheckConstraint, ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TaskDependency(Base):
    __tablename__ = "task_dependencies"
    __table_args__ = (
        CheckConstraint("task_id <> depends_on_task_id", name="ck_task_dependencies_not_self"),
    )

    task_id: Mapped[str] = mapped_column(
        Text, ForeignKey("work_orders.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    depends_on_task_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("work_orders.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )

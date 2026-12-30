"""Task dependencies (Extension E8 / addendum A6)."""

from sqlalchemy import ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TaskDependency(Base):
    __tablename__ = "task_dependencies"

    task_id: Mapped[str] = mapped_column(
        Text, ForeignKey("work_orders.task_key", ondelete="CASCADE"), primary_key=True, index=True
    )
    depends_on_task_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("work_orders.task_key", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )

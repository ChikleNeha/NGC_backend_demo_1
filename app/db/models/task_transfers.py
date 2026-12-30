"""Task transfers (Extension E8 / addendum A6)."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TaskTransfer(Base):
    __tablename__ = "task_transfers"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('transferred','retained','completed')",
            name="ck_task_transfers_outcome",
        ),
    )

    transfer_id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(
        Text, ForeignKey("work_orders.task_key", ondelete="CASCADE"), index=True
    )
    from_dept: Mapped[str] = mapped_column(Text, nullable=False)
    to_department_id: Mapped[str] = mapped_column(
        Text, ForeignKey("departments.department_id", ondelete="CASCADE")
    )
    from_staff: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id", ondelete="CASCADE"), nullable=True
    )
    to_staff_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id", ondelete="CASCADE"), nullable=True
    )
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    progress_since_last: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

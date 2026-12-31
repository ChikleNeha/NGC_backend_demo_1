"""Task transfers (Extension E8 / addendum A6). Append only at the database level."""

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TaskTransfer(Base):
    __tablename__ = "task_transfers"
    __table_args__ = (
        CheckConstraint("outcome IN ('moved','blocked')", name="ck_task_transfers_outcome"),
    )

    transfer_id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(
        Text, ForeignKey("work_orders.id", ondelete="CASCADE"), index=True
    )
    from_department_id: Mapped[str] = mapped_column(Text, nullable=False)
    to_department_id: Mapped[str] = mapped_column(Text, nullable=False)
    from_staff_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    to_staff_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    reason_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    progress_since_last: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

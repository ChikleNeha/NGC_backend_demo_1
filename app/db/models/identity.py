"""Identity tables: citizens, staff, one time codes and sessions (spec 5)."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class Citizen(Base):
    __tablename__ = "citizens"
    __table_args__ = (CheckConstraint("preferred_language IN ('en','mr','hi')"),)

    citizen_id: Mapped[str] = mapped_column(Text, primary_key=True)
    phone_hash: Mapped[str] = mapped_column(Text, unique=True)
    phone_enc: Mapped[bytes] = mapped_column(LargeBinary)
    phone_key_id: Mapped[str] = mapped_column(Text)
    phone_last4: Mapped[str] = mapped_column(Text)
    email_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    email_key_id: Mapped[str | None] = mapped_column(Text)
    preferred_language: Mapped[str] = mapped_column(Text, server_default=text("'en'"))
    discreet_messages: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class StaffUser(Base):
    __tablename__ = "staff_users"
    __table_args__ = (CheckConstraint("role IN ('officer','admin')"),)

    staff_id: Mapped[str] = mapped_column(Text, primary_key=True)
    email_hash: Mapped[str] = mapped_column(Text, unique=True)
    email_enc: Mapped[bytes] = mapped_column(LargeBinary)
    email_key_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    active: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    is_triage: Mapped[bool] = mapped_column(Boolean, server_default=false())
    synthetic_demo: Mapped[bool] = mapped_column(Boolean, server_default=false())
    can_reveal_sealed: Mapped[bool] = mapped_column(Boolean, server_default=false())


class StaffDepartment(Base):
    __tablename__ = "staff_departments"
    __table_args__ = (Index("ix_staff_departments_department_id", "department_id"),)

    staff_id: Mapped[str] = mapped_column(
        Text, ForeignKey("staff_users.staff_id", ondelete="CASCADE"), primary_key=True
    )
    department_id: Mapped[str] = mapped_column(
        Text, ForeignKey("departments.department_id"), primary_key=True
    )


class OtpChallenge(Base):
    __tablename__ = "otp_challenges"
    __table_args__ = (
        CheckConstraint("subject_type IN ('citizen','staff')"),
        CheckConstraint("purpose IN ('file','track','signin','step_up')"),
        Index("ix_otp_challenges_subject", "subject_key", "created_at"),
    )

    challenge_id: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_type: Mapped[str] = mapped_column(Text)
    subject_key: Mapped[str] = mapped_column(Text)  # phone or email hash
    purpose: Mapped[str] = mapped_column(Text)
    code_hash: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    consumed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    ip_hash: Mapped[str | None] = mapped_column(Text)
    device_hash: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class AuthSession(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint("subject_type IN ('citizen','staff')"),
        CheckConstraint("remember = 0 OR device_hash IS NOT NULL"),
        CheckConstraint("transport IN ('cookie','bearer')", name="ck_sessions_transport"),
        Index("ix_sessions_subject", "subject_type", "subject_id"),
    )

    session_id: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_type: Mapped[str] = mapped_column(Text)
    subject_id: Mapped[str] = mapped_column(Text)
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    idle_expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    revoked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    device_hash: Mapped[str | None] = mapped_column(Text)
    remember: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    step_up_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    transport: Mapped[str] = mapped_column(Text, server_default=text("'cookie'"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class StaffRoleRequest(Base):
    """Dual-control request for granting or removing the admin role (spec 5.4)."""

    __tablename__ = "staff_role_requests"
    __table_args__ = (
        CheckConstraint(
            "requested_role IN ('officer','admin')",
            name="ck_staff_role_requests_role",
        ),
        CheckConstraint(
            "status IN ('pending','approved','denied','expired')",
            name="ck_staff_role_requests_status",
        ),
        CheckConstraint(
            "second_approver_id IS NULL OR second_approver_id <> requested_by",
            name="ck_staff_role_requests_distinct_approver",
        ),
        CheckConstraint(
            "status <> 'approved' OR second_approver_id IS NOT NULL",
            name="ck_staff_role_requests_approved_approver",
        ),
        CheckConstraint(
            "target_staff_id <> requested_by",
            name="ck_staff_role_requests_not_self",
        ),
        CheckConstraint(
            "requested_active IS NULL OR requested_role = 'admin'",
            name="ck_staff_role_requests_active_admin",
        ),
        Index("ix_staff_role_requests_target_status", "target_staff_id", "status"),
        Index("ix_staff_role_requests_status_expires", "status", "expires_at"),
    )

    request_id: Mapped[str] = mapped_column(Text, primary_key=True)
    target_staff_id: Mapped[str] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), nullable=False
    )
    requested_by: Mapped[str] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), nullable=False
    )
    requested_role: Mapped[str] = mapped_column(Text, nullable=False)
    requested_active: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    second_approver_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP, nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP, nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, nullable=True)


class StaffInvitation(Base):
    __tablename__ = "staff_invitations"
    __table_args__ = (
        CheckConstraint("role IN ('officer','admin')", name="ck_staff_invitations_role"),
        CheckConstraint(
            "role = 'admin' OR department_id IS NOT NULL",
            name="ck_staff_invitations_officer_department",
        ),
        Index("ix_staff_invitations_email_hash", "email_hash"),
        Index("ix_staff_invitations_department_id", "department_id"),
        Index("ix_staff_invitations_invited_by", "invited_by"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    email_hash: Mapped[str] = mapped_column(Text)
    email_enc: Mapped[bytes] = mapped_column(LargeBinary)
    email_key_id: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    department_id: Mapped[str | None] = mapped_column(Text, ForeignKey("departments.department_id"))
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    invited_by: Mapped[str] = mapped_column(Text, ForeignKey("staff_users.staff_id"))
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    accepted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)

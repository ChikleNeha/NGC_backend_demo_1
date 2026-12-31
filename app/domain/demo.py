"""Seed and reset commands for the synthetic demo (spec 14.7, 18.5).

The seed loads the organiser CSVs with the normal CSV ingest, then adds a demo layer
marked `synthetic_demo`: one demo duty officer per distinct default_assignee, rebased
history dates, scripted incident bursts, near-deadline cases and two multilingual
examples. The caller commits. Reset is refused in production.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, email_hash
from app.auth.otp import email_context
from app.config import Environment, Settings
from app.db.models import (
    Category,
    Complaint,
    Department,
    EscalationAssignment,
    IngestJob,
    PolicyDepartment,
    StaffDepartment,
    StaffUser,
    WorkOrder,
)
from app.domain.ingest import SYNTHETIC_ORIGIN, IngestKind, ingest_csv
from app.domain.masking import mask_text
from app.domain.policy import apply_snapshot, parse_snapshot
from app.domain.promises import create_promises
from app.domain.state_machine import Status
from app.domain.work_orders import (
    create_tasks_for_complaint,
    transfer_task,
    update_task_progress,
)

DEMO_PREFIX = "DEMO-"
BURST_SIZES = (4, 4, 3)
NEAR_DEADLINE_HOURS = (6, 12, 18)
PREFERRED_BURST_CATEGORIES = ("C003", "C008", "C009", "C006", "C004")
PREFERRED_NEAR_CATEGORIES = ("C003", "C008", "C009")
FALLBACK_PLACES = (
    ("Ardhapur", "Ardhapur Town"),
    ("Bhokar", "Bhokar Town"),
    ("Biloli", "Biloli Town"),
)
MULTILINGUAL_CASES = (
    (
        "DEMO-MULTILINGUAL-HI-001",
        "hi",
        "मेरे मोहल्ले में पानी की पाइपलाइन से पानी लीक हो रहा है।",
    ),
    (
        "DEMO-MULTILINGUAL-MR-001",
        "mr",
        "आमच्या परिसरात पाणीपुरवठ्याची पाईपलाईन गळत आहे.",
    ),
)
DATASET_PREFIXES = {
    IngestKind.DEPARTMENTS: "department_directory",
    IngestKind.CATEGORIES: "grievance_category_master",
    IngestKind.HISTORY: "mock_grievance_history",
}
EMPTY_LOCAL_RULES = b"\xef\xbb\xbfcategory_id,taluka,department_id,sla_days,require_review\r\n"
EMPTY_FIELDS = b"\xef\xbb\xbffield_id,prompt,type,constraint\r\n"


@dataclass(frozen=True)
class SeedReport:
    departments_ok: int
    departments_rejected: int
    categories_ok: int
    categories_rejected: int
    history_ok: int
    history_rejected: int
    demo_officers: int
    burst_complaints: int
    near_deadline_cases: int
    multilingual_cases: int
    rebased_by: timedelta


def require_non_production(settings: Settings) -> None:
    if settings.env is Environment.PRODUCTION:
        raise AppError(
            ErrorCode.FORBIDDEN,
            "Demo seed and reset are not allowed in production.",
        )


def dataset_files(directory: Path) -> dict[IngestKind, Path]:
    """Find the three organiser CSVs by their stable filename prefixes."""
    found: dict[IngestKind, Path] = {}
    for kind, prefix in DATASET_PREFIXES.items():
        matches = sorted(directory.glob(f"{prefix}*.csv"))
        if not matches:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                f"No {prefix}*.csv file found in {directory}.",
            )
        found[kind] = matches[0]
    return found


def _text_context(complaint_id: str) -> str:
    return f"complaints.text_original:{complaint_id}"


async def _rebase_history(db: AsyncSession, moment: datetime) -> timedelta:
    """Shift organiser history so its newest timestamp is now; keep relative spacing."""
    rows = (
        await db.execute(
            select(
                Complaint.filed_at,
                Complaint.status_changed_at,
                Complaint.resolved_at,
                Complaint.closed_at,
            ).where(
                Complaint.data_origin == SYNTHETIC_ORIGIN,
                Complaint.complaint_id.not_like(f"{DEMO_PREFIX}%"),
            )
        )
    ).all()
    moments: list[datetime] = [value for row in rows for value in row if value is not None]
    if not moments:
        return timedelta(0)
    shift = moment - max(moments)
    if shift:
        await db.execute(
            update(Complaint)
            .where(
                Complaint.data_origin == SYNTHETIC_ORIGIN,
                Complaint.complaint_id.not_like(f"{DEMO_PREFIX}%"),
            )
            .values(
                filed_at=Complaint.filed_at + shift,
                status_changed_at=Complaint.status_changed_at + shift,
                sla_due_at=Complaint.sla_due_at + shift,
                resolved_at=Complaint.resolved_at + shift,
                closed_at=Complaint.closed_at + shift,
            )
            .execution_options(synchronize_session=False)
        )
    return shift


async def _seed_demo_officers(
    db: AsyncSession, cipher: FieldCipher, settings: Settings
) -> dict[str, str]:
    """One officer per default_assignee value, named so routing picks them first."""
    categories = list(await db.scalars(select(Category).order_by(Category.category_id)))
    assignments: dict[str, set[str]] = {}
    for category in categories:
        if category.default_assignee:
            assignments.setdefault(category.default_assignee, set()).add(
                category.responsible_department_id
            )

    officers: dict[str, str] = {}
    for assignee in sorted(assignments):
        digest = hashlib.sha256(assignee.encode()).hexdigest()[:16].upper()
        staff_id = f"{DEMO_PREFIX}OFFICER-{digest}"
        email = f"demo-officer-{digest.lower()}@example.invalid"
        hashed = email_hash(settings.phone_pepper, email)
        officer = await db.scalar(
            select(StaffUser).where(
                (StaffUser.staff_id == staff_id) | (StaffUser.email_hash == hashed)
            )
        )
        if officer is None:
            sealed = cipher.encrypt(email, email_context(staff_id))
            officer = StaffUser(
                staff_id=staff_id,
                email_hash=hashed,
                email_enc=sealed.blob,
                email_key_id=sealed.key_id,
                name=assignee,
                role="officer",
                active=1,
                synthetic_demo=True,
            )
            db.add(officer)
            await db.flush()
        else:
            staff_id = officer.staff_id
            officer.name = assignee
            officer.synthetic_demo = True
            await db.flush()

        linked = set(
            await db.scalars(
                select(StaffDepartment.department_id).where(StaffDepartment.staff_id == staff_id)
            )
        )
        for department_id in sorted(assignments[assignee] - linked):
            db.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
        officers[assignee] = staff_id

    await db.flush()
    return officers


async def _ensure_demo_staff(
    db: AsyncSession,
    cipher: FieldCipher,
    settings: Settings,
    *,
    staff_id: str,
    name: str,
    email: str,
    department_id: str,
) -> str:
    hashed = email_hash(settings.phone_pepper, email)
    staff = await db.scalar(
        select(StaffUser).where((StaffUser.staff_id == staff_id) | (StaffUser.email_hash == hashed))
    )
    if staff is None:
        sealed = cipher.encrypt(email, email_context(staff_id))
        staff = StaffUser(
            staff_id=staff_id,
            email_hash=hashed,
            email_enc=sealed.blob,
            email_key_id=sealed.key_id,
            name=name,
            role="officer",
            active=1,
            synthetic_demo=True,
        )
        db.add(staff)
        await db.flush()
    else:
        staff_id = staff.staff_id
        staff.name = name
        staff.synthetic_demo = True
    linked = await db.scalar(
        select(StaffDepartment.department_id).where(
            StaffDepartment.staff_id == staff_id,
            StaffDepartment.department_id == department_id,
        )
    )
    if linked is None:
        db.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
    await db.flush()
    return staff_id


async def _seed_escalation_assignments(
    db: AsyncSession,
    cipher: FieldCipher,
    settings: Settings,
    policy_version_id: str,
    duty_officers: dict[str, str],
) -> None:
    """Seed level 0/1/2 assignments for every department in the active snapshot."""
    departments = list(
        await db.scalars(
            select(PolicyDepartment)
            .where(PolicyDepartment.policy_version_id == policy_version_id)
            .order_by(PolicyDepartment.department_id)
        )
    )
    duty_ids = set(duty_officers.values())
    for department in departments:
        department_id = department.department_id
        if (
            await db.scalar(
                select(EscalationAssignment).where(
                    EscalationAssignment.department_id == department_id,
                    EscalationAssignment.level == 0,
                )
            )
            is None
        ):
            linked = list(
                await db.scalars(
                    select(StaffDepartment.staff_id)
                    .where(StaffDepartment.department_id == department_id)
                    .order_by(StaffDepartment.staff_id)
                )
            )
            duty = next((staff_id for staff_id in linked if staff_id in duty_ids), None)
            if duty is None:
                digest = hashlib.sha256(f"DUTY:{department_id}".encode()).hexdigest()[:16].upper()
                duty = await _ensure_demo_staff(
                    db,
                    cipher,
                    settings,
                    staff_id=f"{DEMO_PREFIX}DUTY-{digest}",
                    name=f"{department.department_name} - Duty Officer (Demo)",
                    email=f"demo-duty-{digest.lower()}@example.invalid",
                    department_id=department_id,
                )
            db.add(EscalationAssignment(department_id=department_id, level=0, staff_id=duty))
        for level, label, prefix in (
            (1, "Supervisor", "SUPERVISOR"),
            (2, "Senior Officer", "SENIOR"),
        ):
            if (
                await db.scalar(
                    select(EscalationAssignment).where(
                        EscalationAssignment.department_id == department_id,
                        EscalationAssignment.level == level,
                    )
                )
                is not None
            ):
                continue
            digest = hashlib.sha256(f"{prefix}:{department_id}".encode()).hexdigest()[:16].upper()
            staff_id = await _ensure_demo_staff(
                db,
                cipher,
                settings,
                staff_id=f"{DEMO_PREFIX}{prefix}-{digest}",
                name=f"{department.department_name} - {label} (Demo)",
                email=f"demo-{prefix.lower()}-{digest.lower()}@example.invalid",
                department_id=department_id,
            )
            db.add(
                EscalationAssignment(department_id=department_id, level=level, staff_id=staff_id)
            )
    await db.flush()


async def _places(db: AsyncSession) -> list[tuple[str, str]]:
    rows = (
        await db.execute(
            select(Complaint.taluka, Complaint.locality)
            .where(
                Complaint.data_origin == SYNTHETIC_ORIGIN,
                Complaint.complaint_id.not_like(f"{DEMO_PREFIX}%"),
                Complaint.taluka.is_not(None),
                Complaint.locality.is_not(None),
                Complaint.taluka != "",
                Complaint.locality != "",
            )
            .distinct()
            .order_by(Complaint.taluka, Complaint.locality)
        )
    ).all()
    places = [(taluka, locality) for taluka, locality in rows if taluka and locality]
    for pair in FALLBACK_PLACES:
        if pair not in places:
            places.append(pair)
    return places


def _choose_categories(
    categories: list[Category], preferred: tuple[str, ...], count: int
) -> list[Category]:
    by_id = {category.category_id: category for category in categories}
    chosen = [
        by_id[category_id]
        for category_id in preferred
        if category_id in by_id and not by_id[category_id].sensitive
    ]
    for category in categories:
        if len(chosen) >= count:
            break
        if not category.sensitive and category not in chosen:
            chosen.append(category)
    if not chosen:
        chosen = categories[:1]
    return [chosen[index % len(chosen)] for index in range(count)]


async def _put_demo_case(
    db: AsyncSession,
    cipher: FieldCipher,
    *,
    complaint_id: str,
    language: str,
    complaint_text: str,
    category: Category,
    taluka: str,
    locality: str,
    status: Status,
    filed_at: datetime,
    resolved_at: datetime | None = None,
    closed_at: datetime | None = None,
    assigned_staff_id: str | None = None,
    policy_version_id: str | None = None,
) -> bool:
    """Insert one demo complaint and its promises if it is not already there."""
    existing = await db.get(Complaint, complaint_id)
    if existing is not None:
        if existing.data_origin != SYNTHETIC_ORIGIN:
            raise AppError(
                ErrorCode.CONFLICT,
                f"{complaint_id} is already used by a live complaint.",
            )
        await create_promises(
            db,
            complaint_id=complaint_id,
            language=existing.language,
            filed_at=existing.filed_at,
            sla_days=category.sla_days,
        )
        return False

    sealed = cipher.encrypt(complaint_text, _text_context(complaint_id))
    complaint = Complaint(
        complaint_id=complaint_id,
        public_id=complaint_id,
        language=language,
        input_mode="text",
        text_original_enc=sealed.blob,
        text_key_id=sealed.key_id,
        text_masked=mask_text(complaint_text),
        category_id=category.category_id,
        department_id=category.responsible_department_id,
        taluka=taluka,
        locality=locality,
        sensitive=int(category.sensitive),
        identity_hidden=int(category.identity_hiding),
        urgency=category.priority,
        status=status.value,
        status_changed_at=resolved_at or filed_at,
        assigned_staff_id=assigned_staff_id,
        sla_due_at=filed_at + timedelta(days=category.sla_days),
        filed_at=filed_at,
        resolved_at=resolved_at,
        closed_at=closed_at,
        data_origin=SYNTHETIC_ORIGIN,
        policy_version_id=policy_version_id,
    )
    db.add(complaint)
    await db.flush()
    await create_promises(
        db,
        complaint_id=complaint_id,
        language=language,
        filed_at=filed_at,
        sla_days=category.sla_days,
    )
    return True


async def _seed_bursts(
    db: AsyncSession,
    cipher: FieldCipher,
    categories: list[Category],
    places: list[tuple[str, str]],
    moment: datetime,
    policy_version_id: str,
) -> int:
    chosen = _choose_categories(categories, PREFERRED_BURST_CATEGORIES, len(BURST_SIZES))
    created = 0
    for burst_index, category in enumerate(chosen):
        taluka, locality = places[burst_index % len(places)]
        base = moment - timedelta(days=burst_index + 2, hours=1)
        for member in range(BURST_SIZES[burst_index % len(BURST_SIZES)]):
            filed_at = base + timedelta(minutes=15 * member)
            complaint_id = f"{DEMO_PREFIX}BURST-{burst_index + 1:02d}-{member + 1:02d}"
            label = category.subcategory or category.category
            await _put_demo_case(
                db,
                cipher,
                complaint_id=complaint_id,
                language="en",
                complaint_text=(
                    f"Demo incident burst {burst_index + 1}: {label} reported in "
                    f"{locality}, {taluka}. Several neighbours report the same problem."
                ),
                category=category,
                taluka=taluka,
                locality=locality,
                status=Status.SUBMITTED,
                filed_at=filed_at,
                policy_version_id=policy_version_id,
            )
            created += 1
    return created


async def _seed_near_deadline(
    db: AsyncSession,
    cipher: FieldCipher,
    categories: list[Category],
    places: list[tuple[str, str]],
    officers: dict[str, str],
    moment: datetime,
    policy_version_id: str,
) -> int:
    assignable = [
        category
        for category in categories
        if category.default_assignee and category.default_assignee in officers
    ]
    chosen = _choose_categories(
        assignable or categories, PREFERRED_NEAR_CATEGORIES, len(NEAR_DEADLINE_HOURS)
    )
    created = 0
    for index, category in enumerate(chosen):
        hours = NEAR_DEADLINE_HOURS[index % len(NEAR_DEADLINE_HOURS)]
        taluka, locality = places[(index + 3) % len(places)]
        filed_at = moment - timedelta(days=category.sla_days) + timedelta(hours=hours)
        label = category.subcategory or category.category
        assigned = officers.get(category.default_assignee or "")
        await _put_demo_case(
            db,
            cipher,
            complaint_id=f"{DEMO_PREFIX}DEADLINE-{index + 1:03d}",
            language="en",
            complaint_text=(
                f"Near-deadline demo case {index + 1}: {label} is still open in "
                f"{locality}, {taluka}."
            ),
            category=category,
            taluka=taluka,
            locality=locality,
            status=Status.IN_PROGRESS,
            filed_at=filed_at,
            assigned_staff_id=assigned,
            policy_version_id=policy_version_id,
        )
        created += 1
    return created


async def _seed_multilingual(
    db: AsyncSession,
    cipher: FieldCipher,
    categories: list[Category],
    places: list[tuple[str, str]],
    moment: datetime,
    policy_version_id: str,
) -> int:
    chosen = _choose_categories(categories, (), len(MULTILINGUAL_CASES))
    created = 0
    for index, (complaint_id, language, complaint_text) in enumerate(MULTILINGUAL_CASES):
        category = chosen[index % len(chosen)]
        taluka, locality = places[(index + 1) % len(places)]
        await _put_demo_case(
            db,
            cipher,
            complaint_id=complaint_id,
            language=language,
            complaint_text=complaint_text,
            category=category,
            taluka=taluka,
            locality=locality,
            status=Status.SUBMITTED,
            filed_at=moment - timedelta(hours=5 + index * 2),
            policy_version_id=policy_version_id,
        )
        created += 1
    return created


async def _seed_policy_v1(
    db: AsyncSession, files: dict[IngestKind, Path], cipher: FieldCipher
) -> str:
    snapshot = parse_snapshot(
        {
            "department_directory.csv": files[IngestKind.DEPARTMENTS].read_bytes(),
            "grievance_category_master.csv": files[IngestKind.CATEGORIES].read_bytes(),
            "local_rules.csv": EMPTY_LOCAL_RULES,
            "fields.csv": EMPTY_FIELDS,
        },
        version=1,
    )
    result = await apply_snapshot(db, snapshot, activated_by="system:seed", cipher=cipher)
    if result.rejected:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            "Policy V1 could not be activated: " + (result.errors[0].code if result.errors else ""),
        )
    return result.policy_version_id


async def _seed_burst_pipe_demo(
    db: AsyncSession,
    cipher: FieldCipher,
    categories: list[Category],
    places: list[tuple[str, str]],
    moment: datetime,
    policy_version_id: str,
) -> None:
    """Seed two C003 burst-pipe cases showing parallel, blocked and unblocked tasks.

    The full demo dataset has C003 with the seeded task templates. Smaller test datasets
    (TD-C1/TD-C2) have no C003 and therefore no extra complaints.
    """
    category = next((item for item in categories if item.category_id == "C003"), None)
    if category is None:
        return
    taluka, locality = places[0]

    cases = (
        (f"{DEMO_PREFIX}BURST-PIPE-001", 8, "blocked"),
        (f"{DEMO_PREFIX}BURST-PIPE-002", 6, "unblocked"),
    )
    for complaint_id, hours_ago, mode in cases:
        existing_tasks = int(
            await db.scalar(
                select(func.count())
                .select_from(WorkOrder)
                .where(WorkOrder.complaint_id == complaint_id)
            )
            or 0
        )
        await _put_demo_case(
            db,
            cipher,
            complaint_id=complaint_id,
            language="en",
            complaint_text=(
                "Demo burst pipe: water is flooding the lane and the road surface is"
                f" breaking in {locality}, {taluka}. Several households report the same leak."
            ),
            category=category,
            taluka=taluka,
            locality=locality,
            status=Status.IN_PROGRESS,
            filed_at=moment - timedelta(hours=hours_ago),
            policy_version_id=policy_version_id,
        )
        complaint = await db.get(Complaint, complaint_id)
        if complaint is None or existing_tasks:
            continue
        created = await create_tasks_for_complaint(
            db,
            complaint,
            actor_type="system",
            actor_id="demo:seed",
        )
        if not created:
            continue
        tasks = {
            task.task_key: task
            for task in await db.scalars(
                select(WorkOrder).where(WorkOrder.complaint_id == complaint_id)
            )
        }
        pipe = tasks.get("repair_pipe")
        light = tasks.get("inspect_light")
        if mode == "unblocked":
            if pipe is not None and pipe.status == "ready":
                await update_task_progress(
                    db,
                    task_id=pipe.id,
                    status="done",
                    actor_type="system",
                    actor_id="demo:seed",
                )
            if light is not None and light.status == "ready":
                await update_task_progress(
                    db,
                    task_id=light.id,
                    status="in_progress",
                    actor_type="system",
                    actor_id="demo:seed",
                )
            continue
        if pipe is None:
            continue
        # Show the hand-off loop stop: move the task out and try to send it straight back
        # without progress. The blocked attempt assigns the responsible senior officer.
        original_department = pipe.department_id
        target_department = await db.scalar(
            select(EscalationAssignment.department_id)
            .where(
                EscalationAssignment.department_id != original_department,
                EscalationAssignment.level == 2,
            )
            .order_by(EscalationAssignment.department_id)
            .limit(1)
        )
        if target_department is None:
            target_department = await db.scalar(
                select(Department.department_id)
                .where(Department.department_id != original_department)
                .order_by(Department.department_id)
                .limit(1)
            )
        if target_department is None:
            continue
        await transfer_task(
            db,
            task_id=pipe.id,
            to_department_id=target_department,
            actor_type="system",
            actor_id="demo:seed",
        )
        await transfer_task(
            db,
            task_id=pipe.id,
            to_department_id=original_department,
            actor_type="system",
            actor_id="demo:seed",
        )


async def seed_demo(
    db: AsyncSession,
    *,
    datasets_dir: Path,
    cipher: FieldCipher,
    settings: Settings,
    now: datetime | None = None,
) -> SeedReport:
    """Load organiser CSVs and add the synthetic demo layer. The caller commits."""
    require_non_production(settings)
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    files = dataset_files(datasets_dir)

    jobs: dict[IngestKind, IngestJob] = {}
    for kind in (IngestKind.DEPARTMENTS, IngestKind.CATEGORIES, IngestKind.HISTORY):
        path = files[kind]
        jobs[kind] = await ingest_csv(
            db,
            kind=kind,
            filename=path.name,
            data=path.read_bytes(),
            cipher=cipher,
            created_by=None,
        )

    policy_version_id = await _seed_policy_v1(db, files, cipher)
    shift = await _rebase_history(db, moment)
    officers = await _seed_demo_officers(db, cipher, settings)
    await _seed_escalation_assignments(db, cipher, settings, policy_version_id, officers)
    categories = list(await db.scalars(select(Category).order_by(Category.category_id)))
    if not categories:
        raise AppError(ErrorCode.VALIDATION_ERROR, "No categories were loaded from the CSV.")
    places = await _places(db)
    bursts = await _seed_bursts(db, cipher, categories, places, moment, policy_version_id)
    near = await _seed_near_deadline(
        db, cipher, categories, places, officers, moment, policy_version_id
    )
    multilingual = await _seed_multilingual(
        db, cipher, categories, places, moment, policy_version_id
    )
    await db.flush()

    await _seed_burst_pipe_demo(
        db,
        cipher,
        categories,
        places,
        moment,
        policy_version_id,
    )
    await db.flush()

    return SeedReport(
        departments_ok=jobs[IngestKind.DEPARTMENTS].rows_ok,
        departments_rejected=jobs[IngestKind.DEPARTMENTS].rows_rejected,
        categories_ok=jobs[IngestKind.CATEGORIES].rows_ok,
        categories_rejected=jobs[IngestKind.CATEGORIES].rows_rejected,
        history_ok=jobs[IngestKind.HISTORY].rows_ok,
        history_rejected=jobs[IngestKind.HISTORY].rows_rejected,
        demo_officers=int(
            await db.scalar(
                select(func.count())
                .select_from(StaffUser)
                .where(StaffUser.synthetic_demo.is_(True))
            )
            or 0
        ),
        burst_complaints=bursts,
        near_deadline_cases=near,
        multilingual_cases=multilingual,
        rebased_by=shift,
    )


async def reset_demo(
    db: AsyncSession,
    *,
    datasets_dir: Path,
    cipher: FieldCipher,
    settings: Settings,
    now: datetime | None = None,
) -> SeedReport:
    """Clear demo/operation data in non production, then seed it again."""
    require_non_production(settings)
    await db.execute(
        text(
            "TRUNCATE TABLE complaints, complaint_events, promises, historical_details,"
            " review_items, feedback, work_orders, task_dependencies, task_transfers,"
            " notifications, outbox,"
            " intake_sessions, ingest_jobs, idempotency_keys,"
            " policy_versions, information_requests, field_answers,"
            " escalation_events, escalation_assignments, automation_triggers,"
            " client_submissions, reply_reminders, incidents, incident_complaints,"
            " hotspot_proposals CASCADE"
        )
    )
    await db.execute(delete(StaffUser).where(StaffUser.synthetic_demo.is_(True)))
    await db.flush()
    return await seed_demo(
        db,
        datasets_dir=datasets_dir,
        cipher=cipher,
        settings=settings,
        now=now,
    )

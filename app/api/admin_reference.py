"""Admin reference data read and edit for departments and categories (spec 13, 14.7).

Public `/v1/reference/*` and the versioned policy snapshot stay untouched. Reads are
admin scoped; writes require `WRITE_REFERENCE` (admin + fresh step-up) and write one
safe audit event with ids and counts only.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import no_store
from app.api.deps import require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import Category, Department, PolicyVersion
from app.domain.audit import append_event
from app.domain.ingest import MAX_ID_LENGTH, MAX_SLA_DAYS
from app.domain.policy import invalidate_reference_cache

router = APIRouter(prefix="/v1/admin", tags=["admin"], dependencies=[Depends(no_store)])

AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
AdminWriter = Annotated[Principal, Depends(require(Permission.WRITE_REFERENCE))]
Db = Annotated[AsyncSession, Depends(get_db)]

Id = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_ID_LENGTH, pattern=r"^\S+$"
    ),
]
Text200 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


def _invalid(detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, detail)


def _reference_cache(request: Request) -> Any:
    clients = getattr(request.app.state, "redis_clients", None)
    if clients and len(clients) > 1:
        return clients[1]
    return None


class DepartmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    department_id: Id
    name: Text200
    jurisdiction_type: OptionalText | None = None
    jurisdiction_mapping: OptionalText | None = None
    contact_channel: OptionalText | None = None
    webhook_id: OptionalText | None = None
    active: bool = True
    service_scope: OptionalText | None = None
    contact_email_demo: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=254)] | None
    ) = None


class DepartmentBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[DepartmentIn] = Field(min_length=1, max_length=500)


class DepartmentOut(BaseModel):
    department_id: str
    name: str
    jurisdiction_type: str | None
    jurisdiction_mapping: str | None
    contact_channel: str | None
    webhook_id: str | None
    active: bool
    service_scope: str | None
    contact_email_demo: str | None


class DepartmentListOut(BaseModel):
    items: list[DepartmentOut]
    created: int
    updated: int


class CategoryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_id: Id
    category: Text200
    subcategory: OptionalText | None = None
    responsible_department_id: Id
    default_assignee: OptionalText | None = None
    sla_days: int = Field(ge=1, le=MAX_SLA_DAYS)
    sensitive: bool = False
    identity_hiding: bool = False
    priority: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)] | None
    ) = None
    auto_resolution_allowed: bool = False


class CategoryBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CategoryIn] = Field(min_length=1, max_length=500)


class CategoryOut(BaseModel):
    category_id: str
    category: str
    subcategory: str | None
    responsible_department_id: str
    default_assignee: str | None
    sla_days: int
    sensitive: bool
    identity_hiding: bool
    priority: str | None
    auto_resolution_allowed: bool


class CategoryListOut(BaseModel):
    items: list[CategoryOut]
    created: int
    updated: int


type DepartmentBody = DepartmentIn | list[DepartmentIn] | DepartmentBatch
type CategoryBody = CategoryIn | list[CategoryIn] | CategoryBatch


def _department_out(row: Department) -> DepartmentOut:
    return DepartmentOut(
        department_id=row.department_id,
        name=row.name,
        jurisdiction_type=row.jurisdiction_type,
        jurisdiction_mapping=row.jurisdiction_mapping,
        contact_channel=row.contact_channel,
        webhook_id=row.webhook_id,
        active=bool(row.active),
        service_scope=row.service_scope,
        contact_email_demo=row.contact_email_demo,
    )


def _category_out(row: Category) -> CategoryOut:
    return CategoryOut(
        category_id=row.category_id,
        category=row.category,
        subcategory=row.subcategory,
        responsible_department_id=row.responsible_department_id,
        default_assignee=row.default_assignee,
        sla_days=int(row.sla_days),
        sensitive=bool(row.sensitive),
        identity_hiding=bool(row.identity_hiding),
        priority=row.priority,
        auto_resolution_allowed=bool(row.auto_resolution_allowed),
    )


async def _active_version_id(db: AsyncSession) -> str | None:
    return await db.scalar(
        select(PolicyVersion.policy_version_id).where(PolicyVersion.status == "active").limit(1)
    )


@router.get("/departments", response_model=list[DepartmentOut])
async def list_departments(principal: AdminReader, db: Db) -> list[DepartmentOut]:
    rows = list(await db.scalars(select(Department).order_by(Department.department_id)))
    return [_department_out(row) for row in rows]


@router.put("/departments", response_model=DepartmentOut | DepartmentListOut)
async def upsert_departments(
    body: DepartmentBody,
    request: Request,
    principal: AdminWriter,
    db: Db,
) -> DepartmentOut | DepartmentListOut:
    single = isinstance(body, DepartmentIn)
    if isinstance(body, DepartmentIn):
        items = [body]
    elif isinstance(body, DepartmentBatch):
        items = list(body.items)
    else:
        items = list(body)
    if not items:
        raise _invalid("Provide at least one department.")

    existing = {
        row.department_id: row
        for row in await db.scalars(
            select(Department).where(Department.department_id.in_([i.department_id for i in items]))
        )
    }
    created = 0
    updated = 0
    outputs: list[DepartmentOut] = []
    seen: set[str] = set()
    for item in items:
        if item.department_id in seen:
            raise _invalid("Duplicate department_id in the request.")
        seen.add(item.department_id)
        row = existing.get(item.department_id)
        values = {
            "name": item.name,
            "jurisdiction_type": item.jurisdiction_type,
            "jurisdiction_mapping": item.jurisdiction_mapping,
            "contact_channel": item.contact_channel,
            "webhook_id": item.webhook_id,
            "active": int(item.active),
            "service_scope": item.service_scope,
            "contact_email_demo": item.contact_email_demo,
        }
        if row is None:
            row = Department(department_id=item.department_id, **values)
            db.add(row)
            existing[row.department_id] = row
            created += 1
        else:
            for key, value in values.items():
                setattr(row, key, value)
            updated += 1
        outputs.append(_department_out(row))

    active_version_id = await _active_version_id(db)
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="departments_updated",
        detail={
            "created": created,
            "updated": updated,
            "department_ids": [item.department_id for item in items],
        },
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.commit()
    await invalidate_reference_cache(_reference_cache(request), old_version_id=active_version_id)
    if single:
        return outputs[0]
    return DepartmentListOut(items=outputs, created=created, updated=updated)


@router.get("/categories", response_model=list[CategoryOut])
async def list_categories(principal: AdminReader, db: Db) -> list[CategoryOut]:
    rows = list(await db.scalars(select(Category).order_by(Category.category_id)))
    return [_category_out(row) for row in rows]


@router.put("/categories", response_model=CategoryOut | CategoryListOut)
async def upsert_categories(
    body: CategoryBody,
    request: Request,
    principal: AdminWriter,
    db: Db,
) -> CategoryOut | CategoryListOut:
    single = isinstance(body, CategoryIn)
    if isinstance(body, CategoryIn):
        items = [body]
    elif isinstance(body, CategoryBatch):
        items = list(body.items)
    else:
        items = list(body)
    if not items:
        raise _invalid("Provide at least one category.")

    existing = {
        row.category_id: row
        for row in await db.scalars(
            select(Category).where(Category.category_id.in_([i.category_id for i in items]))
        )
    }
    departments = set(await db.scalars(select(Department.department_id)))
    created = 0
    updated = 0
    outputs: list[CategoryOut] = []
    seen: set[str] = set()
    for item in items:
        if item.category_id in seen:
            raise _invalid("Duplicate category_id in the request.")
        seen.add(item.category_id)
        if item.sensitive and item.auto_resolution_allowed:
            raise _invalid("A sensitive category cannot allow auto resolution.")
        if item.responsible_department_id not in departments:
            raise _invalid("Unknown responsible_department_id.")
        row = existing.get(item.category_id)
        values = {
            "category": item.category,
            "subcategory": item.subcategory,
            "responsible_department_id": item.responsible_department_id,
            "default_assignee": item.default_assignee,
            "sla_days": item.sla_days,
            "sensitive": int(item.sensitive),
            "identity_hiding": int(item.identity_hiding),
            "priority": item.priority.lower() if item.priority else None,
            "auto_resolution_allowed": int(item.auto_resolution_allowed),
        }
        if row is None:
            row = Category(category_id=item.category_id, **values)
            db.add(row)
            existing[row.category_id] = row
            created += 1
        else:
            for key, value in values.items():
                setattr(row, key, value)
            updated += 1
        outputs.append(_category_out(row))

    active_version_id = await _active_version_id(db)
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="categories_updated",
        detail={
            "created": created,
            "updated": updated,
            "category_ids": [item.category_id for item in items],
        },
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.commit()
    await invalidate_reference_cache(_reference_cache(request), old_version_id=active_version_id)
    if single:
        return outputs[0]
    return CategoryListOut(items=outputs, created=created, updated=updated)

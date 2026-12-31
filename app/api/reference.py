"""Public reference lists for the citizen app (spec 20.2 C4). No authentication."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.staff_complaints import get_db
from app.db.models import Category, Complaint
from app.domain.policy import cached_active_categories

router = APIRouter(prefix="/v1/reference", tags=["reference"])
Db = Annotated[AsyncSession, Depends(get_db)]


class CategoryOut(BaseModel):
    category_id: str
    category: str
    subcategory: str | None


class LocalityOut(BaseModel):
    taluka: str
    locality: str


def _reference_cache(request: Request) -> Any:
    clients = getattr(request.app.state, "redis_clients", None)
    if clients and len(clients) > 1:
        return clients[1]
    return None


@router.get("/categories")
async def list_categories(request: Request, db: Db) -> list[dict[str, Any]]:
    """Active policy snapshot when one exists; old reference table as fallback."""
    _, payload = await cached_active_categories(db, _reference_cache(request))
    if payload is not None:
        return payload
    rows = await db.scalars(select(Category).order_by(Category.category_id))
    return [
        {
            "category_id": row.category_id,
            "category": row.category,
            "subcategory": row.subcategory,
        }
        for row in rows
    ]


@router.get("/localities")
async def list_localities(db: Db) -> list[LocalityOut]:
    """Only imported history, never live citizen input. An empty list is valid."""
    query = (
        select(Complaint.taluka, Complaint.locality)
        .where(
            Complaint.data_origin != "live",
            Complaint.taluka.is_not(None),
            Complaint.locality.is_not(None),
            Complaint.taluka != "",
            Complaint.locality != "",
        )
        .distinct()
        .order_by(Complaint.taluka, Complaint.locality)
    )
    rows = (await db.execute(query)).all()
    return [LocalityOut(taluka=taluka, locality=locality) for taluka, locality in rows]

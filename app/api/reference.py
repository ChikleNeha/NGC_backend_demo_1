"""Public reference lists for the citizen app (spec 20.2 C4). No authentication."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.staff_complaints import get_db
from app.db.models import Category, Complaint

router = APIRouter(prefix="/v1/reference", tags=["reference"])
Db = Annotated[AsyncSession, Depends(get_db)]


class CategoryOut(BaseModel):
    category_id: str
    category: str
    subcategory: str | None


class LocalityOut(BaseModel):
    taluka: str
    locality: str


@router.get("/categories")
async def list_categories(db: Db) -> list[CategoryOut]:
    rows = await db.scalars(select(Category).order_by(Category.category_id))
    return [
        CategoryOut(
            category_id=row.category_id,
            category=row.category,
            subcategory=row.subcategory,
        )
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

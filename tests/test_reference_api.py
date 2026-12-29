"""Public reference endpoints against a real Postgres (needs Docker)."""

from collections.abc import AsyncIterator

import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import reference
from app.api.errors import register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.db.models import Category, Complaint, Department

Sessions = async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture
async def client(db: Sessions) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(reference.router)

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def add_category(db: Sessions, name: str, subcategory: str | None) -> str:
    department_id, category_id = new_ulid(), new_ulid()
    async with db() as session:
        session.add(Department(department_id=department_id, name="Test department"))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category=name,
                subcategory=subcategory,
                responsible_department_id=department_id,
                sla_days=5,
                sensitive=1,
                priority="high",
            )
        )
        await session.commit()
    return category_id


async def add_history(
    db: Sessions, taluka: str | None, locality: str | None, origin: str = "synthetic_demo"
) -> None:
    async with db() as session:
        session.add(
            Complaint(
                complaint_id=new_ulid(),
                public_id=new_ulid(),
                language="en",
                input_mode="text",
                text_original_enc=b"x",
                text_key_id="v1",
                text_masked="x",
                status="closed",
                taluka=taluka,
                locality=locality,
                data_origin=origin,
            )
        )
        await session.commit()


async def test_categories_expose_only_public_fields(client: AsyncClient, db: Sessions) -> None:
    first = await add_category(db, "Water", "No supply")
    second = await add_category(db, "Roads", None)

    response = await client.get("/v1/reference/categories")
    assert response.status_code == 200
    items = response.json()
    by_id = {item["category_id"]: item for item in items}
    assert by_id[first] == {"category_id": first, "category": "Water", "subcategory": "No supply"}
    assert by_id[second] == {"category_id": second, "category": "Roads", "subcategory": None}
    assert all(set(item) == {"category_id", "category", "subcategory"} for item in items)
    for hidden in ("sensitive", "identity_hiding", "responsible_department_id", "sla_days"):
        assert hidden not in items[0]


async def test_localities_are_distinct_imported_pairs_only(
    client: AsyncClient, db: Sessions
) -> None:
    async with db() as session:
        await session.execute(delete(Complaint).where(Complaint.data_origin != "live"))
        await session.commit()

    await add_history(db, "Hingna", "Ward 4")
    await add_history(db, "Hingna", "Ward 4")  # duplicate collapses
    await add_history(db, "Hingna", "Live Ward", origin="live")  # never shown
    await add_history(db, "Hingna", None)  # incomplete pair is ignored
    await add_history(db, None, "Ward 4")

    response = await client.get("/v1/reference/localities")
    assert response.status_code == 200
    assert response.json() == [{"taluka": "Hingna", "locality": "Ward 4"}]
    for item in response.json():
        assert set(item) == {"taluka", "locality"}


async def test_empty_localities_is_a_valid_answer(client: AsyncClient, db: Sessions) -> None:
    async with db() as session:
        await session.execute(delete(Complaint).where(Complaint.data_origin != "live"))
        await session.commit()

    response = await client.get("/v1/reference/localities")
    assert response.status_code == 200
    assert response.json() == []

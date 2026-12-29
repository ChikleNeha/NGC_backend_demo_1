"""Durable trigger-once keys (Extensions E0).

`claim_trigger` inserts into `automation_triggers` with ON CONFLICT DO NOTHING and
returns whether this caller owns the trigger. It joins the caller's transaction and
never commits, so a failed action rolls its key back with the rest of the work.
"""

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AutomationTrigger
from app.domain.clock import real_now


async def claim_trigger(db: AsyncSession, dedupe_key: str) -> bool:
    statement = (
        insert(AutomationTrigger)
        .values(dedupe_key=dedupe_key, created_at=real_now())
        .on_conflict_do_nothing(index_elements=[AutomationTrigger.dedupe_key])
        .returning(AutomationTrigger.dedupe_key)
    )
    return await db.scalar(statement) is not None

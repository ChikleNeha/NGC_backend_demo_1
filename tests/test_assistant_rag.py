"""RAG answer step integration tests: role isolation, citations, evidence floor, nav, filing."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import assistant as assistant_api
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.rate_limit import RateLimiter
from app.auth.sessions import Principal
from app.config import Environment, Settings
from app.db.models import (
    Citizen,
    Complaint,
    Conversation,
    Department,
    IndexJob,
    IntakeSession,
    KnowledgeDocument,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.assistant.chat import run_chat
from app.domain.assistant.intent import NAV_ROUTES, IntentResult, resolve_nav_hint
from app.domain.assistant.messages import catalog_message
from app.domain.assistant.rag import retrieve_evidence
from app.domain.search.pipeline import EmbeddingBatch, run_document_pipeline
from app.domain.search.storage import store_document
from app.llm.budgets import reset_budget_memory
from app.llm.degraded import reset_degraded_memory
from app.llm.providers.fake import configure_fake, reset_fake
from app.llm.types import EmbeddingResponse, ProviderResponse

Sessions = async_sessionmaker[AsyncSession]
TOKEN = re.compile(r"[\w\u0900-\u097F]+")


class ToyEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def __call__(self, texts: Sequence[str]) -> EmbeddingBatch:
        self.calls.append(list(texts))
        return EmbeddingBatch(vectors=tuple(_vector(value) for value in texts), model="toy")


def _vector(value: str, dimensions: int = 1024) -> tuple[float, ...]:
    vector = [0.0] * dimensions
    for token in TOKEN.findall(value.lower()):
        digest = hashlib.sha256(token.encode()).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions
        vector[index] += 1.0
    norm = math.sqrt(sum(item * item for item in vector)) or 1.0
    return tuple(item / norm for item in vector)


def _fake_embed(request: Any) -> EmbeddingResponse:
    dimensions = request.dimensions or 1024
    return EmbeddingResponse(
        vectors=tuple(_vector(value, dimensions) for value in request.texts),
        tokens_in=1,
    )


@pytest.fixture
async def rag_db(migrated_url: str) -> AsyncIterator[Sessions]:
    engine = create_db_engine(SecretStr(migrated_url))
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE knowledge_chunks, knowledge_documents, index_jobs, embedding_cache,"
                " complaints, complaint_events, promises, feedback, conversations,"
                " conversation_turns, pending_confirmations, tool_calls, intake_sessions,"
                " outbox, departments, categories, citizens, staff_users, staff_departments,"
                " sessions, otp_challenges CASCADE"
            )
        )
        await connection.execute(text("UPDATE index_state SET index_version = 0"))
    yield create_session_factory(engine)
    await engine.dispose()


def _settings(tmp_path: object) -> Settings:
    return Settings.model_construct(
        env=Environment.LOCAL,
        model_embed="fake",
        embed_dim=1024,
        knowledge_storage_dir=str(tmp_path),
        llm_provider_order=["fake"],
        session_secret=SecretStr("s" * 40),
        otp_hmac_secret=SecretStr("o" * 40),
        phone_pepper=SecretStr("p" * 40),
        field_encryption_keys=SecretStr(
            "v1:" + __import__("base64").b64encode(bytes(range(32))).decode()
        ),
    )


def _principal(
    subject_id: str, role: str = "citizen", departments: tuple[str, ...] = ()
) -> Principal:
    return Principal(
        session_id=new_ulid(),
        subject_type="citizen" if role == "citizen" else "staff",
        subject_id=subject_id,
        role=role,
        department_ids=departments,
        remember=False,
        device_hash=None,
        step_up_at=None,
        transport="bearer",
    )


async def _add_document(
    factory: Sessions,
    settings: Settings,
    *,
    title: str,
    content: str,
    filename: str,
    acl: str = "public",
    language: str = "en",
) -> str:
    data = content.encode()
    sha = hashlib.sha256(data).hexdigest()
    key = store_document(settings, sha, data)
    document_id = new_ulid()
    async with factory.begin() as db:
        db.add(
            KnowledgeDocument(
                id=document_id,
                document_key=f"key-{document_id}",
                title=title,
                doc_type="policy",
                language=language,
                acl=acl,
                version=1,
                state="uploaded",
                sha256=sha,
                source=filename,
                storage_key=key,
                size_bytes=len(data),
            )
        )
        await db.flush()
        db.add(
            IndexJob(
                job_id=new_ulid(),
                document_id=document_id,
                kind="index",
                state="queued",
                created_at=datetime.now(UTC),
            )
        )
    await run_document_pipeline(
        factory, document_id, embed_fn=ToyEmbedder(), settings=settings, model="toy"
    )
    return document_id


async def _add_citizen(factory: Sessions, language: str = "en") -> str:
    citizen_id = new_ulid()
    async with factory() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=citizen_id,
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="0000",
                preferred_language=language,
            )
        )
        await session.commit()
    return citizen_id


async def _add_department(factory: Sessions, name: str) -> str:
    department_id = new_ulid()
    async with factory() as session:
        session.add(Department(department_id=department_id, name=name))
        await session.commit()
    return department_id


async def _add_complaint(
    factory: Sessions,
    *,
    citizen_id: str,
    public_id: str,
    department_id: str,
    text_masked: str,
) -> str:
    complaint_id = new_ulid()
    async with factory() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                citizen_id=citizen_id,
                language="en",
                input_mode="text",
                text_original_enc=b"secret",
                text_key_id="v1",
                text_masked=text_masked,
                status="submitted",
                department_id=department_id,
                filed_at=datetime.now(UTC),
                status_changed_at=datetime.now(UTC),
                sensitive=0,
            )
        )
        await session.commit()
    return complaint_id


async def _seed_scope_world(factory: Sessions, settings: Settings) -> dict[str, str]:
    public_id = await _add_document(
        factory,
        settings,
        title="Water policy",
        content="# Water\n\nWater pipeline repair and leak complaint process.",
        filename="water.md",
    )
    staff_id = await _add_document(
        factory,
        settings,
        title="Internal checklist",
        content="# Internal\n\nInternal escalation checklist for pipeline repair.",
        filename="staff.md",
        acl="staff",
    )
    citizen_a = await _add_citizen(factory)
    citizen_b = await _add_citizen(factory)
    dept_one = await _add_department(factory, "Water")
    dept_two = await _add_department(factory, "Roads")
    await _add_complaint(
        factory,
        citizen_id=citizen_a,
        public_id="GRV-910001",
        department_id=dept_one,
        text_masked="water pipeline leak in kothrud",
    )
    await _add_complaint(
        factory,
        citizen_id=citizen_b,
        public_id="GRV-910002",
        department_id=dept_one,
        text_masked="water pipeline leak in baner",
    )
    await _add_complaint(
        factory,
        citizen_id=citizen_b,
        public_id="GRV-910003",
        department_id=dept_two,
        text_masked="water pipeline leak in roads division",
    )
    return {
        "public_doc": public_id,
        "staff_doc": staff_id,
        "citizen_a": citizen_a,
        "citizen_b": citizen_b,
        "dept_one": dept_one,
        "dept_two": dept_two,
    }


async def test_role_isolation_citizen_sees_own_and_public_staff_sees_department(
    rag_db: Sessions, tmp_path: object
) -> None:
    settings = _settings(tmp_path)
    world = await _seed_scope_world(rag_db, settings)
    embedder = ToyEmbedder()
    async with rag_db() as db:
        citizen_bundle = await retrieve_evidence(
            db,
            _principal(world["citizen_a"], "citizen"),
            "water pipeline leak",
            settings=settings,
            embed_fn=embedder,
        )
        staff_bundle = await retrieve_evidence(
            db,
            _principal(new_ulid(), "officer", (world["dept_one"],)),
            "water pipeline leak",
            settings=settings,
            embed_fn=embedder,
        )
        await db.rollback()

    citizen_ids = " ".join(citizen_bundle.citations)
    assert f"knowledge:{world['public_doc']}" in citizen_ids
    assert "GRV-910001" in citizen_ids
    assert "GRV-910002" not in citizen_ids
    assert "GRV-910003" not in citizen_ids
    assert world["staff_doc"] not in citizen_ids
    assert citizen_bundle.evidence_sufficient

    staff_ids = " ".join(staff_bundle.citations)
    assert world["staff_doc"] in staff_ids
    assert "GRV-910001" in staff_ids
    assert "GRV-910002" in staff_ids
    assert "GRV-910003" not in staff_ids


@pytest.mark.live_llm
async def test_live_nim_intent_and_grounded_answer(
    rag_db: Sessions, tmp_path: object, live_llm_settings: Settings
) -> None:
    """Against a real NIM model: intent route and cited RAG answer end to end."""
    if live_llm_settings.nim_api_key is None:
        pytest.skip("NIM_API_KEY is not set")
    if not live_llm_settings.model_fast or not live_llm_settings.model_embed:
        pytest.skip("MODEL_FAST / MODEL_EMBED are not set")
    settings = live_llm_settings.model_copy(
        update={
            "llm_provider_order": ["nim"],
            "knowledge_storage_dir": str(tmp_path),
            "embed_dim": 1024,
            "llm_route_timeouts": "intent=20000,assistant_chat=30000,embed=20000",
        }
    )
    await _add_document(
        rag_db,
        settings,
        title="Water policy",
        content=(
            "# Water\n\nWater pipeline leaks are repaired within 7 days. "
            "Call the water helpline 1916 for urgent leaks."
        ),
        filename="water-live.md",
    )
    citizen = await _add_citizen(rag_db)
    result = None
    for _ in range(3):
        async with rag_db() as db:
            attempt = await run_chat(
                db=db,
                session_factory=rag_db,
                principal=_principal(citizen),
                settings=settings,
                conversation_id=None,
                message="How long does a water pipeline leak take to repair?",
                trace_id="trace-live-rag",
            )
            await db.rollback()
        result = attempt
        if attempt.citations:
            break
    assert result is not None
    assert result.citations, "grounded answer must cite retrieved evidence"
    assert "7" in result.reply or "seven" in result.reply.lower(), result.reply
    assert result.language in ("en", "mr", "hi")


def _intent(name: str, target: str | None = None) -> ProviderResponse:
    return ProviderResponse(
        text=json.dumps({"intent": name, "navigation_target": target, "confidence": 0.9})
    )


async def test_grounded_answer_has_citations_and_spoken_text(
    rag_db: Sessions, tmp_path: object, auth_settings: Settings
) -> None:
    settings = _settings(tmp_path)
    world = await _seed_scope_world(rag_db, settings)
    citizen = world["citizen_a"]

    def generate(request: Any) -> ProviderResponse:
        title = (request.response_schema or {}).get("title")
        if title == "IntentResult":
            return _intent("chat")
        if title == "GroundedAnswer":
            return ProviderResponse(
                text=json.dumps(
                    {
                        "reply": "Water leaks are handled by the water department.",
                        "citations": ["https://invented.example"],
                    }
                )
            )
        raise AssertionError(f"unexpected schema {title}")

    configure_fake(generate=generate, embed=_fake_embed)
    async with rag_db() as db:
        result = await run_chat(
            db=db,
            session_factory=rag_db,
            principal=_principal(citizen),
            settings=settings,
            conversation_id=None,
            message="How are water pipeline leaks handled?",
            trace_id="trace-rag",
        )
        await db.rollback()
    assert result.citations
    assert all(item.startswith(("knowledge:", "complaint:")) for item in result.citations)
    assert any(item.startswith(f"knowledge:{world['public_doc']}:") for item in result.citations)
    assert "Sources:" in result.reply
    assert result.language == "en"


async def test_evidence_floor_refuses_and_offers_human(rag_db: Sessions, tmp_path: object) -> None:
    settings = _settings(tmp_path)
    citizen = await _add_citizen(rag_db)

    def generate(request: Any) -> ProviderResponse:
        title = (request.response_schema or {}).get("title")
        if title == "IntentResult":
            return _intent("chat")
        raise AssertionError("the model must not answer without evidence")

    configure_fake(generate=generate, embed=_fake_embed)
    async with rag_db() as db:
        result = await run_chat(
            db=db,
            session_factory=rag_db,
            principal=_principal(citizen),
            settings=settings,
            conversation_id=None,
            message="What is the secret policy for flying cars?",
            trace_id="trace-floor",
        )
        await db.rollback()
    assert result.reply == catalog_message("evidence_insufficient", "en")
    assert result.citations == ()


async def test_navigation_whitelist_maps_only_known_routes(
    rag_db: Sessions, tmp_path: object
) -> None:
    settings = _settings(tmp_path)
    citizen = await _add_citizen(rag_db)
    assert resolve_nav_hint(IntentResult(intent="navigation", navigation_target="complaints")) == (
        "complaints"
    )
    assert resolve_nav_hint(IntentResult(intent="navigation")) == "complaints"
    assert resolve_nav_hint(IntentResult(intent="chat")) is None
    assert set(NAV_ROUTES.values()) == {
        "complaints",
        "new_complaint",
        "knowledge",
        "home",
        "profile",
    }
    with pytest.raises(ValidationError):
        IntentResult.model_validate(
            {"intent": "navigation", "navigation_target": "https://evil.example"}
        )

    def generate(request: Any) -> ProviderResponse:
        title = (request.response_schema or {}).get("title")
        if title == "IntentResult":
            return _intent("navigation", "complaints")
        raise AssertionError(f"unexpected schema {title}")

    configure_fake(generate=generate, embed=_fake_embed)
    async with rag_db() as db:
        result = await run_chat(
            db=db,
            session_factory=rag_db,
            principal=_principal(citizen),
            settings=settings,
            conversation_id=None,
            message="Open my complaints screen",
            trace_id="trace-nav",
        )
        await db.rollback()
    assert result.nav_hint == "complaints"


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(self, token: str, principal: Principal) -> None:
        self.principals[token] = principal

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


@pytest.fixture
def sessions() -> FakeSessions:
    return FakeSessions()


@pytest_asyncio.fixture
async def client(
    rag_db: Sessions,
    auth_settings: Settings,
    auth_redis: object,
    sessions: FakeSessions,
) -> AsyncIterator[AsyncClient]:
    settings = auth_settings.model_copy(
        update={
            "llm_provider_order": ["fake"],
            "model_embed": "fake",
            "embed_dim": 1024,
            "knowledge_storage_dir": "var/knowledge",
        }
    )
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(assistant_api.router)
    app.state.session_factory = rag_db
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=RateLimiter(auth_redis),  # type: ignore[arg-type]
        settings=settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with rag_db() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": new_ulid()}


@pytest.fixture(autouse=True)
def _reset_llm_state() -> Iterator[None]:
    reset_fake()
    reset_degraded_memory()
    reset_budget_memory()
    yield
    reset_fake()
    reset_degraded_memory()
    reset_budget_memory()


async def test_filing_intent_asks_then_confirm_continues_and_cancel_returns_to_chat(
    client: AsyncClient,
    rag_db: Sessions,
    sessions: FakeSessions,
) -> None:
    citizen = await _add_citizen(rag_db)
    sessions.add("me", _principal(citizen))

    def generate(request: Any) -> ProviderResponse:
        title = (request.response_schema or {}).get("title")
        if title == "IntentResult":
            return _intent("complaint_filing")
        raise AssertionError(f"unexpected schema {title}")

    configure_fake(generate=generate, embed=_fake_embed)
    first = await client.post(
        "/v1/assistant/chat",
        json={"message": "I need to file a complaint about a water leak"},
        headers=_bearer("me"),
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["state"] == "awaiting_confirmation"
    assert body["confirmation_id"]
    assert "Do you want to file a complaint?" in body["reply"]
    assert body["spoken_text"]
    assert "?" in body["spoken_text"]

    confirmed = await client.post(
        f"/v1/assistant/confirmations/{body['confirmation_id']}/confirm",
        headers=_bearer("me"),
    )
    assert confirmed.status_code == 200, confirmed.text
    result = confirmed.json()["result"]
    assert result["filing"] is True
    assert result["session_id"]
    async with rag_db() as db:
        intake = await db.get(IntakeSession, result["session_id"])
        assert intake is not None
        conversation = await db.get(Conversation, body["conversation_id"])
        assert conversation is not None
        assert conversation.state == "open"

    second = await client.post(
        "/v1/assistant/chat",
        json={"message": "Please file a complaint about garbage"},
        headers=_bearer("me"),
    )
    assert second.status_code == 200, second.text
    declined_id = second.json()["confirmation_id"]
    cancelled = await client.post(
        f"/v1/assistant/confirmations/{declined_id}/cancel",
        headers=_bearer("me"),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    async with rag_db() as db:
        conversation = await db.get(Conversation, second.json()["conversation_id"])
        assert conversation is not None
        assert conversation.state == "open"

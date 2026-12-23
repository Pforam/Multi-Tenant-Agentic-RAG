from types import SimpleNamespace

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from app.api.agent import get_anthropic_client_factory
from app.config import get_settings
from app.database.models import Tenant
from app.database.session import create_engine_and_sessionmaker
from app.main import app
from app.services.agent_service import INSUFFICIENT_SENTINEL

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


def _make_usage(
    inp: int = 120, out: int = 35, cache_write: int = 0, cache_read: int = 0
) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=inp,
        output_tokens=out,
        cache_creation_input_tokens=cache_write,
        cache_read_input_tokens=cache_read,
    )


class _FakeMessages:
    def __init__(self, script: list[SimpleNamespace]):
        self._script = list(script)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self._script:
            raise AssertionError("FakeAnthropic received more API calls than scripted.")
        return self._script.pop(0)


class _FakeAnthropicClient:
    def __init__(self, script: list[SimpleNamespace]):
        self.messages = _FakeMessages(script)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest_asyncio.fixture
async def api_client(monkeypatch: pytest.MonkeyPatch):
    """HTTPX AsyncClient wired to live DB/Redis with isolated settings and cleanup."""
    settings = get_settings()
    monkeypatch.setattr(settings, "master_encryption_key", "test-master-byok-key-9876543210")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    monkeypatch.setattr(settings, "platform_admin_password", TEST_PLATFORM_PASSWORD)

    owner_engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    app_engine, app_factory = create_engine_and_sessionmaker(settings.database_url)
    redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)

    app.state.db_engine = app_engine
    app.state.db_session_factory = app_factory
    app.state.redis_client = redis_client

    async with owner_factory() as db:
        ast_row = (await db.execute(select(Tenant).where(Tenant.code == "COMP003"))).scalar_one()
        orig_state = (
            ast_row.id,
            ast_row.anthropic_api_key_encrypted,
            ast_row.anthropic_api_key_hint,
            ast_row.anthropic_api_key_updated_at,
        )

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, owner_factory
    finally:
        app.dependency_overrides.pop(get_anthropic_client_factory, None)
        async with owner_factory() as db, db.begin():
            await db.execute(
                text(
                    "UPDATE org_admin_schema.tenants "
                    "SET anthropic_api_key_encrypted = :enc, "
                    "    anthropic_api_key_hint = :hint, "
                    "    anthropic_api_key_updated_at = :upd "
                    "WHERE id = :id"
                ),
                {
                    "id": orig_state[0],
                    "enc": orig_state[1],
                    "hint": orig_state[2],
                    "upd": orig_state[3],
                },
            )
        await redis_client.aclose()
        await app_engine.dispose()
        await owner_engine.dispose()


async def _login(
    client: AsyncClient,
    tenant_code: str | None,
    employee_code: str,
    password: str = "Password123!",
) -> dict:
    payload: dict[str, str] = {
        "employee_code": employee_code,
        "password": password,
    }
    if tenant_code is not None:
        payload["tenant_code"] = tenant_code
    res = await client.post("/api/auth/login", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_byok_config_rbac_encryption_and_delete(
    api_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content Admin manages masked BYOK keys; Platform Operator/employees get 403."""
    client, owner_factory = api_client
    settings = get_settings()
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    mgr = await _login(client, "COMP003", "AST_MGR")

    # 1. Platform Operator and regular employees cannot read, write, or delete the BYOK key
    for token in (platform_admin["access_token"], mgr["access_token"]):
        assert (
            await client.get("/api/agent/config/api-key", headers=_headers(token))
        ).status_code == 403
        assert (
            await client.put(
                "/api/agent/config/api-key",
                headers=_headers(token),
                json={"api_key": "sk-ant-api03-unauthorized-9988"},
            )
        ).status_code == 403
        assert (
            await client.delete("/api/agent/config/api-key", headers=_headers(token))
        ).status_code == 403

    # 2. Missing/short MASTER_ENCRYPTION_KEY blocks storing plaintext keys with HTTP 503
    orig_master = settings.master_encryption_key
    monkeypatch.setattr(settings, "master_encryption_key", "short")
    no_master_res = await client.put(
        "/api/agent/config/api-key",
        headers=_headers(cadmin["access_token"]),
        json={"api_key": "sk-ant-api03-asteron-secret-4321"},
    )
    assert no_master_res.status_code == 503
    monkeypatch.setattr(settings, "master_encryption_key", orig_master)

    # 3. Content Admin saves key -> encrypted in DB, masked in API response
    sample_key = "sk-ant-api03-asteron-secret-4321"
    put_res = await client.put(
        "/api/agent/config/api-key",
        headers=_headers(cadmin["access_token"]),
        json={"api_key": sample_key},
    )
    assert put_res.status_code == 200, put_res.text
    put_body = put_res.json()
    assert put_body["configured"] is True
    assert put_body["key_hint"] == "sk-ant...4321"
    assert put_body["using_env_fallback"] is False
    assert sample_key not in put_res.text

    async with owner_factory() as db:
        ast_row = (await db.execute(select(Tenant).where(Tenant.code == "COMP003"))).scalar_one()
        assert ast_row.anthropic_api_key_encrypted is not None
        assert ast_row.anthropic_api_key_encrypted != sample_key
        assert ast_row.anthropic_api_key_hint == "sk-ant...4321"

    get_res = await client.get(
        "/api/agent/config/api-key",
        headers=_headers(cadmin["access_token"]),
    )
    assert get_res.status_code == 200
    assert get_res.json()["configured"] is True
    assert sample_key not in get_res.text

    # 4. Content Admin clears key -> status returns unconfigured
    del_res = await client.delete(
        "/api/agent/config/api-key",
        headers=_headers(cadmin["access_token"]),
    )
    assert del_res.status_code == 200
    assert del_res.json()["configured"] is False
    assert del_res.json()["key_hint"] is None


@pytest.mark.asyncio
async def test_agent_ask_endpoint_uses_tenant_byok_and_enforces_rls(api_client) -> None:
    """POST /api/agent/ask decrypts BYOK key, blocks Platform Operator/other tenant, runs RLS."""
    client, _ = api_client
    settings = get_settings()
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    fin = await _login(client, "COMP003", "AST_FIN")
    kova_lead = await _login(client, "COMP001", "KOVA_LEAD")

    sample_key = "sk-ant-api03-live-byok-demo-7788"
    put_res = await client.put(
        "/api/agent/config/api-key",
        headers=_headers(cadmin["access_token"]),
        json={"api_key": sample_key},
    )
    assert put_res.status_code == 200, put_res.text

    seen_keys: list[str] = []
    clients_queue: list[_FakeAnthropicClient] = []

    def _factory_override():
        def _build(api_key: str) -> _FakeAnthropicClient:
            seen_keys.append(api_key)
            return clients_queue.pop(0)

        return _build

    app.dependency_overrides[get_anthropic_client_factory] = _factory_override

    # 1. Platform Operator blocked from asking questions (403)
    assert (
        await client.post(
            "/api/agent/ask",
            headers=_headers(platform_admin["access_token"]),
            json={"question": "What are the LOTO safety steps?"},
        )
    ).status_code == 403

    # 2. Kova has no BYOK key and no .env fallback -> HTTP 503 (Asteron key does not leak)
    kova_res = await client.post(
        "/api/agent/ask",
        headers=_headers(kova_lead["access_token"]),
        json={"question": "What does NIST SP 800-207 cover?"},
    )
    assert kova_res.status_code == 503
    assert seen_keys == []

    # 3. Asteron Content Admin gets decrypted key + real COMP003 LOTO citations
    cadmin_client = _FakeAnthropicClient(
        [
            SimpleNamespace(
                stop_reason="tool_use",
                content=[
                    SimpleNamespace(
                        type="tool_use",
                        id="toolu_loto",
                        name="search_documents",
                        input={
                            "query": "Asteron Industrial Safety LOTO",
                            "search_mode": "hybrid",
                            "top_k": 3,
                        },
                    )
                ],
                usage=_make_usage(200, 30, cache_write=150),
            ),
            SimpleNamespace(
                stop_reason="end_turn",
                content=[SimpleNamespace(type="text", text='["S1"]')],
                usage=_make_usage(250, 10),
            ),
            SimpleNamespace(
                stop_reason="end_turn",
                content=[
                    SimpleNamespace(
                        type="text",
                        text="Follow the LOTO isolation procedure before servicing [S1].",
                    )
                ],
                usage=_make_usage(300, 40, cache_read=150),
            ),
        ]
    )
    clients_queue.append(cadmin_client)
    ask_res = await client.post(
        "/api/agent/ask",
        headers=_headers(cadmin["access_token"]),
        json={"question": "What are the LOTO safety steps?", "top_k": 3},
    )
    assert ask_res.status_code == 200, ask_res.text
    body = ask_res.json()
    assert seen_keys == [sample_key]
    assert cadmin_client.closed is True
    assert body["insufficient_context"] is False
    assert body["retrieved_chunks_count"] >= 1
    assert [c["citation_id"] for c in body["citations"]] == ["S1"]
    assert body["citations"][0]["department_code"] == "HEALTH_SAFETY_ENVIRONMENT"

    # 4. Asteron Finance searching LOTO safety docs gets 0 hits under RLS
    fin_client = _FakeAnthropicClient(
        [
            SimpleNamespace(
                stop_reason="tool_use",
                content=[
                    SimpleNamespace(
                        type="tool_use",
                        id="toolu_fin_loto",
                        name="search_documents",
                        input={
                            "query": "LOTO lockout tagout",
                            "search_mode": "keyword",
                            "top_k": 3,
                        },
                    )
                ],
                usage=_make_usage(100, 20),
            ),
            SimpleNamespace(
                stop_reason="end_turn",
                content=[
                    SimpleNamespace(
                        type="text",
                        text=f"{INSUFFICIENT_SENTINEL} No authorized safety documents matched.",
                    )
                ],
                usage=_make_usage(110, 20),
            ),
        ]
    )
    clients_queue.append(fin_client)
    fin_res = await client.post(
        "/api/agent/ask",
        headers=_headers(fin["access_token"]),
        json={"question": "What are the LOTO safety steps?", "top_k": 3},
    )
    assert fin_res.status_code == 200, fin_res.text
    assert fin_res.json()["retrieved_chunks_count"] == 0
    assert fin_res.json()["insufficient_context"] is True
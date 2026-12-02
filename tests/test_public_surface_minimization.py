"""Public routes expose only constant-time, UI-essential information."""

import json
from types import SimpleNamespace

import pytest
from starlette.datastructures import Headers

from web import auth as auth_web
from web import dashboard as dashboard_web
from web import meta as meta_web


class _MCP:
    def __init__(self):
        self.routes = {}

    def custom_route(self, path, methods):
        def decorator(handler):
            for method in methods:
                self.routes[(method, path)] = handler
            return handler

        return decorator


@pytest.mark.asyncio
async def test_public_health_is_constant_time_and_minimal(monkeypatch):
    class ExplodingManager:
        async def get_stats(self):
            pytest.fail("public health must not walk the vault")

    monkeypatch.setattr(
        dashboard_web.sh,
        "bucket_mgr",
        ExplodingManager(),
        raising=False,
    )
    mcp = _MCP()
    dashboard_web.register(mcp)

    response = await mcp.routes[("GET", "/health")](object())

    assert json.loads(response.body) == {"status": "ok"}
    assert response.headers["cache-control"] == "no-store"


def _status_request(peer: str):
    return SimpleNamespace(
        headers=Headers({"host": "127.0.0.1:8000"}),
        client=SimpleNamespace(host=peer),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer,requires_code",
    [("127.0.0.1", False), ("203.0.113.10", True)],
)
async def test_public_auth_status_is_not_cacheable(monkeypatch, peer, requires_code):
    """公开状态接口的字段集合钉死，新增任何字段都必须是一次明确决定。

    2026-12-01（poluz 拍板“保留字段，更新守卫”）：还没设口令时多返回 setup_requires_code，
    只表示“这次请求不带设置码能否直接设口令”，引导靠它决定显不显示设置码输入框。
    仅此一个字段、仅在 setup_needed 为真时出现；已设口令后仍然只有原来两个字段（见下一条用例）。
    """
    monkeypatch.setattr(auth_web.sh, "_is_authenticated", lambda _request: False)
    monkeypatch.setattr(auth_web.sh, "_is_setup_needed", lambda: True)
    monkeypatch.setattr(auth_web.sh, "in_docker", lambda: False)
    mcp = _MCP()
    auth_web.register(mcp)

    response = await mcp.routes[("GET", "/auth/status")](_status_request(peer))

    assert json.loads(response.body) == {
        "authenticated": False,
        "setup_needed": True,
        "setup_requires_code": requires_code,
    }
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_public_auth_status_has_only_two_fields_once_configured(monkeypatch):
    monkeypatch.setattr(auth_web.sh, "_is_authenticated", lambda _request: False)
    monkeypatch.setattr(auth_web.sh, "_is_setup_needed", lambda: False)
    mcp = _MCP()
    auth_web.register(mcp)

    response = await mcp.routes[("GET", "/auth/status")](object())

    assert json.loads(response.body) == {
        "authenticated": False,
        "setup_needed": False,
    }
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_missing_dashboard_does_not_disclose_absolute_repo_path(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(dashboard_web.sh, "repo_root", str(tmp_path), raising=False)
    mcp = _MCP()
    dashboard_web.register(mcp)

    response = await mcp.routes[("GET", "/")](object())
    body = response.body.decode("utf-8")

    assert response.status_code == 404
    assert str(tmp_path) not in body
    assert "packaged frontend asset is missing" in body


@pytest.mark.asyncio
async def test_public_onboarding_omits_credential_sources_and_profile(
    monkeypatch,
):
    class Embedding:
        enabled = True

    monkeypatch.setenv("OMBRE_DASHBOARD_PASSWORD", "not-returned")
    monkeypatch.setenv("GEMINI_API_KEY", "also-not-returned")
    monkeypatch.setattr(meta_web.sh, "_load_password_hash", lambda: "hash")
    monkeypatch.setattr(
        meta_web.sh,
        "config",
        {
            "dehydration": {"api_key": "config-secret"},
            "deployment": {"profile": "private-profile", "onboarding_completed": True},
        },
    )
    monkeypatch.setattr(meta_web.sh, "embedding_engine", Embedding(), raising=False)
    mcp = _MCP()
    meta_web.register(mcp)

    response = await mcp.routes[("GET", "/api/onboarding/status")](object())
    payload = json.loads(response.body)

    assert payload == {"first_run": False, "embedding_enabled": True}
    assert response.headers["cache-control"] == "no-store"

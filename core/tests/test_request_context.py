"""
request_context 中间件 IP 溯源测试(#35 TRUST_PROXY_HEADERS 守卫)

覆盖:
1. 默认 False:伪造 X-Forwarded-For 不生效,仅信任 REMOTE_ADDR
2. True:信任可信代理,解析 X-Forwarded-For 首值(无 XFF 时回退 REMOTE_ADDR)
3. 默认值断言:base.py TRUST_PROXY_HEADERS 缺省必须为 False(安全默认)
"""

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.http import HttpResponse
from django.test import override_settings

from core.request_context import RequestContextMiddleware


_BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent


def _req(**meta: str | None) -> SimpleNamespace:
    mutable: dict[str, str] = {}
    for key, value in meta.items():
        if value is not None:
            mutable[key] = value
    return SimpleNamespace(META=mutable)


def _run_with_trace_id(value: str | None) -> str:
    req = _req(HTTP_X_REQUEST_ID=value)
    middleware = RequestContextMiddleware(lambda _req: HttpResponse())
    return str(middleware(req)["X-Request-ID"])


class TestDefaultTrustsProxyHeadersDisabled:
    """默认 TRUST_PROXY_HEADERS=False —— 伪造 XFF 一律忽略"""

    def test_ignores_forged_xff(self):
        with override_settings(TRUST_PROXY_HEADERS=False):
            ip = RequestContextMiddleware._get_client_ip(
                _req(HTTP_X_FORWARDED_FOR="203.0.113.9, 10.0.0.1", REMOTE_ADDR="192.168.1.5")
            )
        assert ip == "192.168.1.5"

    def test_ignores_xff_when_no_remote_addr(self):
        with override_settings(TRUST_PROXY_HEADERS=False):
            ip = RequestContextMiddleware._get_client_ip(_req(HTTP_X_FORWARDED_FOR="203.0.113.9"))
        assert ip is None

    def test_falls_back_to_remote_addr(self):
        with override_settings(TRUST_PROXY_HEADERS=False):
            ip = RequestContextMiddleware._get_client_ip(_req(REMOTE_ADDR="192.168.1.5"))
        assert ip == "192.168.1.5"


class TestTrustProxyHeadersEnabled:
    """TRUST_PROXY_HEADERS=True —— 解析 X-Forwarded-For 首值"""

    def test_parses_first_xff_value(self):
        with override_settings(TRUST_PROXY_HEADERS=True):
            ip = RequestContextMiddleware._get_client_ip(
                _req(HTTP_X_FORWARDED_FOR="203.0.113.9, 10.0.0.1", REMOTE_ADDR="192.168.1.5")
            )
        assert ip == "203.0.113.9"

    def test_falls_back_to_remote_addr_when_no_xff(self):
        with override_settings(TRUST_PROXY_HEADERS=True):
            ip = RequestContextMiddleware._get_client_ip(_req(REMOTE_ADDR="192.168.1.5"))
        assert ip == "192.168.1.5"


class TestSecureDefaultSetting:
    """base.py 缺省必须是 False(安全默认,fail-closed)"""

    def test_default_is_false(self):
        src = (_BACKEND_ROOT / "config" / "settings" / "base.py").read_text(encoding="utf-8")
        assert 'TRUST_PROXY_HEADERS = config("TRUST_PROXY_HEADERS", default=False, cast=bool)' in src, (
            "base.py 缺少 TRUST_PROXY_HEADERS 且默认必须为 False"
        )


class TestTraceIdSanitization:
    """客户端 X-Request-ID 必须受字符集与长度约束（防日志注入/超长头）。"""

    def test_preserves_valid_trace_id(self):
        assert _run_with_trace_id("req-batch2-abc_1.2") == "req-batch2-abc_1.2"

    def test_preserves_valid_trace_id_at_128_boundary(self):
        value = "a" * 128
        assert _run_with_trace_id(value) == value

    def test_replaces_too_long_trace_id(self):
        value = "a" * 129
        actual = _run_with_trace_id(value)
        assert actual != value
        uuid.UUID(actual)

    def test_replaces_illegal_characters(self):
        for value in ("bad value", "bad\nvalue", "bad;value", "bad/../value", "中文"):
            actual = _run_with_trace_id(value)
            assert actual != value
            uuid.UUID(actual)

    def test_generates_uuid_when_missing_or_blank(self):
        for value in (None, ""):
            actual = _run_with_trace_id(value)
            uuid.UUID(actual)


# ── BF-252/2.1: ContextVar 单源 + ASGI WS trace 中间件 ────────────────────────


def _ws_scope(headers: list | None = None) -> dict:
    return {"type": "websocket", "path": "/ws/notifications/x/", "headers": headers or []}


class TestContextVarBinding:
    """bind/reset 严格配对 + capture/run_with 跨线程快照（threading.local → ContextVar 迁移护栏）"""

    def test_bind_visible_then_reset_restores_empty(self):
        from core.request_context import bind_request_context, get_current_trace_id, reset_request_context

        assert get_current_trace_id() is None
        token = bind_request_context(trace_id="req-bf252-1")
        try:
            assert get_current_trace_id() == "req-bf252-1"
        finally:
            reset_request_context(token)
        assert get_current_trace_id() is None

    def test_run_with_preserves_trace_id_in_new_thread(self):
        """capture 在请求线程、run_with 在新线程执行——Django on_commit 延迟回调形态实证"""
        import threading

        from core.request_context import (
            bind_request_context,
            capture_request_context,
            get_current_ip,
            get_current_trace_id,
            reset_request_context,
            run_with_request_context,
        )

        token = bind_request_context(trace_id="req-bf252-thread", ip_address="10.1.1.1", request="req-obj")
        snapshot = capture_request_context()
        reset_request_context(token)
        assert get_current_trace_id() is None

        seen: dict = {}

        def worker():
            seen["trace_id"] = get_current_trace_id()
            seen["ip"] = get_current_ip()

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        # 新线程无绑定 → 空上下文（线程隔离实证）
        assert seen["trace_id"] is None

        # run_with_request_context 在执行点恢复快照（on_commit 跨线程形态）
        async def probe():
            return run_with_request_context(snapshot, lambda: (get_current_trace_id(), get_current_ip()))

        restored = asyncio.run(probe())
        assert restored == ("req-bf252-thread", "10.1.1.1")
        assert get_current_trace_id() is None  # 复位严格配对

    def test_run_with_resets_even_on_exception(self):
        from core.request_context import RequestContextSnapshot, get_current_trace_id, run_with_request_context

        snapshot = RequestContextSnapshot(trace_id="req-bf252-exc")
        with pytest.raises(RuntimeError):
            run_with_request_context(snapshot, _boom)
        assert get_current_trace_id() is None

    def test_no_thread_locals_dual_storage(self):
        """DR-1: _thread_locals 必须已删除（禁双存储回潮）"""
        import core.request_context as rc

        assert not hasattr(rc, "_thread_locals")


def _boom():
    raise RuntimeError("reset pairing probe")


def _make_ws_middleware():
    from core.asgi_trace_middleware import TraceContextASGIMiddleware

    inner_calls: list = []

    async def inner(scope, receive, send):
        inner_calls.append(scope)

    return TraceContextASGIMiddleware(inner), inner_calls


class TestTraceContextASGIMiddleware:
    """WS 入口 trace_id 三态 + scope 可见 + finally 复位 + 非 websocket 透传"""

    def test_valid_x_request_id_preserved_and_visible_in_scope(self):
        from core.request_context import get_current_trace_id

        mw, inner_calls = _make_ws_middleware()
        scope = _ws_scope([(b"x-request-id", b"req-ws-valid_1.2")])

        async def run():
            await mw(scope, None, None)
            return get_current_trace_id()

        import asyncio

        after = asyncio.run(run())
        assert scope["state"]["trace_id"] == "req-ws-valid_1.2"
        assert inner_calls[0] is scope
        assert after is None  # finally 严格复位

    def test_illegal_x_request_id_replaced_with_uuid(self):
        mw, _ = _make_ws_middleware()
        scope = _ws_scope([(b"x-request-id", b"bad value")])
        asyncio.run(mw(scope, None, None))
        uuid.UUID(scope["state"]["trace_id"])

    def test_missing_x_request_id_generates_uuid(self):
        mw, _ = _make_ws_middleware()
        scope = _ws_scope()
        asyncio.run(mw(scope, None, None))
        uuid.UUID(scope["state"]["trace_id"])

    def test_non_websocket_scope_pass_through_without_binding(self):
        from core.request_context import get_current_trace_id

        mw, inner_calls = _make_ws_middleware()
        scope = {"type": "http", "headers": [(b"x-request-id", b"req-http-should-not-apply")]}
        asyncio.run(mw(scope, None, None))
        assert inner_calls[0] is scope
        assert "state" not in scope
        assert get_current_trace_id() is None

    def test_trace_visible_during_inner_execution(self):
        """内层执行点（认证中间件/consumer 日志）可见绑定值"""
        from core.asgi_trace_middleware import TraceContextASGIMiddleware
        from core.request_context import get_current_trace_id

        seen: dict = {}

        async def inner(scope, receive, send):
            seen["trace_id"] = get_current_trace_id()

        scope = _ws_scope([(b"x-request-id", b"req-ws-inner")])
        asyncio.run(TraceContextASGIMiddleware(inner)(scope, None, None))
        assert seen["trace_id"] == "req-ws-inner"

"""ASGI WebSocket trace 中间件(BF-252/2.1, 第 7 类发现 1/2)

ASGI WebSocket 连接不经 Django MIDDLEWARE 栈, HTTP 侧 RequestContextMiddleware
生成的 trace_id 在 WS 链路缺失 → WS 日志 trace_id 恒 "-"。本中间件在 ProtocolTypeRouter
的 websocket 分支最外层(config/asgi.py)为每条 WS 连接绑定独立 trace_id:

- 仅处理 scope["type"] == "websocket", 其它协议类型直接透传(HTTP 仍由
  RequestContextMiddleware 单独生成, 不会双生 trace_id);
- 采信优先级: scope headers 的 x-request-id(与 HTTP 侧同款 _sanitize_trace_id
  字符集/长度门, DR-1) → 缺失/非法时生成新 UUID;
- 不读取 sec-websocket-protocol(该头携带 JWT, 禁止入日志/上下文, SC-1/OC-3);
- 绑定写入 scope state 供 NotificationConsumer 兜底读取, 并 bind ContextVar,
  finally 严格配对 reset。
"""

from typing import Any

from core.request_context import _sanitize_trace_id, bind_request_context, reset_request_context


class TraceContextASGIMiddleware:
    """WebSocket 连接的 trace_id 绑定中间件(BF-252/2.1)"""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "websocket":
            await self.inner(scope, receive, send)
            return

        trace_id = _sanitize_trace_id(self._extract_header(scope, b"x-request-id"))
        state = scope.setdefault("state", {})
        state["trace_id"] = trace_id
        token = bind_request_context(trace_id=trace_id)
        try:
            await self.inner(scope, receive, send)
        finally:
            reset_request_context(token)

    @staticmethod
    def _extract_header(scope: dict[str, Any], name: bytes) -> str | None:
        """从 ASGI scope headers 取头值(大小写不敏感, 与 HTTP 侧 META 语义对齐)"""
        for key, value in scope.get("headers", []):
            if key.lower() == name:
                return str(value, "latin-1")
        return None

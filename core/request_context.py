"""
请求上下文中间件

通过 ContextVar 存储当前请求信息,供 Service 层获取 ip_address、trace_id 等上下文。
用于审计日志记录操作来源 IP,以及请求链路追踪。

【BF-252/2.1 迁移】threading.local → ContextVar 单源(DR-1, 禁双存储):
- ContextVar 随 asgiref 的 copy_context 语义跨 database_sync_to_async / async_to_sync
  线程协程切换自动继承(HTTP 主链路行为不变);
- 新增 capture_request_context / run_with_request_context 供 transaction.on_commit
  延迟回调显式携带快照(Django 可能把回调调度到非请求线程);
- WS 入口(core.asgi_trace_middleware + NotificationConsumer 兜底)绑定同源 trace_id,
  TraceIDFilter 无需改动即全链注入。

【使用方式】
- 中间件自动存储 request、ip_address、trace_id 到 ContextVar
- Service 层通过 get_current_ip() 获取当前请求 IP
- Service 层通过 get_current_trace_id() 获取当前请求的 trace_id
"""

import re
import uuid
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

from django.conf import settings


@dataclass(frozen=True)
class _RequestContextState:
    """请求上下文不可变状态(三值单源, BF-252/2.1)"""

    trace_id: str | None = None
    ip_address: str | None = None
    request: Any = None


_REQUEST_CONTEXT: ContextVar[_RequestContextState] = ContextVar("request_context")

# 冻结空状态单例: 无绑定时的返回值（启动期/管理命令/celery 等无请求上下文场景）
_EMPTY_STATE = _RequestContextState()

_TRACE_ID_MAX_LEN = 128
_TRACE_ID_RE = re.compile(r"[A-Za-z0-9._-]+")


def _current_state() -> _RequestContextState:
    try:
        return _REQUEST_CONTEXT.get()
    except LookupError:
        return _EMPTY_STATE


def get_current_ip() -> str | None:
    """获取当前请求的 IP 地址"""
    return _current_state().ip_address


def get_current_trace_id() -> str | None:
    """获取当前请求的 trace_id(OC-1 落地)"""
    return _current_state().trace_id


def get_current_request() -> Any:
    """获取当前请求对象"""
    return _current_state().request


def bind_request_context(
    *,
    trace_id: str | None = None,
    ip_address: str | None = None,
    request: Any = None,
) -> Token[_RequestContextState]:
    """绑定请求上下文, 返回 reset token(BF-252/2.1)。

    未传关键字的参数以 None 落位(整体替换语义, 与中间件/WS 入口的独占绑定形态一致)。
    token 必须交回 reset_request_context 在设置它的同一任务/协程上下文内严格配对复位。
    """
    return _REQUEST_CONTEXT.set(_RequestContextState(trace_id=trace_id, ip_address=ip_address, request=request))


def reset_request_context(token: Token[_RequestContextState]) -> None:
    """以 bind 返回的 token 严格复位(BF-252/2.1)"""
    _REQUEST_CONTEXT.reset(token)


def _sanitize_trace_id(raw: str | None) -> str:
    """仅采信长度与字符集合法的客户端 trace_id，否则生成新 UUID。"""
    if isinstance(raw, str) and len(raw) <= _TRACE_ID_MAX_LEN and _TRACE_ID_RE.fullmatch(raw):
        return raw
    return str(uuid.uuid4())


@dataclass(frozen=True)
class RequestContextSnapshot:
    """请求上下文不可变快照(BF-252/2.1): 只取三值, 不复制整份 ContextVar。

    供 transaction.on_commit 延迟回调跨线程/协程显式携带(Django 不保证回调
    在原请求上下文执行), 经 run_with_request_context 在执行点恢复。
    """

    trace_id: str | None = None
    ip_address: str | None = None
    request: Any = None


def capture_request_context() -> RequestContextSnapshot:
    """捕获当前请求上下文三值快照(BF-252/2.1)"""
    state = _current_state()
    return RequestContextSnapshot(trace_id=state.trace_id, ip_address=state.ip_address, request=state.request)


def run_with_request_context[T](snapshot: RequestContextSnapshot, fn: Callable[[], T]) -> T:
    """在快照上下文中执行 fn 并严格复位(BF-252/2.1)。

    设置 → try: fn() → finally: reset(token) 严格配对, 防跨用例/跨回调上下文泄漏。
    """
    token = bind_request_context(trace_id=snapshot.trace_id, ip_address=snapshot.ip_address, request=snapshot.request)
    try:
        return fn()
    finally:
        reset_request_context(token)


class RequestContextMiddleware:
    """
    请求上下文中间件

    将 request、ip_address、trace_id 绑定到 ContextVar(BF-252/2.1 迁移),
    供 Service 层通过 get_current_ip()、get_current_trace_id() 获取。

    【OC-1 落地】每个请求生成全局唯一 trace_id,并在整个调用链透传。
    """

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: Any) -> Any:
        # 生成或获取 trace_id(OC-1 落地)
        trace_id = _sanitize_trace_id(request.META.get("HTTP_X_REQUEST_ID"))
        token = bind_request_context(trace_id=trace_id, request=request, ip_address=self._get_client_ip(request))

        # 将 trace_id 添加到响应头
        try:
            response = self.get_response(request)
            response["X-Request-ID"] = trace_id
        finally:
            # 严格配对复位, 防止上下文泄漏(BF-252/2.1)
            reset_request_context(token)

        return response

    @staticmethod
    def _get_client_ip(request: Any) -> str | None:
        """
        从 request 中提取客户端 IP

        信任边界:TRUST_PROXY_HEADERS=False(默认)时仅信任 REMOTE_ADDR——
        直连取真实 IP,代理部署后取代理 IP,Nginx/ALB 不可信时无法伪造；
        True 时声明部署在可信反向代理之后,才解析 X-Forwarded-For 首值。
        """
        if settings.TRUST_PROXY_HEADERS:
            x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
            if x_forwarded_for:
                return x_forwarded_for.split(",")[0].strip()  # type: ignore[no-any-return]
        return request.META.get("REMOTE_ADDR")  # type: ignore[no-any-return]

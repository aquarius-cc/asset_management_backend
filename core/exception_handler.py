"""
全局异常处理器

统一处理所有未捕获的异常,确保响应格式一致。
"""

import logging
import traceback
from typing import Any

from django.conf import settings
from django.db import IntegrityError
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler

from core.error_reporting import capture_exception_safe, exception_type
from utils.response_utils import error_response


logger = logging.getLogger(__name__)

# 【BF-261 7-3】栈帧摘要最大帧数(防超长堆栈撑爆日志行;默认 20 帧足够定位)
_MAX_STACK_FRAMES = 20


def _extract_stack_frames(exc: Any) -> list[dict[str, Any]]:
    """生成受控结构化栈帧摘要(仅相对路径/行号/函数名,无源码行/局部变量/str(exc))。

    【A5/OC-3 硬防线保留】formatter 永不吃 exc_info(连接串/DETAIL: Key (col)=(value)
    不落盘);本函数仅在 LOG_STACK_FRAMES=True(AR-4 default-deny)时被调用,产出帧列表
    经 extra={"stack_frames":...} 落日志,供无 Sentry 环境定位具体帧。
    路径归一为相对 BACKEND 根(去绝对路径泄露面);异常无 __traceback__ 时返回 []。
    """
    tb = getattr(exc, "__traceback__", None)
    if tb is None:
        return []
    try:
        backend_root = str(settings.BASE_DIR)
    except AttributeError:  # pragma: no cover - settings 缺 BASE_DIR 的兜底
        backend_root = ""
    frames: list[dict[str, Any]] = []
    for frame in traceback.extract_tb(tb)[-_MAX_STACK_FRAMES:]:
        filename = frame.filename
        if backend_root and filename.startswith(backend_root):
            filename = filename[len(backend_root) :].lstrip("\\/")
        frames.append({"file": filename, "line": frame.lineno, "function": frame.name})
    return frames


# IntegrityError 子类型 → 用户可读消息映射
_INTEGRITY_ERROR_MAP: dict[str, str] = {
    "unique": "数据已存在,请勿重复提交",
    "foreign_key": "关联数据不存在,请检查引用",
    "not_null": "必填字段缺失",
    "check": "数据校验失败",
}


def _parse_integrity_error(exc: IntegrityError) -> str:
    """从 IntegrityError 中提取用户可读消息"""
    msg = str(exc).lower()
    for keyword, user_msg in _INTEGRITY_ERROR_MAP.items():
        if keyword in msg:
            return user_msg
    return "数据完整性冲突,请检查输入"


def _extract_drf_message(data: Any) -> tuple[str, Any]:
    """从 DRF 原生响应 data 提取 message 与 errors 载荷"""
    message = "请求失败"
    if isinstance(data, dict):
        # 单字段错误:{"field": ["error msg"]} 或 {"detail": "error msg"}
        if "detail" in data:
            message = str(data["detail"])
        elif "non_field_errors" in data:
            errors = data["non_field_errors"]
            message = errors[0] if isinstance(errors, list) and errors else str(errors)
        else:
            # 字段级错误,保留原始 data 作为 errors
            message = "参数验证失败"
    elif isinstance(data, list):
        message = data[0] if data else "请求失败"

    if isinstance(data, dict) and "detail" not in data and "non_field_errors" not in data:
        return message, data
    return message, None


def _build_wrapped_response(exc: Any, response: Response) -> Response:
    """将 DRF 原生响应转换为统一格式并透传响应头"""
    message, errors = _extract_drf_message(response.data)

    # 【#41】单条响应透传业务 error_code(AppValidationError 等带 error_code 的 APIException),
    # 并入 data 载荷而不改根 envelope(§3 跨端契约零变化)
    business_error_code = getattr(exc, "error_code", None)
    if business_error_code:
        if isinstance(errors, dict):
            errors = {**errors, "error_code": business_error_code}
        else:
            errors = {"error_code": business_error_code}

    wrapped = error_response(
        message=message,
        status_code=response.status_code,
        errors=errors,
    )
    # 【BF-109】透传 DRF 原生响应头: 401 的 WWW-Authenticate 挑战头(RFC 6750 要求
    # Bearer 401 携带)与 429 的 Retry-After。原实现在重包时丢弃 headers,
    # 致全部 401 无挑战头、429 无重试提示。(Django ResponseHeaders 无 update())
    for header_key, header_value in response.headers.items():
        wrapped.headers[header_key] = header_value
    return wrapped


def _handle_unhandled_exception(exc: Any) -> Response:
    """DRF 未识别异常的兜底映射(权限/完整性/未知)"""
    # 捕获 PermissionError(如 AssetOperationLog 只读保护),返回 403
    # 不返回 str(exc),防止内部实现细节泄露
    if isinstance(exc, PermissionError):
        logger.warning("权限错误(exception_type=%s)", exception_type(exc))
        return error_response(message="权限不足,无法执行此操作", status_code=status.HTTP_403_FORBIDDEN)

    # 捕获数据库 IntegrityError(唯一约束/外键/非空),返回 400 + 用户可读消息
    if isinstance(exc, IntegrityError):
        # 【A5/OC-3】IntegrityError 文本含 DETAIL: Key (col)=(value) 业务字段值,禁止落日志;
        # 仅记类型(保留 400 响应映射文案,_parse_integrity_error 不动)
        logger.warning("数据库完整性冲突(exception_type=%s)", exception_type(exc))
        return error_response(message=_parse_integrity_error(exc), status_code=status.HTTP_400_BAD_REQUEST)

    # 未处理的异常
    # 【A5/OC-3】去 exc_info(formatter 会落 traceback 与 str(exc),连接串/业务值泄露面);
    # 堆栈改走 Sentry 捕获唯一出口,排障靠 exception_type + trace_id + Sentry 事件
    capture_exception_safe(exc)
    # 【BF-261 7-3/AR-4】LOG_STACK_FRAMES=True 时附受控栈帧摘要(仅相对路径/行号/函数名,
    # 无源码行/局部变量/str(exc));default-deny,formatter 仍永不吃 exc_info(硬防线保留)
    extra: dict[str, Any] = {}
    if getattr(settings, "LOG_STACK_FRAMES", False):
        extra["stack_frames"] = _extract_stack_frames(exc)
    logger.error("未处理异常(exception_type=%s)", exception_type(exc), extra=extra)
    return error_response(message="服务器内部错误,请稍后重试", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


def custom_exception_handler(exc: Any, context: Any) -> Response:
    """
    自定义全局异常处理器

    1. 先调用 DRF 默认异常处理器
    2. 如果是 DRF 已处理的异常,转换为统一格式返回
    3. 如果是未处理的异常,统一包装为标准格式

    Args:
        exc: 异常对象
        context: 上下文(包含 request, view 等)

    Returns:
        Response: 统一格式的错误响应
    """
    response = exception_handler(exc, context)

    if response is not None:
        return _build_wrapped_response(exc, response)

    return _handle_unhandled_exception(exc)

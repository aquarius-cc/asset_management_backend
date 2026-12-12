"""审计失败可观测事件唯一收口(DR-1): 指标 + 脱敏结构化日志。

渠道表(批次 2 / M-01+M-02, 与 core/metrics.py 注释、backend-business-rules.md §3 约束 8 同步):
- asset_operation_log   AuditLogger._safe_log 写失败(渠道/指标语义不动；非 strict 新增 capture_exception_safe 报 Sentry，strict 上抛由全局出口捕获，避免双报；单次失败仍只计一处)
- generic_audit_log     GenericAuditService on_commit 写库失败(既有, 不动)
- unregistered_adapter / unregistered_safe_call  未登记资产域(BF-227 已收编本函数单源)
- asset_audit_decorator audit_operation 装饰器调度失败(新增, 与 asset_operation_log 互斥)
- generic_audit_dispatch  safe_audit_call 调度层失败, auth+usermanagement 共用(新增,
  与 generic_audit_log 互斥——写库异常在 _write_audit 内已吞并计数, 外层仅接闭包外异常)

口径: 单次失败只计一处(§3 约束 8); 同渠道多来源靠日志 context 区分
(认证域三处 context 带「认证域-」前缀, usermanagement 保持既有 error_context)。
"""

import logging
from collections.abc import Callable
from typing import Any

from core.error_reporting import capture_exception_safe, exception_type
from core.metrics import AUDIT_WRITE_FAILED


logger = logging.getLogger("audit.failure")


def record_audit_failure(
    *,
    channel: str,
    context: str,
    exc: Exception,
    message: str = "审计记录失败",
    level: int = logging.ERROR,
    capture: bool = False,
    detail: str = "",
) -> None:
    """审计失败唯一收口(BF-227): 计数 + 可选 Sentry + 脱敏日志; 不向调用方抛异常(容错契约)。

    参数(全 keyword-only, 缺省保证存量调用方零行为变化):
    - message: 日志文案前缀(既有子串契约由调用方保留, 如「日志记录失败」)。
    - level: 日志级别(默认 ERROR; unregistered_safe_call 调度层用 WARNING)。
    - capture: 是否 capture_exception_safe 报 Sentry。默认 False——存量调用方
      (装饰器渠道 / safe_audit_call) 历史上无 Sentry, 不得静默新增上报;
      strict=True 上抛路径须传 capture=False 由全局出口捕获, 避免双报。
    - detail: 追加字段, 沿用 ", key=value" 约定(空串输出与缺省逐字节一致)。

    不取 str(exc)、不传 exc_info: StructuredJSONFormatter 会把异常对象与
    traceback 完整落盘, DB/Redis 连接串与凭据由此泄露(OC-3/SC-1)。
    """
    try:
        AUDIT_WRITE_FAILED.labels(channel=channel).inc()
    except Exception:
        # 指标自身失败不得放大为主流程 500
        logger.error("审计失败指标自增异常(context=%s)", context)
    if capture:
        capture_exception_safe(exc)
    logger.log(
        level,
        "%s(context=%s, exception_type=%s%s)",
        message,
        context,
        exception_type(exc),
        detail,
    )


def safe_audit_call(fn: Callable[..., Any], *, channel: str, context: str, **kwargs: Any) -> None:
    """执行 fn 并在失败时走 record_audit_failure 收口; 不向调用方传播异常。"""
    try:
        fn(**kwargs)
    except Exception as exc:
        record_audit_failure(channel=channel, context=context, exc=exc)

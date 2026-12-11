"""通用审计日志查询参数解析与校验。

【为什么要独立模块】
审计日志的**列表**与**导出**两个端点共用同一套过滤参数(app_label /
operation_type / operator_jobcode / record_code / start_date / end_date /
days)。若各自解析即构成重复实现(DR-1),故抽取为
:func:`parse_audit_log_filters` 单一入口。

放在独立模块而非 ``audit_log_views.py``,也是为了控制后者文件规模
(DR-5 <= 500 行)。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

from core.models_audit import AuditLog


__all__ = [
    "AUDIT_OPERATION_TYPE_DISPLAY_MAP",
    "DAYS_EXCLUSIVE_ERROR",
    "DAYS_MAX",
    "DAYS_MIN",
    "AuditLogFilters",
    "InvalidAuditLogFilters",
    "parse_audit_log_filters",
    "parse_days",
    "validate_days_date_range_exclusive",
]

DATE_FORMAT = "%Y-%m-%d"
DATE_FORMAT_ERROR = "格式错误,应为 YYYY-MM-DD"

#: days 参数合法区间（与 RecentAuditLogsView 既有 1-365 口径逐字一致，DR-1 单一来源）
DAYS_MIN = 1
DAYS_MAX = 365

#: days 与日期范围互斥错误文案（P3-10；审计/操作日志双模块共用，DR-1 单一来源）
DAYS_EXCLUSIVE_ERROR = "days 与 start_date/end_date 不能同时使用"

#: 操作类型取值 -> 中文标签，用于导出列的 display_map（单一事实来源）
AUDIT_OPERATION_TYPE_DISPLAY_MAP = dict(AuditLog.OPERATION_TYPE_CHOICES)


@dataclass(frozen=True)
class AuditLogFilters:
    """审计日志过滤条件（列表与导出共用）。"""

    app_label: str | None = None
    operation_type: str | None = None
    operator_jobcode: str | None = None
    record_code: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None

    def as_service_kwargs(self) -> dict[str, Any]:
        """转为 ``AuditLogQueryService.query_logs`` 的关键字参数。"""
        return {
            "app_label": self.app_label,
            "operation_type": self.operation_type,
            "operator_jobcode": self.operator_jobcode,
            "record_code": self.record_code,
            "start_time": self.start_time,
            "end_time": self.end_time,
        }


class InvalidAuditLogFilters(ValueError):
    """查询参数非法。``str(exc)`` 即面向用户的中文错误文案。"""


def _parse_date(raw: str | None, field: str) -> tuple[datetime | None, str | None]:
    """解析单个 ``YYYY-MM-DD`` 参数。返回 ``(值, 错误信息)``。"""
    if not raw:
        return None, None
    try:
        return timezone.make_aware(datetime.strptime(raw, DATE_FORMAT)), None
    except ValueError:
        return None, f"{field} {DATE_FORMAT_ERROR}"


def parse_days(value: str | None, default: int | None) -> int | None:
    """解析 ``days`` 查询参数（列表/导出/Recent 共用，DR-1 单一实现）。

    空值（None/空串）返回 ``default``（列表/导出传 None=不做 days 时间下界；
    Recent 传 7=默认最近一周）。非整数或越界（1-365）抛
    :class:`InvalidAuditLogFilters`，文案与 RecentAuditLogsView 既有口径逐字一致。

    Args:
        value: ``request.query_params.get("days")`` 原始值
        default: 空值时返回的默认值（None 表示不产生时间下界）

    Returns:
        钳校验通过的天数，或 default

    Raises:
        InvalidAuditLogFilters: 非整数或不在 1-365 区间
    """
    if not value:
        return default
    try:
        days_int = int(value)
    except ValueError:
        raise InvalidAuditLogFilters("days 参数必须是整数") from None
    if days_int < DAYS_MIN or days_int > DAYS_MAX:
        raise InvalidAuditLogFilters(f"days 参数必须在 {DAYS_MIN}-{DAYS_MAX} 之间")
    return days_int


def validate_days_date_range_exclusive(days: str | None, start_date: str | None, end_date: str | None) -> None:
    """days 与日期范围互斥校验(P3-10;审计/操作日志双模块单一实现,DR-1)。

    days 非空(真值,空串/None 视为未传)且 start_date/end_date 任一非空
    → 冲突组合,抛 :class:`InvalidAuditLogFilters`(文案 DAYS_EXCLUSIVE_ERROR)。
    空 days 表示不做 days 时间下界,不构成冲突(与 parse_days default=None 语义一致)。

    Args:
        days: ``request.query_params.get("days")`` 原始值
        start_date: ``request.query_params.get("start_date")`` 原始值
        end_date: ``request.query_params.get("end_date")`` 原始值

    Raises:
        InvalidAuditLogFilters: days 与日期范围同时提供
    """
    if days and (start_date or end_date):
        raise InvalidAuditLogFilters(DAYS_EXCLUSIVE_ERROR)


def _parse_time_range(
    days: str | None, start_date: str | None, end_date: str | None
) -> tuple[datetime | None, datetime | None]:
    """解析时间条件：``days`` 与日期范围互斥。非法时抛 InvalidAuditLogFilters。

    【第4批·步骤5】days 解析收敛 parse_days（default=None：空串=不做 days
    时间下界，与既有 ``if days:`` 假值短路语义一致；越界/非整数由 parse_days
    统一抛错，文案不变）。

    【P3-10】互斥校验前置 validate_days_date_range_exclusive：days 与日期范围
    同时提供直接拒绝（原实现 days 静默优先、日期范围被忽略）。
    """
    validate_days_date_range_exclusive(days, start_date, end_date)
    days_int = parse_days(days, default=None)
    if days_int is not None:
        return timezone.now() - timedelta(days=days_int), None
    start_time, error = _parse_date(start_date, "start_date")
    if error:
        raise InvalidAuditLogFilters(error)
    end_time, error = _parse_date(end_date, "end_date")
    if error:
        raise InvalidAuditLogFilters(error)
    if end_time is not None:
        end_time = end_time.replace(hour=23, minute=59, second=59)
    return start_time, end_time


def _validate_operation_type(operation_type: str | None) -> None:
    """校验操作类型合法性，非法时抛 InvalidAuditLogFilters。"""
    if not operation_type:
        return
    valid_types = [choice[0] for choice in AuditLog.OPERATION_TYPE_CHOICES]
    if operation_type not in valid_types:
        raise InvalidAuditLogFilters(f"无效的操作类型: {operation_type}. 必须是以下之一: {valid_types}")


def parse_audit_log_filters(params: Mapping[str, Any]) -> AuditLogFilters:
    """解析并校验审计日志查询参数。

    Args:
        params: ``request.query_params`` 或等价映射。

    Returns:
        校验通过的 :class:`AuditLogFilters`。

    Raises:
        InvalidAuditLogFilters: 任一参数非法，异常消息为用户可读文案。
    """
    operation_type = params.get("operation_type")
    _validate_operation_type(operation_type)
    start_time, end_time = _parse_time_range(params.get("days"), params.get("start_date"), params.get("end_date"))
    return AuditLogFilters(
        app_label=params.get("app_label"),
        operation_type=operation_type,
        operator_jobcode=params.get("operator_jobcode"),
        record_code=params.get("record_code"),
        start_time=start_time,
        end_time=end_time,
    )

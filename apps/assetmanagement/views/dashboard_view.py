"""
仪表盘视图集
"""

import re
from datetime import date
from typing import Any

from django.http import QueryDict
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
)
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.assetmanagement.selectors import DashboardSelector
from apps.assetmanagement.selectors.dashboard_selector import MAX_TREND_SPAN_DAYS
from apps.assetmanagement.serializers import DashboardStatSerializer  # type: ignore[attr-defined]
from core.mixins import LoggingMixin
from core.permissions import can_view_asset_purchase_price, is_system_admin
from utils.response_utils import error_response, success_response


# AI_REVIEW_NEEDED: regex validation required
_STRICT_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# 【BF-271 R2】days/limit 参数运行时钳位口径单源（与 _parse_int_param 调用点共用，声明与运行时同值）
DAYS_WINDOW_DEFAULT = 30
DAYS_WINDOW_UPPER = 365
LIMIT_DEFAULT = 10
LIMIT_UPPER = 100


def _parse_strict_date(raw: str, param_name: str) -> date:
    """严格解析 YYYY-MM-DD:拒空值/紧凑格式/非法日历日,非法抛 ValueError。"""
    # AI_REVIEW_NEEDED: regex validation required
    if not _STRICT_DATE_RE.fullmatch(raw):
        raise ValueError(f"{param_name} 必须为 YYYY-MM-DD 格式")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{param_name} 必须为合法日期") from exc


def _parse_trend_date_range(query_params: QueryDict) -> tuple[date, date] | None:
    """解析 trend 日期范围;两参数均缺席返回 None(走 days 模式)。"""
    has_start = "start_date" in query_params
    has_end = "end_date" in query_params
    if not has_start and not has_end:
        return None
    if has_start != has_end:
        raise ValueError("start_date 与 end_date 必须同时传入")
    if len(query_params.getlist("start_date")) > 1 or len(query_params.getlist("end_date")) > 1:
        raise ValueError("start_date 与 end_date 不得重复传参")
    start = _parse_strict_date(query_params.get("start_date") or "", "start_date")
    end = _parse_strict_date(query_params.get("end_date") or "", "end_date")
    if start > end:
        raise ValueError("start_date 不得晚于 end_date")
    if (end - start).days > MAX_TREND_SPAN_DAYS:
        raise ValueError(f"查询跨度不得超过 {MAX_TREND_SPAN_DAYS} 天")
    return start, end


def _limit_parameter() -> OpenApiParameter:
    """最近列表类 action 共用的 limit 查询参数声明（DR-1：单一构造点）。"""
    return OpenApiParameter(
        name="limit",
        type=OpenApiTypes.INT,
        location=OpenApiParameter.QUERY,
        required=False,
        default=LIMIT_DEFAULT,
        description=f"返回条数上限（默认 {LIMIT_DEFAULT}，运行时上限 {LIMIT_UPPER}）",
    )


def _days_parameter(default: int = DAYS_WINDOW_DEFAULT, upper: int = DAYS_WINDOW_UPPER) -> OpenApiParameter:
    """天数类 action 共用的 days 查询参数声明（DR-1：单一构造点）。

    【BF-261 5-7】参数集与 _parse_int_param 调用点单源对齐（default/upper 同值），
    声明与运行时钳位口径一致，避免基线与运行时脱节。
    """
    return OpenApiParameter(
        name="days",
        type=OpenApiTypes.INT,
        location=OpenApiParameter.QUERY,
        required=False,
        default=default,
        description=f"天数窗口（默认 {default}，运行时上限 {upper}）",
    )


def _trend_date_parameters() -> list[OpenApiParameter]:
    """trend 日期范围查询参数声明（DR-1：与 _parse_trend_date_range 单源对齐）。

    【BF-261 5-7】start_date/end_date 与运行时解析口径一致：YYYY-MM-DD、
    两端同时传入、跨度上限 MAX_TREND_SPAN_DAYS；缺席走 days 模式。
    """
    return [
        OpenApiParameter(
            name="start_date",
            type=OpenApiTypes.DATE,
            location=OpenApiParameter.QUERY,
            required=False,
            description=f"起始日期（YYYY-MM-DD，与 end_date 同时传入；跨度 ≤{MAX_TREND_SPAN_DAYS} 天）",
        ),
        OpenApiParameter(
            name="end_date",
            type=OpenApiTypes.DATE,
            location=OpenApiParameter.QUERY,
            required=False,
            description=f"结束日期（YYYY-MM-DD，与 start_date 同时传入；跨度 ≤{MAX_TREND_SPAN_DAYS} 天）",
        ),
        OpenApiParameter(
            name="days",
            type=OpenApiTypes.INT,
            location=OpenApiParameter.QUERY,
            required=False,
            default=DAYS_WINDOW_DEFAULT,
            description=f"天数窗口（默认 {DAYS_WINDOW_DEFAULT}，运行时上限 {DAYS_WINDOW_UPPER}；start_date/end_date 缺席时生效）",
        ),
    ]


def _parse_int_param(query_params: QueryDict, key: str, default: int, upper: int, lower: int = 1) -> int:
    """仪表盘 query 参数统一解析（M-28 / BF-140：同形 try/except 去重，DR-1）。

    缺省/空值/非法值回退 default，超 upper 时钳位，低于 lower 时抬升（M7：
    limit 负值经 Django QuerySet 切片构造即抛 ValueError「Negative indexing is
    not supported」→ 未处理异常 500，故下界钳位为视图层主修复点；limit=0 由
    空集变 1 条、days=0 由零宽窗口变 1 天，行为变更已在提交说明声明）。
    limit（默认 10/上限 100）与 days（默认 30/上限 365）共用。两者均为非分页
    top-N/时间窗参数，豁免 B4 page/page_size 分页规范（backend-business-rules.md B4 豁免条款）。
    """
    try:
        return max(lower, min(int(query_params.get(key, default) or default), upper))
    except (ValueError, TypeError):
        return default


class DashboardViewSet(LoggingMixin, viewsets.ViewSet):
    # OP-09 方案 A 幽灵路由清理：去掉 ResponseWrapperMixin（本类 8 个 @action 全部直接
    # return success_response，mixin 的 CRUD 五方法毫不出力），hasattr 过滤使基线
    # v1_dashboard_list/create/retrieve/update/destroy 五条永远 500 的幽灵路由不再注册
    # （运行时 404，schema 侧 operation 消失）。
    # http_method_names 仅放行 GET 类：五个标准 CRUD 方法即使被误路由也回 405（双保险）。
    http_method_names = ["get", "head", "options"]
    # [M-07 去伪] 全部 7 个 action 均为 methods=["get"]（只读聚合），本类无写操作，
    # IsAuthenticated 即真实门禁；不存在「写操作仅认证」的越权面（批次2 M-07 核查结论）
    permission_classes = [IsAuthenticated]
    serializer_class = DashboardStatSerializer

    @action(detail=False, methods=["get"])
    def overview(self, request: Any) -> Response:
        # BF-170 批次 3 M-12:合同聚合可见性与 BF-127(合同读=system_admin-only)对齐;
        # D3 拍板——Selector 不 import permissions,由 View 注入布尔
        # [BF-237 口径①] 采购单价合计同理由 View 注入(2026-12-21 拍板):非 system_admin 恒 0 不删键
        stats = DashboardSelector.get_overview_statistics(
            request.user,
            can_view_contracts=is_system_admin(request.user),
            can_view_purchase_price=can_view_asset_purchase_price(request.user),
        )
        return success_response(data=stats)

    @extend_schema(
        summary="最近发放",
        # limit 由 _parse_int_param 解析（缺省/非法回退 10、上限 100），
        # spectacular 无法内省出，故显式声明，避免基线与运行时脱节。
        parameters=[_limit_parameter()],
    )
    @action(detail=False, methods=["get"])
    def recent_out_assets(self, request: Any) -> Response:
        limit = _parse_int_param(request.query_params, "limit", LIMIT_DEFAULT, LIMIT_UPPER)
        result = DashboardSelector.get_recent_out_assets(request.user, limit=limit)
        return success_response(data=result)

    @extend_schema(
        summary="最近回收",
        parameters=[_limit_parameter()],
    )
    @action(detail=False, methods=["get"], url_path="recent_recycle_assets")
    def recent_recycle_assets(self, request: Any) -> Response:
        limit = _parse_int_param(request.query_params, "limit", LIMIT_DEFAULT, LIMIT_UPPER)
        result = DashboardSelector.get_recent_recycle_assets(request.user, limit=limit)
        return success_response(data=result)

    @extend_schema(
        filters=False,  # BF-261 5-7：手工消费键不经 FilterSet，显式声明防基线零参数失真
        parameters=_trend_date_parameters(),
    )
    @action(detail=False, methods=["get"])
    def trend(self, request: Any) -> Response:
        # BF-247 发现 2-1/2-2:原实现单边传参静默回退 days(:103),收口为显式 400 校验
        try:
            date_range = _parse_trend_date_range(request.query_params)
        except ValueError as exc:
            return error_response(message=str(exc), status_code=status.HTTP_400_BAD_REQUEST)
        if date_range is not None:
            start, end = date_range
            result = DashboardSelector.get_asset_trend(
                request.user, start_date=start.isoformat(), end_date=end.isoformat()
            )
        else:
            days = _parse_int_param(request.query_params, "days", DAYS_WINDOW_DEFAULT, DAYS_WINDOW_UPPER)
            result = DashboardSelector.get_asset_trend(request.user, days=days)
        return success_response(data=result)

    @action(detail=False, methods=["get"])
    def department_distribution(self, request: Any) -> Response:
        result = DashboardSelector.get_department_distribution(request.user)
        return success_response(data=result)

    @action(detail=False, methods=["get"], url_path="type_distribution")
    def type_distribution(self, request: Any) -> Response:
        result = DashboardSelector.get_type_distribution(request.user)
        return success_response(data=result)

    @extend_schema(
        filters=False,  # BF-261 5-7：days 手工消费键不经 FilterSet，显式声明防基线零参数失真
        parameters=[_days_parameter()],
    )
    @action(detail=False, methods=["get"], url_path="expiring_assets")
    def expiring_assets(self, request: Any) -> Response:
        days = _parse_int_param(request.query_params, "days", DAYS_WINDOW_DEFAULT, DAYS_WINDOW_UPPER)
        result = DashboardSelector.get_expiring_assets(request.user, days=days)
        return success_response(data=result)

    @action(detail=False, methods=["get"], url_path="maintenance_reminders")
    def maintenance_reminders(self, request: Any) -> Response:
        result = DashboardSelector.get_maintenance_reminders(request.user)
        return success_response(data=result)

"""
通用审计日志查询视图

【AGENTS 规范 - 架构优化】
提供只读的通用审计日志查询 API,与 AssetOperationLog 结构一致。
支持按应用标识、操作类型、操作人、时间范围等维度查询。

设计原则:
1. 只读接口,不允许修改或删除审计记录
2. 统一响应格式(使用 CustomPageNumberPagination + success_response/error_response)
3. 查询逻辑委托给 AuditLogQueryService,View 仅负责参数解析和响应格式化
"""

from typing import Any

from django.http import HttpResponseBase
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema  # type: ignore[attr-defined]
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from core.audit_log_filters import (
    AUDIT_OPERATION_TYPE_DISPLAY_MAP,
    InvalidAuditLogFilters,
    parse_audit_log_filters,
    parse_days,
)
from core.audit_query_service import AuditLogQueryService
from core.audit_read_masker import include_audit_pii, mask_audit_log_for_viewer
from core.excel_export import (
    EXPORT_PAGINATION_PARAMETERS,
    XLSX_EXPORT_RESPONSES,
    ExportPaginationError,
    ExportTooLargeError,
    build_excel_export_response,
    resolve_max_rows,
)
from core.mixins import ResponseWrapperMixin
from core.models_audit import AuditLog
from core.pagination import CustomPageNumberPagination
from core.permissions import IsAuditorOrAdmin
from utils.datetime_utils import isoformat_cst
from utils.response_utils import error_response, success_response


class AuditLogSerializer:
    """审计日志序列化器

    [BF-182 / M-22-F14-A] ip_address 仅系统管理员可见（2026-11-06 拍板 A）：
    视图传入 request → 按角色剔除；未传 request（非 HTTP 上下文）→ 保留字段。
    角色判定复用 core.permissions.is_system_admin 单源（DR-1）。

    [BF-266 R10] include_ip 改名 include_pii 并扩展为读侧 PII 脱敏总开关：
    非 system_admin 时对 authuser 域 record_code/operator_jobcode 与快照 auth_username/email
    掩码（库值/关联键不变，零迁移）；ip_address 仍按同布尔剔除。
    """

    def __init__(self, instance: Any, many: bool = False, *, request: Any = None) -> None:
        self.instance = instance
        self.many = many
        self.include_pii = include_audit_pii(request)

    @property
    def data(self) -> list[dict[Any, Any]] | dict[Any, Any]:
        if self.many:
            return [self._serialize(log) for log in self.instance]
        return self._serialize(self.instance)

    def _serialize(self, log: AuditLog) -> dict[str, Any]:
        data: dict[str, Any] = {
            "pk": log.pk,
            "record_code": log.record_code,
            "app_label": log.app_label,
            "operation_type": log.operation_type,
            "operation_type_display": log.get_operation_type_display(),  # type: ignore[attr-defined]
            "logging_id": log.logging_id,
            "operation_time": isoformat_cst(log.operation_time) if log.operation_time else None,
            "operator_jobcode": log.operator_jobcode,
            "operator_name": log.operator_name,
            "before_data": log.before_data,
            "after_data": log.after_data,
            "description": log.description,
        }
        if self.include_pii:
            data["ip_address"] = log.ip_address
        # 【BF-266 R10】末尾统一过读侧脱敏 masker（include_ip 与 include_pii 共享同一布尔）
        return mask_audit_log_for_viewer(data, include_pii=self.include_pii)


class AuditLogListView(ResponseWrapperMixin, APIView):
    """
    通用审计日志列表查询 API

    【只读接口】
    支持按应用标识、操作类型、操作人、记录编码、时间范围查询审计记录。

    查询参数:
    - app_label: 应用标识(department / employee / authuser)
    - operation_type: 操作类型(create / update / delete / approve / login / logout / permission_change / state_change)
    - operator_jobcode: 操作人工号
    - record_code: 被操作记录编码(精确匹配)
    - start_date: 开始日期(YYYY-MM-DD)
    - end_date: 结束日期(YYYY-MM-DD)
    - days: 最近 N 天(与日期范围互斥)
    """

    permission_classes = [IsAuditorOrAdmin]

    @extend_schema(
        summary="查询通用审计日志",
        description="查询通用审计日志列表,支持多种筛选条件",
        parameters=[
            OpenApiParameter(
                name="app_label",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="应用标识(department / employee / authuser)",
                required=False,
            ),
            OpenApiParameter(
                name="operation_type",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="操作类型",
                enum=["create", "update", "delete", "approve", "login", "logout", "permission_change", "state_change"],
                required=False,
            ),
            OpenApiParameter(
                name="operator_jobcode",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="操作人工号",
                required=False,
            ),
            OpenApiParameter(
                name="record_code",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="被操作记录编码(精确匹配)",
                required=False,
            ),
            OpenApiParameter(
                name="start_date",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="开始日期(YYYY-MM-DD)",
                required=False,
            ),
            OpenApiParameter(
                name="end_date",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="结束日期(YYYY-MM-DD)",
                required=False,
            ),
            OpenApiParameter(
                name="days",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="最近N天(与日期范围互斥)",
                required=False,
            ),
        ],
        responses={
            200: {"description": "审计日志列表"},
            400: {"description": "参数错误"},
        },
    )
    def get(self, request: Any) -> Response:
        """获取审计日志列表"""
        try:
            filters = parse_audit_log_filters(request.query_params)
        except InvalidAuditLogFilters as exc:
            return error_response(message=str(exc))

        # 【AGENTS 规范 - P1-09】调用 Service 层执行查询
        logs = AuditLogQueryService.query_logs(**filters.as_service_kwargs())

        paginator = CustomPageNumberPagination()
        page = paginator.paginate_queryset(logs, request)

        if page is not None:
            serializer = AuditLogSerializer(page, many=True, request=request)
            return paginator.get_paginated_response(serializer.data)  # type: ignore[no-any-return]

        serializer = AuditLogSerializer(logs, many=True, request=request)
        return success_response(data=serializer.data)


class AuditLogExportView(ResponseWrapperMixin, APIView):
    """通用审计日志导出 API（服务端流式 xlsx，P2-04）。

    【安全 - 可见范围】导出与列表共用 ``AuditLogQueryService.query_logs``
    及同一套 ``parse_audit_log_filters``，因此导出可见范围恒等于列表可见
    范围（IsAuditorOrAdmin 全量只读），不会因新增端点而放大。

    【分批导出】缺省 ``limit``/``offset`` 时为全量导出，受服务端
    ``EXPORT_MAX_ROWS`` 兜底保护；调用方可显式传参分批拉取。
    """

    permission_classes = [IsAuditorOrAdmin]

    export_columns: list[dict[str, Any]] = [
        {"header": "记录编码", "field": "record_code"},
        {"header": "应用标识", "field": "app_label"},
        {"header": "操作类型", "field": "operation_type", "display_map": AUDIT_OPERATION_TYPE_DISPLAY_MAP},
        {"header": "操作时间", "field": "operation_time"},
        {"header": "操作人工号", "field": "operator_jobcode"},
        {"header": "操作人姓名", "field": "operator_name"},
        {"header": "操作描述", "field": "description"},
        {"header": "IP地址", "field": "ip_address"},
    ]
    export_filename = "audit_logs.xlsx"
    export_sheet_name = "审计日志"

    @extend_schema(
        summary="导出通用审计日志",
        description=(
            "按与列表接口相同的过滤条件导出审计日志 Excel。"
            f"单次最多导出 {resolve_max_rows()} 条；"
            "超出请缩小筛选范围，或使用 limit/offset 分批导出。"
        ),
        parameters=[
            OpenApiParameter(
                name=name,
                type=param_type,
                location=OpenApiParameter.QUERY,
                description=description,
                required=False,
            )
            for name, param_type, description in (
                ("app_label", OpenApiTypes.STR, "应用标识(department / employee / authuser)"),
                ("operation_type", OpenApiTypes.STR, "操作类型"),
                ("operator_jobcode", OpenApiTypes.STR, "操作人工号"),
                ("record_code", OpenApiTypes.STR, "被操作记录编码(精确匹配)"),
                ("start_date", OpenApiTypes.STR, "开始日期(YYYY-MM-DD)"),
                ("end_date", OpenApiTypes.STR, "结束日期(YYYY-MM-DD)"),
                ("days", OpenApiTypes.INT, "最近N天(与日期范围互斥)"),
            )
        ]
        + EXPORT_PAGINATION_PARAMETERS,
        responses=XLSX_EXPORT_RESPONSES,
    )
    def get(self, request: Any) -> HttpResponseBase:
        """导出审计日志为 Excel"""
        try:
            filters = parse_audit_log_filters(request.query_params)
        except InvalidAuditLogFilters as exc:
            return error_response(message=str(exc), status_code=status.HTTP_400_BAD_REQUEST)

        rows = AuditLogQueryService.query_logs_queryset(**filters.as_service_kwargs())
        # [BF-182 / M-22-F14-A] ip_address 仅系统管理员可见：导出列动态剔除（与列表/详情同口径）；
        # 类级 export_columns 声明保留（OpenAPI 与导出列契约护栏读类属性）。
        columns = self.export_columns
        # 【BF-266 R10】非 system_admin 时：列剔除 ip_address + row_transform 掩码 authuser 域 PII
        # （列表/导出/详情同口径，防「列表脱敏、导出泄露」）
        include_pii = include_audit_pii(request)
        if not include_pii:
            columns = [col for col in columns if col["field"] != "ip_address"]
        row_transform = None if include_pii else lambda log: mask_audit_log_for_viewer(log, include_pii=False)
        try:
            return build_excel_export_response(
                rows=rows,
                columns=columns,
                filename=self.export_filename,
                sheet_name=self.export_sheet_name,
                params=request.query_params,
                row_transform=row_transform,
            )
        except (ExportPaginationError, ExportTooLargeError) as exc:
            return error_response(message=exc.message, status_code=status.HTTP_400_BAD_REQUEST)


class AuditLogDetailView(ResponseWrapperMixin, APIView):
    """
    通用审计日志详情 API

    【只读接口】
    获取单条审计记录的详细信息。
    """

    permission_classes = [IsAuditorOrAdmin]

    @extend_schema(
        summary="获取审计日志详情",
        description="根据 ID 获取单条审计记录的详细信息",
        responses={
            200: {"description": "审计记录详情"},
            404: {"description": "记录不存在"},
        },
    )
    def get(self, request: Any, pk: int) -> Response:
        """获取单条审计记录"""
        log = AuditLogQueryService.get_by_pk(pk)

        if not log:
            return error_response(
                message=f"审计记录 {pk} 不存在",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        serializer = AuditLogSerializer(log, request=request)
        return success_response(data=serializer.data)


class AuditLogByLoggingIdView(ResponseWrapperMixin, APIView):
    """
    通过 logging_id 查询审计记录详情 API

    【只读接口】
    根据 logging_id 获取单条审计记录的详细信息。
    """

    permission_classes = [IsAuditorOrAdmin]

    @extend_schema(
        summary="通过 logging_id 查询审计日志",
        description="根据 logging_id 获取单条审计记录的详细信息",
        parameters=[
            OpenApiParameter(
                name="logging_id",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                description="日志记录唯一标识",
                required=True,
            ),
        ],
        responses={
            200: {"description": "审计记录详情"},
            404: {"description": "记录不存在"},
        },
    )
    def get(self, request: Any, logging_id: str) -> Response:
        """通过 logging_id 获取审计记录"""
        log = AuditLogQueryService.get_by_logging_id(logging_id)

        if not log:
            return error_response(
                message=f"审计记录 {logging_id} 不存在",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        serializer = AuditLogSerializer(log, request=request)
        return success_response(data=serializer.data)


class RecentAuditLogsView(ResponseWrapperMixin, APIView):
    """
    最近审计日志 API

    【只读接口】
    获取最近 N 天的审计日志,用于监控和审计。
    """

    permission_classes = [IsAuditorOrAdmin]

    @extend_schema(
        summary="获取最近审计日志",
        description="获取最近 N 天的审计日志,默认 7 天",
        parameters=[
            OpenApiParameter(
                name="days",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="最近 N 天,默认 7 天",
                default=7,
                required=False,
            ),
        ],
        responses={
            200: {"description": "审计日志列表"},
        },
    )
    def get(self, request: Any) -> Response:
        """获取最近审计日志"""
        # 【第4批·步骤5】days 解析收敛 parse_days（default=7，DR-1 单一实现）；
        # 空串=默认 7 天（原 int("") ValueError→400 的行为变更已在提交说明声明）；
        # 非法/越界经 InvalidAuditLogFilters→error_response（默认 400，文案逐字不变）
        try:
            days_int = parse_days(request.query_params.get("days"), default=7)
        except InvalidAuditLogFilters as exc:
            return error_response(message=str(exc))

        logs = AuditLogQueryService.get_recent_logs(days_int)  # type: ignore[arg-type]

        paginator = CustomPageNumberPagination()
        page = paginator.paginate_queryset(logs, request)

        if page is not None:
            serializer = AuditLogSerializer(page, many=True, request=request)
            return paginator.get_paginated_response(serializer.data)  # type: ignore[no-any-return]

        serializer = AuditLogSerializer(logs, many=True, request=request)
        return success_response(data=serializer.data)


class AuditLogsByAppLabelView(ResponseWrapperMixin, APIView):
    """
    按应用标识查询审计日志 API

    【只读接口】
    获取指定应用的所有审计日志。
    """

    permission_classes = [IsAuditorOrAdmin]

    @extend_schema(
        summary="按应用标识查询审计日志",
        description="获取指定应用的所有审计日志",
        parameters=[
            OpenApiParameter(
                name="app_label",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                description="应用标识(department / employee / authuser)",
                required=True,
            ),
        ],
        responses={
            200: {"description": "审计日志列表"},
            404: {"description": "该应用没有审计记录"},
        },
    )
    def get(self, request: Any, app_label: str) -> Response:
        """获取指定应用的审计日志"""
        logs = AuditLogQueryService.get_logs_by_app_label(app_label)

        if not logs:
            return error_response(
                message=f"应用 {app_label} 没有审计记录",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        paginator = CustomPageNumberPagination()
        page = paginator.paginate_queryset(logs, request)

        if page is not None:
            serializer = AuditLogSerializer(page, many=True, request=request)
            return paginator.get_paginated_response(serializer.data)  # type: ignore[no-any-return]

        serializer = AuditLogSerializer(logs, many=True, request=request)
        return success_response(data=serializer.data)


class AuditLogsByOperatorView(ResponseWrapperMixin, APIView):
    """
    按操作人查询审计日志 API

    【只读接口】
    获取指定操作人的所有审计日志。
    """

    permission_classes = [IsAuditorOrAdmin]

    @extend_schema(
        summary="按操作人查询审计日志",
        description="获取指定操作人的所有审计日志",
        parameters=[
            OpenApiParameter(
                name="operator_jobcode",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                description="操作人工号",
                required=True,
            ),
        ],
        responses={
            200: {"description": "审计日志列表"},
            404: {"description": "该操作人没有审计记录"},
        },
    )
    def get(self, request: Any, operator_jobcode: str) -> Response:
        """获取指定操作人的审计日志"""
        logs = AuditLogQueryService.get_logs_by_operator(operator_jobcode)

        if not logs:
            return error_response(
                message=f"操作人 {operator_jobcode} 没有审计记录",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        paginator = CustomPageNumberPagination()
        page = paginator.paginate_queryset(logs, request)

        if page is not None:
            serializer = AuditLogSerializer(page, many=True, request=request)
            return paginator.get_paginated_response(serializer.data)  # type: ignore[no-any-return]

        serializer = AuditLogSerializer(logs, many=True, request=request)
        return success_response(data=serializer.data)

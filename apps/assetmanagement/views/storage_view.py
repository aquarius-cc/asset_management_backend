"""
仓库管理视图集
"""

from typing import Any

from django.db.models import Count, QuerySet
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import (
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from apps.assetmanagement.models import Storage
from apps.assetmanagement.selectors import StorageSelector
from apps.assetmanagement.serializers import (
    StorageBatchCreateSerializer,
    StorageBatchDeleteSerializer,
    StorageSerializer,
)
from apps.assetmanagement.services import StorageService
from core.batch_mixins import BatchDeleteViewMixin
from core.mixins import LoggingMixin, PaginateAndRespondMixin, ResponseWrapperMixin
from core.pagination import CustomPageNumberPagination
from utils.response_utils import success_response
from utils.user_utils import resolve_operator

from ._mixins import AdminWritePermissionMixin, RecordcodeLookupMixin


# 仓库统计的响应结构。聚合字典由本模块 statistics() 直接构造，故用
# inline_serializer 声明文档结构，不新增运行时 Serializer（避免第二处
# 结构定义）。键与 statistics() 的 success_response 逐一对应。
StorageStatisticsDataSchema = inline_serializer(
    name="StorageStatistics",
    fields={
        "total_storages": serializers.IntegerField(help_text="仓库总数"),
        "by_type": serializers.DictField(
            help_text='按仓库类型分组：{"类型码": {"name": 类型名, "count": 数量}}',
        ),
    },
)


class StorageViewSet(  # type: ignore[misc]
    RecordcodeLookupMixin,
    AdminWritePermissionMixin,
    PaginateAndRespondMixin,
    BatchDeleteViewMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet[Storage],
):
    serializer_class = StorageSerializer
    # [M-07 去伪] 此处 IsAuthenticated 仅为 DRF 兜底默认值，永不生效——真实门禁在
    # AdminWritePermissionMixin.get_permissions()（本类混入）按 admin_actions
    # (create/update/partial_update/destroy/change_status/batch_create/batch_delete)
    # 分发 IsSystemAdmin。回归断言见 tests/test_storage_view_rbac.py
    # （regular_user/dept_manager 写操作 → 403）。改动真实门槛请改 admin_actions，
    # 勿动本行（改了也不会生效，仅制造双源误导）。
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = CustomPageNumberPagination
    lookup_field = "recordcode"
    admin_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "change_status",
        "change_outasset_employee",
        "batch_create",
        "batch_delete",
    ]

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["storage_type"]
    ordering_fields = ["storage_code", "storage_name"]
    ordering = ["storage_code"]

    def _base_queryset(self) -> QuerySet[Storage]:
        """基础查询集:仅过滤软删除记录(Selector 单源;M-06)"""
        return StorageSelector.get_all_storages()

    def get_queryset(self) -> QuerySet[Storage]:
        # RBAC: Storage 为全局资源,仅按软删除过滤
        qs = self._base_queryset()
        keyword = self.request.GET.get("keyword", "").strip()
        if keyword:
            return StorageSelector.search_storages_by_keyword(keyword)
        return qs

    def create(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        operator_jobcode, operator_name = resolve_operator(request.user)
        storage = StorageService.create_storage(
            serializer.validated_data,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return success_response(
            data=StorageSerializer(storage).data,
            message="创建成功",
            status_code=status.HTTP_201_CREATED,
        )

    @extend_schema(
        summary="仓库统计",
        # statistics 返回聚合字典，不是分页实体列表（BF-050 同型）。字段集与
        # 本方法内 success_response 的键逐一对应；drf-spectacular 对手工声明
        # 不做校正，写错即进基线，故用 inline_serializer 显式声明而非依赖推断。
        responses={200: OpenApiResponse(response=StorageStatisticsDataSchema)},
    )
    @action(detail=False, methods=["get"], url_path="statistics")
    def statistics(self, request: Any) -> Response:
        # 与 list 同口径（审查 6-2 收口；§4.2.1 #11 已登记「聚合可由开放 list 派生」）。
        # 带 ?keyword= 时统计筛选后的子集（原 _base_queryset() 为全量口径，属分叉）。
        # 边界：?storage_type= 等声明式筛选仅经 filter_queryset() 作用于 list，
        # 本 action 不过 filter——该分叉登记在案、不在本批范围。
        queryset = self.get_queryset()
        total = queryset.count()
        type_stats_qs = queryset.values("storage_type").annotate(count=Count("id")).order_by("storage_type")
        type_dict = dict(Storage.StorageType.choices)
        type_stats = {}
        for item in type_stats_qs:
            code = item["storage_type"] or ""
            type_stats[code] = {"name": type_dict.get(code, code), "count": item["count"]}
        return success_response(data={"total_storages": total, "by_type": type_stats})

    def destroy(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        storage = self.get_object()
        operator_jobcode, operator_name = resolve_operator(request.user)
        StorageService.delete_storage(
            storage.storage_code,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return success_response(message="删除成功")

    batch_delete_serializer = StorageBatchDeleteSerializer
    batch_delete_service = StorageService.batch_delete_storage

    @action(detail=False, methods=["post"], url_path="batch-create")
    def batch_create(self, request: Any) -> Response:
        serializer = StorageBatchCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        operator_jobcode, operator_name = resolve_operator(request.user)
        result = StorageService.batch_create_storage(
            serializer.validated_data["items"],
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return success_response(
            data={
                "total": result["total"],
                "success_count": result["success_count"],
                "fail_count": result["fail_count"],
                "success_items": [StorageSerializer(item).data for item in result.get("success_items", [])],
                "fail_items": result["fail_items"],
            },
            message=f"批量创建完成,成功 {result['success_count']} 条,失败 {result['fail_count']} 条",
        )

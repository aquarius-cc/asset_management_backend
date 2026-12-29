"""
回收资产管理视图集
"""

from typing import Any

from django.db.models import QuerySet
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.openapi import OpenApiParameter  # type: ignore[attr-defined]
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from apps.assetmanagement.models import RecycleAsset
from apps.assetmanagement.selectors import AssetSelector, RecycleAssetSelector
from apps.assetmanagement.serializers import (
    OutAssetDetailSerializer,
    RecycleAssetBatchCreateSerializer,
    RecycleAssetBatchDeleteSerializer,
    RecycleAssetCreateSerializer,
    RecycleAssetDetailSerializer,
    RecycleAssetListSerializer,
    RecycleAssetUpdateSerializer,
)
from apps.assetmanagement.services import RecycleAssetService
from core.batch_mixins import BatchDeleteViewMixin, BatchResponseHelper
from core.excel_export import FilteredExportMixin
from core.mixins import LoggingMixin, PaginateAndRespondMixin, ResponseWrapperMixin
from core.pagination import CustomPageNumberPagination
from core.permissions import IsAssetAdminOrAbove, request_method, resolve_viewset_permissions
from core.schema import ForceFilterDiscoverySchema
from utils.response_utils import error_response, success_response
from utils.user_utils import resolve_operator

from ._mixins import AdminWritePermissionMixin, RecordcodeLookupMixin


@extend_schema(tags=["回收管理"])
class RecycleAssetViewSet(  # type: ignore[misc]
    RecordcodeLookupMixin,
    AdminWritePermissionMixin,
    FilteredExportMixin,
    PaginateAndRespondMixin,
    BatchDeleteViewMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet[RecycleAsset],
):
    # BF-262: 导出 200 响应为 xlsx 二进制(非 list), spectacular 的 _is_list_view()
    # 启发式会关闭筛选参数发现; 运行时确实消费 filter_backends 三 backend。
    # 机制与边界见 core/schema.py; 名单是 **action 方法名**(OS-2)。
    schema = ForceFilterDiscoverySchema()

    pagination_class = CustomPageNumberPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = [
        "asset_recordcode",
        "operator_employee",
        "outasset_recordcode",
    ]
    search_fields = [
        "asset_recordcode__asset_name",
        "outasset_recordcode__recordcode",
        "operator_employee__employee_name",
    ]
    ordering_fields = ["recycle_asset_date", "recordcode"]
    ordering = ["-recycle_asset_date"]
    lookup_field = "recordcode"
    admin_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "batch_create",
        "batch_delete",
        "cancel_recycle",
        "reissue",
    ]

    # 导出配置
    export_columns = [
        {"header": "资产编码", "field": "asset_recordcode__asset_code"},
        {"header": "资产名称", "field": "asset_recordcode__asset_name"},
        {"header": "回收日期", "field": "recycle_asset_date"},
        {"header": "回收数量", "field": "recycle_asset_number"},
        {"header": "操作人", "field": "operator_employee__employee_name"},
    ]
    export_filename = "recycle_assets_export.xlsx"
    export_sheet_name = "回收记录"

    def get_permissions(self) -> Any:
        """RBAC: 写操作需 IsAssetAdminOrAbove+,读操作需认证

        [BF-250] 本方法为 RecycleAssetViewSet 权限唯一裁决点: 各 action 的
        permission_classes 内联覆写已全部删除(cancel_recycle / reissue),
        新增 action 不得再引入内联 permission_classes。
        """
        return resolve_viewset_permissions(
            self.action, self.admin_actions, IsAssetAdminOrAbove, method=request_method(self)
        )

    def get_serializer_class(self) -> type:
        if self.action == "list":
            return RecycleAssetListSerializer
        elif self.action == "create":
            return RecycleAssetCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return RecycleAssetUpdateSerializer
        return RecycleAssetDetailSerializer

    def get_queryset(self) -> QuerySet[RecycleAsset]:
        # schema 离线导出无认证用户,返回 none() 仅供 spectacular 解析模型,运行时不走此分支
        if getattr(self, "swagger_fake_view", False):
            return RecycleAsset.objects.none()
        # RBAC 行级数据隔离
        if self.action == "list":
            qs = RecycleAssetSelector.get_queryset_for_user(self.request.user)
        else:
            # 【BF-260 6-5 残余】详情专用 with_detail_relations（含 prefetch harddisk_sns），list 分支零触碰
            qs = RecycleAssetSelector.get_queryset_for_user(self.request.user).with_detail_relations()  # type: ignore[attr-defined]

        date_from = self.request.query_params.get("recycle_date_from")
        date_to = self.request.query_params.get("recycle_date_to")
        return RecycleAssetSelector.apply_date_range_filter(qs, date_from, date_to)

    def create(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        recycle = RecycleAssetService.create_recycle_asset(
            serializer.validated_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(
            data=RecycleAssetCreateSerializer(recycle).data, message="回收成功", status_code=status.HTTP_201_CREATED
        )

    def update(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        # RBAC 行级隔离: 经 get_object() 走 get_queryset_for_user, 跨部门对象 404(与 destroy 对齐)
        recycle = self.get_object()
        recordcode = recycle.recordcode
        serializer = RecycleAssetUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        recycle = RecycleAssetService.update_recycle_asset(
            recordcode=recordcode,
            update_data=serializer.validated_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
        )
        return success_response(
            data=RecycleAssetDetailSerializer(recycle, context={"request": request}).data, message="更新成功"
        )

    def partial_update(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        return self.update(request, *args, **kwargs)

    @action(detail=False, methods=["get"], url_path="by-asset/(?P<asset_recordcode_code>[^/.]+)")
    def by_asset(self, request: Any, asset_recordcode_code: Any = None) -> Response:
        visible = AssetSelector.exists_by_code_for_user(asset_recordcode_code, user=request.user)
        if not visible:
            return error_response(message=f"资产 {asset_recordcode_code} 不存在", status_code=404)
        records = RecycleAssetSelector.get_by_asset_code(asset_recordcode_code, user=request.user)
        return self._paginate_and_respond(records)

    @extend_schema(
        parameters=[
            OpenApiParameter(name="recordcode", type=OpenApiTypes.STR, location=OpenApiParameter.PATH, required=True)
        ],
        responses={200: RecycleAssetDetailSerializer},
    )
    @action(detail=False, methods=["get"], url_path="by-outasset/(?P<recordcode>[^/.]+)")
    def by_asset_recordcode(self, request: Any, recordcode: Any = None) -> Response:
        if not recordcode:
            return error_response(message="请提供出库记录编码", status_code=400)
        from apps.assetmanagement.selectors import RecycleAssetSelector

        record = RecycleAssetSelector.get_by_outasset_recordcode(recordcode, user=request.user)
        if record is None:
            return error_response(message=f"未找到出库记录 {recordcode} 对应的回收记录", status_code=404)
        # [BF-237 口径①] 本 action 不在 admin_actions 内 → 未登记 GET 落 IsAuthenticated,
        # regular_user 可达;嵌套 asset 内采购单价由 RecycleAssetDetailSerializer.__init__
        # 显式剔除(嵌套子实例自身看不到 context,DRF deepcopy 重建机制)。
        serializer = RecycleAssetDetailSerializer(record, context={"request": request})
        return success_response(data=serializer.data, message="查询成功")

    @action(detail=False, methods=["post"], url_path="batch-create")
    def batch_create(self, request: Any) -> Response:
        serializer = RecycleAssetBatchCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        storage_obj = serializer.validated_data.get("recycle_asset_storage")
        recycle_person_obj = serializer.validated_data.get("recycle_asset_recycle_person_jobcode")

        storage_code = storage_obj.storage_code if storage_obj else None
        person_jobcode = recycle_person_obj.employee_jobcode if recycle_person_obj else None

        mapped_items = []
        for item in serializer.validated_data["items"]:
            mapped = {
                "outasset_recordcode": item["outasset_recordcode_code"].recordcode,
                "recycle_asset_date": item.get("recycle_date"),
                "recycle_type": item.get("recycle_type"),
                "recycle_asset_description": item.get("recycle_description", ""),
            }
            if storage_code:
                mapped["recycle_asset_storage"] = storage_code
            if person_jobcode:
                mapped["recycle_asset_recycle_person_jobcode"] = person_jobcode
            mapped_items.append(mapped)

        result = RecycleAssetService.batch_create_recycle_asset(
            mapped_items,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        # 【DR-1/B-8】响应组装复用 BatchResponseHelper; input_data 以用户原始输入回显
        return BatchResponseHelper.create_response(
            result,
            RecycleAssetCreateSerializer,
            message=f"批量回收完成,成功 {result['success_count']} 条,失败 {result['fail_count']} 条",
            request_items=serializer.initial_data.get("items"),
        )

    def destroy(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        asset_recordcode = self.get_object()
        result = RecycleAssetService.batch_delete_recycle_asset(
            recordcodes=[asset_recordcode.recordcode],
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        if result["fail_count"] > 0:
            fail_item = result["fail_items"][0]
            return error_response(
                message=fail_item["error_message"],
                status_code=400,
                errors={"error_code": fail_item.get("error_code")},
            )
        return success_response(message="删除成功")

    batch_delete_serializer = RecycleAssetBatchDeleteSerializer
    batch_delete_service = RecycleAssetService.batch_delete_recycle_asset
    # RBAC 行级隔离(B12): 批量删除传 user, Service 内对跨部门不可见记录按不存在处理
    batch_delete_passes_user = True

    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel_recycle(self, request: Any, recordcode: Any = None) -> Response:
        """POST /recycle-assets/{recordcode}/cancel/ — 取消回收,恢复资产到在用状态"""
        recycle = self.get_object()
        result = RecycleAssetService.batch_delete_recycle_asset(
            recordcodes=[recycle.recordcode],
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        if result["fail_count"] > 0:
            fail_item = result["fail_items"][0]
            return error_response(
                message=fail_item["error_message"],
                status_code=400,
                errors={"error_code": fail_item.get("error_code")},
            )
        return success_response(message="取消回收成功,资产状态已恢复为在用")

    @action(detail=True, methods=["post"], url_path="reissue")
    def reissue(self, request: Any, recordcode: Any = None) -> Response:
        """POST /recycle-assets/{recordcode}/reissue/ — 重新发放已回收资产"""
        # RBAC 行级隔离: 经 get_object() 走 get_queryset_for_user, 跨部门对象 404
        recycle = self.get_object()
        outasset = RecycleAssetService.reissue_recycle_asset(
            recordcode=recycle.recordcode,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(
            data=OutAssetDetailSerializer(outasset).data,
            message="重新发放成功",
            status_code=status.HTTP_201_CREATED,
        )

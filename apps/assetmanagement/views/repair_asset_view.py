"""
维修记录视图集 - 独立文件(DR-5 拆分自 asset_lifecycle_view.py)。

Class:
  - RepairAssetViewSet: 维修记录视图集(路由前缀 repair-assets/)
    - list/create/update/destroy: 标准CRUD(destroy 守卫:in_progress 拒绝)
    - batch_delete: 批量删除维修记录(进行中的记录跳过并返回失败明细)

调用链:
  urls.py -> RepairAssetViewSet -> RepairAssetService/RepairAssetSelector/serializers
"""

from typing import Any

from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiExample, OpenApiResponse, extend_schema, extend_schema_view
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from apps.assetmanagement.models import RepairAsset
from apps.assetmanagement.schemas.repair_schemas import RepairBatchDeleteData
from apps.assetmanagement.selectors import RepairAssetSelector
from apps.assetmanagement.selectors.asset_selector import AssetSelector
from apps.assetmanagement.serializers import (
    RepairAssetBatchDeleteSerializer,
    RepairAssetCreateSerializer,
    RepairAssetDetailSerializer,
    RepairAssetListSerializer,
    RepairAssetUpdateSerializer,
)
from apps.assetmanagement.services.asset_lifecycle_mixin import AssetLifecycleMixin
from apps.assetmanagement.services.repair_asset_service import RepairAssetService
from core.batch_mixins import BatchDeleteViewMixin
from core.excel_export import FilteredExportMixin
from core.mixins import LoggingMixin, PaginateAndRespondMixin, ResponseWrapperMixin
from core.pagination import CustomPageNumberPagination
from core.permissions import IsAssetAdminOrAbove, request_method, resolve_viewset_permissions
from core.schema import ForceFilterDiscoverySchema
from utils.response_utils import error_response, success_response
from utils.user_utils import resolve_operator

from ._mixins import AdminWritePermissionMixin, RecordcodeLookupMixin


@extend_schema_view(
    list=extend_schema(
        summary="获取维修记录列表",
        description="分页查询维修记录列表,支持筛选、搜索和排序",
        tags=["维修记录"],
    ),
    create=extend_schema(
        summary="创建维修记录",
        description="创建一条新的维修记录",
        tags=["维修记录"],
    ),
    retrieve=extend_schema(
        summary="获取维修记录详情",
        description="根据记录码获取单条维修记录的详细信息",
        tags=["维修记录"],
    ),
    update=extend_schema(
        summary="更新维修记录",
        description="更新维修记录的完整信息",
        tags=["维修记录"],
    ),
    partial_update=extend_schema(
        summary="部分更新维修记录",
        description="部分更新维修记录信息",
        tags=["维修记录"],
    ),
    destroy=extend_schema(
        summary="删除维修记录",
        description="删除指定的维修记录(进行中的记录拒绝)",
        tags=["维修记录"],
    ),
    batch_delete=extend_schema(
        summary="批量删除维修记录",
        description="批量删除维修记录(进行中的记录将被跳过并返回失败明细)",
        operation_id="repair_asset_batch_delete",
        tags=["维修记录"],
        request=RepairAssetBatchDeleteSerializer,
        responses={
            200: OpenApiResponse(
                response=RepairBatchDeleteData,
                description="批量删除完成",
                examples=[
                    OpenApiExample(
                        "成功",
                        value={
                            "code": 0,
                            "message": "批量删除完成,成功 3 条,失败 0 条",
                            "data": {
                                "total": 3,
                                "success_count": 3,
                                "fail_count": 0,
                                "success_ids": ["RP001", "RP002", "RP003"],
                                "fail_items": [],
                            },
                        },
                    )
                ],
            ),
            400: OpenApiResponse(description="参数错误"),
        },
    ),
)
class RepairAssetViewSet(  # type: ignore[misc]
    RecordcodeLookupMixin,
    AdminWritePermissionMixin,
    FilteredExportMixin,
    PaginateAndRespondMixin,
    BatchDeleteViewMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet[RepairAsset],
):
    # BF-262: 导出 200 响应为 xlsx 二进制(非 list), spectacular 的 _is_list_view()
    # 启发式会关闭筛选参数发现; 运行时确实消费 filter_backends 三 backend。
    # 机制与边界见 core/schema.py; 名单是 **action 方法名**(OS-2)。
    schema = ForceFilterDiscoverySchema()

    # RepairAssetSelector.get_repair_assets_for_list() 不需要 RBAC,可用作类属性
    pagination_class = CustomPageNumberPagination
    lookup_field = "recordcode"
    # 与原内联元组逐项等价: 漏项即权限放宽(BF-037 校验锚)
    admin_actions = ["create", "update", "partial_update", "destroy", "batch_delete"]

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ["asset_recordcode__asset_name", "repair_reason"]
    ordering_fields = ["repair_date", "created_at"]
    ordering = ["-repair_date"]

    # 导出配置（D-4: 此前挂 ExportExcelMixin 未配列, export 必 500「未配置导出列」）
    export_columns = [
        {"header": "资产编码", "field": "asset_recordcode__asset_code"},
        {"header": "资产名称", "field": "asset_recordcode__asset_name"},
        {"header": "送修日期", "field": "repair_date"},
        {"header": "预计完成日期", "field": "expected_return_date"},
        {"header": "维修状态", "field": "repair_status", "display_map": dict(RepairAsset.RepairStatus.choices)},
        {"header": "维修操作人", "field": "operator_employee__employee_name"},
    ]
    export_filename = "repair_assets_export.xlsx"
    export_sheet_name = "维修记录"

    def get_permissions(self) -> Any:
        return resolve_viewset_permissions(
            self.action, self.admin_actions, IsAssetAdminOrAbove, method=request_method(self)
        )

    def get_queryset(self) -> Any:
        # schema 离线导出无认证用户,返回 none() 仅供 spectacular 解析模型,运行时不走此分支
        if getattr(self, "swagger_fake_view", False):
            return RepairAsset.objects.none()
        return RepairAssetSelector.get_queryset_for_user(self.request.user)

    def get_serializer_class(self) -> type:
        if self.action == "list":
            return RepairAssetListSerializer
        elif self.action == "create":
            return RepairAssetCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return RepairAssetUpdateSerializer
        return RepairAssetDetailSerializer

    def create(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        """通过 RepairAssetService 创建,确保防重复校验"""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        asset = data.get("asset_recordcode")

        operator_jobcode, operator_name = resolve_operator(request.user)
        repair_record = RepairAssetService.create_repair_asset(
            asset_code=asset.asset_code,
            repair_reason=data.get("repair_reason", ""),
            repair_date=str(data.get("repair_date", "")),
            repair_description=data.get("repair_description", ""),
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            user=request.user,
        )

        return success_response(
            data=RepairAssetDetailSerializer(repair_record).data,
            message="创建成功",
            status_code=status.HTTP_201_CREATED,
        )

    def destroy(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        """删除维修记录(进行中的记录拒绝,防止资产卡死 repairing)"""
        obj = self.get_object()
        AssetLifecycleMixin.delete_repair_asset(
            recordcode=obj.recordcode,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(data={"recordcode": obj.recordcode}, message="删除成功")

    batch_delete_serializer = RepairAssetBatchDeleteSerializer
    batch_delete_service = AssetLifecycleMixin.batch_delete_repair_asset
    batch_delete_passes_user = True

    @action(detail=False, methods=["get"], url_path="by-asset/(?P<asset_code>[^/.]+)")
    def by_asset(self, request: Any, asset_code: Any = None) -> Response:
        visible = AssetSelector.exists_by_code_for_user(asset_code, user=request.user)
        if not visible:
            return error_response(message=f"资产 {asset_code} 不存在", status_code=404)
        records = RepairAssetSelector.get_by_asset_code(asset_code, user=request.user)
        page = self.paginate_queryset(records)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(records, many=True)
        return success_response(data=serializer.data, message="查询成功")

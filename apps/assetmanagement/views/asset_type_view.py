"""
资产类型管理视图集
"""

from typing import Any

from django.db.models import QuerySet
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from apps.assetmanagement.models import AssetType
from apps.assetmanagement.selectors import AssetTypeSelector
from apps.assetmanagement.serializers import (
    AssetTypeBatchCreateSerializer,
    AssetTypeBatchDeleteSerializer,
    AssetTypeSerializer,
    AssetTypeUpdateSerializer,
)
from apps.assetmanagement.services import AssetTypeService
from core.batch_mixins import BatchDeleteViewMixin, BatchResponseHelper
from core.mixins import LoggingMixin, PaginateAndRespondMixin, ResponseWrapperMixin
from core.pagination import CustomPageNumberPagination
from core.permissions import IsSystemAdmin, request_method, resolve_viewset_permissions
from utils.response_utils import success_response
from utils.user_utils import resolve_operator

from ._mixins import AdminWritePermissionMixin, RecordcodeLookupMixin


class AssetTypeViewSet(  # type: ignore[misc]
    RecordcodeLookupMixin,
    AdminWritePermissionMixin,
    PaginateAndRespondMixin,
    BatchDeleteViewMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet[AssetType],
):
    serializer_class = AssetTypeSerializer
    pagination_class = CustomPageNumberPagination
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = "recordcode"

    def get_queryset(self) -> QuerySet[AssetType]:
        # RBAC: AssetType 为全局资源,仅按软删除过滤(Selector 单源;M-06)
        return AssetTypeSelector.get_all_asset_types()

    def get_serializer_class(self):  # type: ignore[no-untyped-def]
        """【M6】update/partial_update 使用白名单 AssetTypeUpdateSerializer(编码/层级字段只读);其余沿用基类"""
        if self.action in ("update", "partial_update"):
            return AssetTypeUpdateSerializer
        return super().get_serializer_class()

    def perform_update(self, serializer) -> None:  # type: ignore[no-untyped-def]
        """【M6】更新委托 AssetTypeService(白名单/行锁/重名映射/审计统一在服务层)"""
        operator_jobcode, operator_name = resolve_operator(self.request.user)  # type: ignore[arg-type]
        AssetTypeService.update_asset_type(
            serializer.instance.type_code,
            dict(serializer.validated_data),
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        serializer.instance.refresh_from_db()

    admin_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "batch_delete",
        "batch_create",
    ]

    def get_permissions(self) -> Any:
        """RBAC: 写操作需 IsSystemAdmin+,读操作需认证"""
        return resolve_viewset_permissions(self.action, self.admin_actions, IsSystemAdmin, method=request_method(self))

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["type_code", "type_name", "level"]
    search_fields = ["type_code", "type_name"]
    ordering_fields = ["type_code", "type_name", "sort_order"]
    ordering = ["sort_order", "type_code"]

    def create(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        operator_jobcode, operator_name = resolve_operator(request.user)
        asset_type = AssetTypeService.create_asset_type(
            serializer.validated_data,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return success_response(
            data=AssetTypeSerializer(asset_type).data, message="创建成功", status_code=status.HTTP_201_CREATED
        )

    def destroy(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        asset_type = self.get_object()
        operator_jobcode, operator_name = resolve_operator(request.user)
        AssetTypeService.delete_asset_type(
            asset_type.type_code,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return success_response(message="删除成功")

    batch_delete_serializer = AssetTypeBatchDeleteSerializer
    batch_delete_service = AssetTypeService.batch_delete_asset_type

    @action(detail=False, methods=["post"], url_path="batch-create")
    def batch_create(self, request: Any) -> Response:
        serializer = AssetTypeBatchCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        operator_jobcode, operator_name = resolve_operator(request.user)
        result = AssetTypeService.batch_create_asset_type(
            serializer.validated_data["items"],
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        # 【DR-1 收敛】many=True 与逐条序列化等价性由 test_b5_many_vs_itemwise 实证锁定
        return BatchResponseHelper.create_response(
            result,
            AssetTypeSerializer,
            message=f"批量创建完成,成功 {result['success_count']} 条,失败 {result['fail_count']} 条",
            request_items=serializer.initial_data.get("items"),
        )

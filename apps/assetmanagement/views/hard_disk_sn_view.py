"""
硬盘序列号管理视图集
"""

from typing import Any

from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from apps.assetmanagement.models import HardDiskSN
from apps.assetmanagement.selectors import AssetSelector, HardDiskSNSelector
from apps.assetmanagement.serializers import (
    HardDiskSNBatchSerializer,
    HardDiskSNSerializer,
)
from apps.assetmanagement.services import HardDiskSNService
from core.excel_export import FilteredExportMixin
from core.mixins import LoggingMixin, PaginateAndRespondMixin, ResponseWrapperMixin
from core.permissions import IsAssetAdminOrAbove, request_method, resolve_viewset_permissions
from core.schema import ForceFilterDiscoverySchema
from utils.response_utils import error_response, success_response
from utils.user_utils import resolve_operator

from ._mixins import AdminWritePermissionMixin, RecordcodeLookupMixin


class HardDiskSNViewSet(  # type: ignore[misc]
    RecordcodeLookupMixin,
    AdminWritePermissionMixin,
    FilteredExportMixin,
    PaginateAndRespondMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet[HardDiskSN],
):
    # BF-262: 导出 200 响应为 xlsx 二进制(非 list), spectacular 的 _is_list_view()
    # 启发式会关闭筛选参数发现; 运行时确实消费 filter_backends 三 backend。
    # 机制与边界见 core/schema.py; 名单是 **action 方法名**(OS-2)。
    schema = ForceFilterDiscoverySchema()

    serializer_class = HardDiskSNSerializer
    # P2-04: 挂 ExportExcelMixin,导出经 resolve_viewset_permissions -> CanExportExcel
    export_columns = [
        {"header": "资产编码", "field": "asset_recordcode__asset_code"},
        {"header": "资产名称", "field": "asset_recordcode__asset_name"},
        {"header": "硬盘序列号", "field": "harddisk_sn_code"},
        {"header": "硬盘类型", "field": "harddisk_type", "display_map": dict(HardDiskSN.HarddiskType.choices)},
        {"header": "硬盘容量", "field": "harddisk_capacity"},
        {"header": "硬盘状态", "field": "harddisk_status", "display_map": dict(HardDiskSN.HarddiskStatus.choices)},
        {"header": "硬盘描述", "field": "harddisk_description"},
    ]
    export_filename = "harddisk_sn_export.xlsx"
    export_sheet_name = "硬盘序列号"
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["harddisk_status", "harddisk_type", "asset_recordcode"]
    search_fields = ["harddisk_sn_code", "harddisk_description"]
    ordering_fields = ["created_at", "harddisk_sn_code"]
    ordering = ["-created_at"]
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = "recordcode"
    admin_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "batch_save",
    ]

    def get_queryset(self) -> Any:
        # schema 离线导出无认证用户,返回 none() 仅供 spectacular 解析模型,运行时不走此分支
        if getattr(self, "swagger_fake_view", False):
            return HardDiskSN.objects.none()
        # RBAC 行级数据隔离(硬盘通过 asset_recordcode 关联到 Asset)
        return HardDiskSNSelector.get_queryset_for_user(self.request.user)

    def get_permissions(self) -> Any:
        """RBAC: 写操作需 IsAssetAdminOrAbove+,读操作需认证"""
        # search_by_serial_number 为 POST 语义的查询端点(序列号走请求体), 行级隔离由
        # get_queryset 兜底, 对全体登录用户开放 —— [M-09] 写方法 fail-closed 显式豁免
        return resolve_viewset_permissions(
            self.action,
            self.admin_actions,
            IsAssetAdminOrAbove,
            action_overrides={"search_by_serial_number": permissions.IsAuthenticated},
            method=request_method(self),
        )

    def create(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        harddisk = HardDiskSNService.create(
            data=serializer.validated_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(
            data=HardDiskSNSerializer(harddisk).data,
            message="创建成功",
            status_code=status.HTTP_201_CREATED,
        )

    def update(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        # RBAC 行级隔离: 经 get_object() 走 get_queryset_for_user, 跨部门对象 404
        harddisk = self.get_object()
        recordcode = harddisk.recordcode
        serializer = self.get_serializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        harddisk = HardDiskSNService.update(
            recordcode=recordcode,
            update_data=serializer.validated_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(data=HardDiskSNSerializer(harddisk).data, message="更新成功")

    def partial_update(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        return self.update(request, *args, **kwargs)

    def destroy(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        # RBAC 行级隔离: 经 get_object() 走 get_queryset_for_user, 跨部门对象 404
        harddisk = self.get_object()
        recordcode = harddisk.recordcode
        HardDiskSNService.delete(
            recordcode=recordcode,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
        )
        return success_response(message="删除成功")

    @action(detail=False, methods=["post"])
    def search_by_serial_number(self, request: Any) -> Response:
        serial = request.data.get("harddisk_sn_code")
        if not serial:
            return error_response(message="请提供硬盘序列号", status_code=400)
        record = HardDiskSNSelector.apply_sn_filter(self.get_queryset(), serial).first()
        if record is None:
            return error_response(message="硬盘序列号不存在", status_code=404)
        serializer = self.get_serializer(record)
        return success_response(data=serializer.data)

    @action(detail=False, methods=["get"], url_path="by-asset/(?P<asset_code>[^/.]+)")
    def by_asset(self, request: Any, asset_code: Any = None) -> Response:
        visible_asset = AssetSelector.exists_by_code_for_user(asset_code, user=request.user)
        if not visible_asset:
            return error_response(message=f"资产 {asset_code} 不存在", status_code=404)
        records = HardDiskSNSelector.apply_asset_code_filter(self.get_queryset(), asset_code)
        page = self.paginate_queryset(records)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(records, many=True)
        return success_response(data=serializer.data)

    @action(detail=False, methods=["post"], url_path="batch-save")
    def batch_save(self, request: Any) -> Response:
        serializer = HardDiskSNBatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = HardDiskSNService.batch_save(
            asset_recordcode=serializer.validated_data["asset_recordcode"],
            disks=serializer.validated_data["disks"],
            user=request.user,
        )
        return success_response(
            data=result,
            message=f"批量保存成功,新增 {result['created']} 条,更新 {result['updated']} 条",
            status_code=status.HTTP_200_OK,
        )

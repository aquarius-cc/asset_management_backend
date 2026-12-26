"""
待报废资产视图集

提供待报废资产的 CRUD 操作和审批功能。
业务流程:待报废审批通过后,自动流转为已报废资产。
"""

from typing import Any

from django.db.models import Count
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from apps.assetmanagement.models import DamagedAsset
from apps.assetmanagement.selectors import AssetSelector, DamagedAssetSelector
from apps.assetmanagement.serializers import (
    DamagedAssetApproveSerializer,
    DamagedAssetBatchDeleteSerializer,
    DamagedAssetCreateSerializer,
    DamagedAssetDetailSerializer,
    DamagedAssetListSerializer,
    DamagedAssetSerializer,
    DamagedAssetUpdateSerializer,
    WasteAssetDetailSerializer,
)
from apps.assetmanagement.services import DamagedAssetService
from core.batch_mixins import BatchDeleteViewMixin
from core.excel_export import FilteredExportMixin
from core.mixins import LoggingMixin, PaginateAndRespondMixin, ResponseWrapperMixin
from core.pagination import CustomPageNumberPagination
from core.permissions import IsDeptManagerOrAbove, request_method, resolve_viewset_permissions
from core.schema import ForceFilterDiscoverySchema
from utils.response_utils import error_response, success_response
from utils.user_utils import resolve_operator

from ._mixins import AdminWritePermissionMixin, RecordcodeLookupMixin


class DamagedAssetViewSet(  # type: ignore[misc]
    RecordcodeLookupMixin,
    AdminWritePermissionMixin,
    FilteredExportMixin,
    PaginateAndRespondMixin,
    BatchDeleteViewMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet[DamagedAsset],
):
    # BF-262: 导出 200 响应为 xlsx 二进制(非 list), spectacular 的 _is_list_view()
    # 启发式会关闭筛选参数发现; 运行时确实消费 filter_backends 三 backend
    # (approval_status / search / ordering)。机制与边界见 core/schema.py;
    # 名单是 **action 方法名**(OS-2)。
    schema = ForceFilterDiscoverySchema()

    # DR-3: 类属性使用 Selector(无 RBAC),实际查询由 get_queryset 覆盖
    serializer_class = DamagedAssetSerializer
    pagination_class = CustomPageNumberPagination
    lookup_field = "recordcode"
    # 报废审批行(规则 :142): 单条 create 与 batch_delete/审批同权, asset_admin ❌(方案 A / BF-037)
    admin_actions = ["create", "update", "partial_update", "destroy", "approve", "reject", "batch_delete"]

    # 导出配置
    export_columns = [
        {"header": "资产编码", "field": "asset_recordcode__asset_code"},
        {"header": "资产名称", "field": "asset_recordcode__asset_name"},
        {"header": "审批状态", "field": "approval_status"},
        {"header": "原状态", "field": "original_status"},
        {"header": "损坏数量", "field": "damaged_asset_number"},
        {"header": "损坏日期", "field": "damaged_date"},
    ]
    export_filename = "damaged_assets_export.xlsx"
    export_sheet_name = "待报废资产"

    def get_permissions(self) -> Any:
        """RBAC: 写操作(含单条 create)需 IsDeptManagerOrAbove+,读操作需认证"""
        return resolve_viewset_permissions(
            self.action, self.admin_actions, IsDeptManagerOrAbove, method=request_method(self)
        )

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["approval_status"]
    search_fields = ["asset_recordcode__asset_name"]
    ordering_fields = ["damaged_date"]
    ordering = ["-damaged_date"]

    def get_serializer_class(self) -> type:
        if self.action == "list":
            return DamagedAssetListSerializer
        elif self.action == "create":
            return DamagedAssetCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return DamagedAssetUpdateSerializer
        elif self.action in ["approve", "reject"]:
            return DamagedAssetApproveSerializer
        return DamagedAssetDetailSerializer

    def get_queryset(self) -> Any:
        # schema 离线导出无认证用户,返回 none() 仅供 spectacular 解析模型,运行时不走此分支
        if getattr(self, "swagger_fake_view", False):
            return DamagedAsset.objects.none()
        # RBAC 行级数据隔离(所有动作统一限权)
        return DamagedAssetSelector.get_queryset_for_user(self.request.user).with_asset_details()  # type: ignore[attr-defined]

    def _export_base_queryset(self) -> Any:
        """P2-04 + BF-262: 导出基集恒为待审批行，筛选叠加于其上（pending 最内层）。

        页面 getList(DamagedAssetDetails.vue:189) 与 performSearch(:251-263) 均强制
        ``approval_status='pending'``，故页面「当前筛选结果」= pending ∧ search(keyword)。
        BF-262 统一 opt-in 后：``FilteredExportMixin.get_export_queryset`` 在本基集之上
        叠加 ``filter_queryset``（approval_status / search / ordering），故导出行集 ==
        页面当前筛选结果。

        【不变量】``apply_pending_approval_filter`` 必须在**最内层**（本方法内），
        否则 approved/rejected 行会泄进「待报废」导出（P2-04 回归）；结构由
        test_p2_04_export_endpoints.py 锁定。

        【fail-closed 语义】手动传 ``?approval_status=approved`` 时，外层 DjangoFilterBackend
        与内层 pending 收窄取交集得**空集**（不泄数据）——这是有意的 fail-closed，
        而非缺陷：页面无审批状态筛选 UI，该参数只可能来自手工构造请求。
        """
        return DamagedAssetSelector.apply_pending_approval_filter(self.get_queryset())

    def destroy(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        obj = self.get_object()
        asset_recordcode = obj.asset_recordcode.recordcode if obj.asset_recordcode else None
        if not asset_recordcode:
            return error_response(message="关联资产不存在", status_code=400)
        DamagedAssetService.cancel_asset_recordcode(
            asset_recordcode_code=asset_recordcode,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(message="取消待报废申请成功")

    def create(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        damaged_data = serializer.validated_data
        damaged_data["asset_recordcode"] = damaged_data.get("asset_recordcode")
        damaged_data["damaged_date"] = damaged_data.get("damaged_date", timezone.localdate())  # 【MA-13】CST 日历日
        damaged_data["damaged_asset_description"] = damaged_data.get("damaged_asset_description", "")
        damaged_data["damaged_asset_number"] = damaged_data.get("damaged_asset_number", 1)
        damaged_asset = DamagedAssetService.create_damaged_asset(
            damaged_data=damaged_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(
            data=DamagedAssetCreateSerializer(damaged_asset).data,
            message="创建待报废记录成功",
            status_code=status.HTTP_201_CREATED,
        )

    def update(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        """BE-H2: 通过 Service 层更新,含 select_for_update + @transaction.atomic"""
        obj = self.get_object()
        serializer = self.get_serializer(obj, data=request.data, partial=False)
        serializer.is_valid(raise_exception=True)
        updated = DamagedAssetService.update_damaged_asset(
            recordcode=obj.recordcode,
            update_data=serializer.validated_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(data=DamagedAssetUpdateSerializer(updated).data, message="更新待报废记录成功")

    def partial_update(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        """BE-H2: 通过 Service 层更新,含 select_for_update + @transaction.atomic"""
        obj = self.get_object()
        serializer = self.get_serializer(obj, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = DamagedAssetService.update_damaged_asset(
            recordcode=obj.recordcode,
            update_data=serializer.validated_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(data=DamagedAssetUpdateSerializer(updated).data, message="更新待报废记录成功")

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request: Any, recordcode: Any = None, **kwargs: Any) -> Response:
        obj = self.get_object()
        asset_recordcode = obj.asset_recordcode.recordcode if obj.asset_recordcode else None
        if not asset_recordcode:
            return error_response(message="关联资产不存在", status_code=400)
        approver_jobcode = request.user.auth_username
        operator_name = request.user.auth_username
        result = DamagedAssetService.approve_asset_recordcode(
            asset_recordcode_code=asset_recordcode,
            approver_jobcode=approver_jobcode,
            operator_name=operator_name,
            user=request.user,
        )
        return success_response(
            data={
                "damaged_asset": DamagedAssetDetailSerializer(result["damaged_asset"]).data,
                "waste_asset": WasteAssetDetailSerializer(result["waste_asset"]).data,
            },
            message="审批通过,已报废记录已创建",
        )

    @action(detail=True, methods=["post"], url_path="reject")
    def reject(self, request: Any, recordcode: Any = None, **kwargs: Any) -> Response:
        obj = self.get_object()
        asset_recordcode = obj.asset_recordcode.recordcode if obj.asset_recordcode else None
        if not asset_recordcode:
            return error_response(message="关联资产不存在", status_code=400)
        approver_jobcode = request.user.auth_username
        operator_name = request.user.auth_username
        result = DamagedAssetService.reject_asset_recordcode(
            asset_recordcode_code=asset_recordcode,
            approver_jobcode=approver_jobcode,
            operator_name=operator_name,
            user=request.user,
        )
        return success_response(data=DamagedAssetDetailSerializer(result).data, message="审批拒绝成功")

    @action(detail=False, methods=["get"], url_path="by-asset/(?P<asset_recordcode>[^/.]+)")
    def by_asset(self, request: Any, asset_recordcode: Any = None) -> Response:
        visible = AssetSelector.exists_by_code_for_user(asset_recordcode, user=request.user)
        if not visible:
            return error_response(message=f"资产 {asset_recordcode} 不存在", status_code=404)
        records = DamagedAssetSelector.get_by_asset_code(asset_recordcode, user=request.user)
        return self._paginate_and_respond(records)

    @action(detail=False, methods=["get"])
    def statistics(self, request: Any) -> Response:
        queryset = self.get_queryset()
        total = queryset.count()
        status_stats = queryset.values("approval_status").annotate(count=Count("id")).order_by("approval_status")
        status_dict = dict(DamagedAsset.ApprovalStatus.choices)
        by_status = {
            item["approval_status"]: {
                "name": status_dict.get(item["approval_status"], item["approval_status"]),
                "count": item["count"],
            }
            for item in status_stats
        }
        return success_response(data={"total_damaged": total, "by_status": by_status})

    batch_delete_serializer = DamagedAssetBatchDeleteSerializer
    batch_delete_service = DamagedAssetService.batch_delete_asset_recordcodes
    batch_delete_passes_user = True

"""
资产管理视图集
"""

from typing import Any

from django.db.models import QuerySet
from django.http import HttpResponse
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.openapi import OpenApiParameter  # type: ignore[attr-defined]
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from apps.assetmanagement.models import Asset
from apps.assetmanagement.selectors import AssetSelector
from apps.assetmanagement.serializers import (
    AssetBatchCreateSerializer,
    AssetBatchDeleteSerializer,
    AssetCreateSerializer,
    AssetDetailSerializer,
    AssetListSerializer,
    AssetOperationLogSerializer,
    AssetUpdateSerializer,
    CombinedAssetSerializer,
    ContractDetailSerializer,
    RepairAssetDetailSerializer,
)
from apps.assetmanagement.services import AssetService, RepairAssetService
from core.batch_mixins import BatchDeleteViewMixin, BatchResponseHelper
from core.field_visibility import PurchasePriceExportColumnMixin
from core.mixins import LoggingMixin, PaginateAndRespondMixin, ResponseWrapperMixin
from core.pagination import CustomPageNumberPagination
from core.permissions import (
    IsAssetAdminOrAbove,
    IsSystemAdmin,
    can_view_asset_purchase_price,
    request_method,
    resolve_viewset_permissions,
)
from utils.response_utils import error_response, success_response
from utils.user_utils import resolve_operator

from ._mixins import AdminWritePermissionMixin, RecordcodeLookupMixin


ASSET_STATUS_MAP = dict(Asset.ASSET_STATUS_CHOICES)


class AssetViewSet(  # type: ignore[misc]
    RecordcodeLookupMixin,
    AdminWritePermissionMixin,
    PurchasePriceExportColumnMixin,
    PaginateAndRespondMixin,
    BatchDeleteViewMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet[Asset],
):
    pagination_class = CustomPageNumberPagination
    lookup_field = "recordcode"
    admin_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "batch_create",
        "batch_delete",
        "change_status",
        "change_outasset_employee",
        "found_and_return",
        "repair",
        "repair_done",
        "repair_failed",
        "mark_broken",
        "mark_lost",
    ]

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["asset_current_status", "asset_type_recordcode", "asset_storage_recordcode"]
    ordering_fields = ["asset_code", "asset_entry_date", "asset_purchase_price", "asset_name"]
    ordering = ["-asset_entry_date"]

    # 导出配置(HIGH-12: 使用 ExportExcelMixin 替代自定义导出)
    export_columns = [
        {"header": "资产编码", "field": "asset_code"},
        {"header": "资产名称", "field": "asset_name"},
        {"header": "规格", "field": "asset_specification"},
        {"header": "品牌", "field": "asset_brand"},
        {"header": "当前状态", "field": "asset_current_status", "display_map": ASSET_STATUS_MAP},
        {"header": "资产分类", "field": "asset_type_recordcode__type_name"},
        {"header": "存放仓库", "field": "asset_storage_recordcode__storage_name"},
        {"header": "使用人", "field": "asset_manager_recordcode__employee_name"},
        {"header": "购买日期", "field": "asset_purchase_date"},
        {"header": "购买价格", "field": "asset_purchase_price"},
    ]
    export_filename = "assets_export.xlsx"
    export_sheet_name = "资产列表"

    def get_permissions(self) -> Any:
        """RBAC: 写操作需 asset_admin+,读操作需认证;change_status 为废弃数据修复端点为 system_admin 专属

        [M-22-F10] 本方法为 AssetViewSet 权限唯一裁决点: 各 action 的
        permission_classes 内联覆写已全部删除(search_available / status_log /
        qr-code-image), 新增 action 不得再引入内联 permission_classes。
        """
        return resolve_viewset_permissions(
            self.action,
            self.admin_actions,
            IsAssetAdminOrAbove,
            action_overrides={"change_status": IsSystemAdmin},
            method=request_method(self),
        )

    def get_serializer_class(self) -> type:
        if self.action == "create":
            return AssetCreateSerializer
        elif self.action == "list":
            return AssetListSerializer
        elif self.action in ["update", "partial_update"]:
            return AssetUpdateSerializer
        return AssetDetailSerializer

    def get_queryset(self) -> QuerySet[Asset]:
        # schema 离线导出无认证用户(AnonymousUser),返回 none() 仅供 spectacular 解析模型,运行时不走此分支
        if getattr(self, "swagger_fake_view", False):
            return Asset.objects.none()
        # RBAC 行级数据隔离(所有动作统一限权,list 用列表预加载,其余保留详情预加载)
        if self.action == "list":
            qs = AssetSelector.get_queryset_for_user(self.request.user)
        else:
            qs = AssetSelector.apply_user_scope(AssetSelector.get_assets_with_all_relations(), self.request.user)

        keyword = self.request.GET.get("keyword", "").strip()
        if keyword:
            # [B-28/M-06] 关键词过滤统一走 Selector 唯一实现（View 层不再手写 ORM 过滤链）
            qs = AssetSelector.apply_keyword_filter(qs, keyword)
        return qs

    def _scoped(self, queryset: QuerySet[Asset]) -> QuerySet[Asset]:
        """对自定义 Action 构建的 Asset QuerySet 施加 RBAC 部门范围"""
        return AssetSelector.apply_user_scope(queryset, self.request.user)

    def create(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        assets = AssetService.create_asset(
            serializer.validated_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        response_serializer = AssetDetailSerializer(assets, many=True, context={"request": request})
        count = len(assets)
        message = f"创建成功,共创建 {count} 条资产记录" if count > 1 else "创建成功"
        return success_response(data=response_serializer.data, message=message, status_code=status.HTTP_201_CREATED)

    def update(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        partial = kwargs.pop("partial", False)
        asset = self.get_object()
        serializer = self.get_serializer(asset, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        updated_asset = AssetService.update_asset(
            asset_code=asset.asset_code,
            update_data=serializer.validated_data,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        serializer = AssetDetailSerializer(updated_asset, context={"request": request})
        return success_response(data=serializer.data, message="更新成功")

    def partial_update(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        asset = self.get_object()
        asset_code = asset.asset_code
        AssetService.delete_asset(
            asset_code=asset_code,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(message="删除成功")

    # page/page_size 不显式声明: spectacular 自动推断分页参数(与旧基线一致), 显式声明仅产生键序噪音
    @extend_schema(
        parameters=[
            OpenApiParameter(name="name", type=OpenApiTypes.STR, location=OpenApiParameter.PATH, required=True),
        ],
        responses={200: AssetDetailSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="get_asset_by_name/(?P<name>[^/.]+)")
    def get_asset_by_name(self, request: Any, name: Any = None) -> Response:
        # 【BF-139 / M-33】全库唯一漏分页资产查询入口, 对齐同文件 search_assets 分页范式
        if not name:
            return success_response(data={"count": 0, "results": []})
        assets = AssetSelector.search_assets(keyword=name, user=self.request.user)
        page = self.paginate_queryset(assets)
        if page is not None:
            serializer = AssetDetailSerializer(page, many=True, context={"request": request})
            return self.get_paginated_response(serializer.data)
        serializer = AssetDetailSerializer(assets, many=True, context={"request": request})
        return success_response(data={"count": assets.count(), "results": serializer.data})

    @action(detail=False, methods=["get"], url_path="get_asset_by_recordcode/(?P<recordcode>[^/.]+)")
    def get_asset_by_recordcode(self, request: Any, recordcode: Any = None) -> Response:
        # 【D-5 修复】路径参数优先, query 兜底——原实现只读 query, 纯路径调用必 400
        code = recordcode or request.query_params.get("recordcode")
        if not code:
            return error_response(message="缺少 recordcode 参数", status_code=400)
        assets = AssetSelector.apply_recordcode_filter(self.get_queryset(), code)
        serializer = self.get_serializer(assets, many=True)
        return success_response(data=serializer.data)

    @action(detail=False, methods=["get"], url_path="combine_search")
    def combine_search(self, request: Any) -> Response:
        field_filters = {}
        exact_filters = {}
        for param in [
            "asset_name",
            "asset_specification",
            "asset_brand",
            "asset_code",
            "asset_contract",
            "asset_contract_name",
        ]:
            value = request.query_params.get(param, "").strip()
            if value:
                field_filters[param] = value
        for param in ["asset_current_status", "asset_type", "asset_storage"]:
            value = request.query_params.get(param, "").strip()
            if value:
                exact_filters[param] = value
        assets = self._scoped(AssetSelector.combine_search(field_filters, exact_filters))
        page = self.paginate_queryset(assets)
        if page is not None:
            serializer = AssetListSerializer(page, many=True, context={"request": request})
            return self.get_paginated_response(serializer.data)
        serializer = AssetListSerializer(assets, many=True, context={"request": request})
        return success_response(data={"count": assets.count(), "results": serializer.data}, message="查询成功")

    @action(detail=False, methods=["get"], url_path="search")
    def search_assets(self, request: Any) -> Response:
        keyword = request.query_params.get("keyword", "").strip() or None
        status_filter = request.query_params.get("status", "").strip() or None
        asset_type = request.query_params.get("asset_type", "").strip() or None
        storage_code = request.query_params.get("storage_code", "").strip() or None
        contract_code = request.query_params.get("contract_code", "").strip() or None
        assets = AssetSelector.search_assets(
            keyword=keyword,
            status=status_filter,
            asset_type=asset_type,
            storage_code=storage_code,
            contract_code=contract_code,
            user=self.request.user,
        )
        page = self.paginate_queryset(assets)
        if page is not None:
            serializer = AssetDetailSerializer(page, many=True, context={"request": request})
            return self.get_paginated_response(serializer.data)
        serializer = AssetDetailSerializer(assets, many=True, context={"request": request})
        return success_response(data={"count": assets.count(), "results": serializer.data}, message="查询成功")

    @action(detail=False, methods=["get"], url_path="statistics")
    def statistics(self, request: Any) -> Response:
        # [BF-237 口径①] 采购单价合计仅 system_admin 可见——D3 模式由 View 注入布尔,
        # Selector 不 import permissions(与 can_view_contracts 同构, dashboard_view.py:69)。
        stats = AssetService.get_asset_statistics(
            user=self.request.user,
            can_view_purchase_price=can_view_asset_purchase_price(self.request.user),
        )
        return success_response(data=stats, message="查询成功")

    @action(detail=False, methods=["get"], url_path="search_available")
    def search_available(self, request: Any) -> Response:
        available = AssetSelector.get_available_assets(
            asset_code=request.query_params.get("asset_code"),
            asset_name=request.query_params.get("asset_name"),
            asset_specification=request.query_params.get("asset_specification"),
            asset_brand=request.query_params.get("asset_brand"),
            asset_contract_code=request.query_params.get("asset_contract_code"),
            asset_contract_name=request.query_params.get("asset_contract_name"),
            user=self.request.user,
        )
        page = self.paginate_queryset(available)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(available, many=True)
        return success_response(data={"count": available.count(), "results": serializer.data})

    @extend_schema(
        deprecated=True,
        description=(
            "[已废弃] UI 已切换至专用状态接口(出库/回收/送修/报废等), 此端点仅供系统管理员数据修复使用, "
            "description 必填(数据修复须填写变更原因, 记入操作日志). "
            "副作用【BF-108 / AUD-05】: 仅执行状态机合法边转换并记录审计, "
            "不创建 BrokenAsset/LostAsset/DamagedAsset/RepairAsset 子记录, "
            "也不写 DamagedAsset.original_status(权威写点在报废服务), 变更后须人工补录对应单据; "
            "直调 FSM 私有转换可产出业务不可达态(如 damaged→in_use, "
            "与报废回退假设'scrapping.py 声明该入边业务不可达'矛盾). "
            "正式改态一律走各业务端点(出库/回收/送修/报废审批), 本端点仅限数据修复."
        ),
        # 本方法只读 request.data 的 status / description 两个键，而
        # get_serializer_class() 对本 action 落到 AssetDetailSerializer，
        # spectacular 据此把 requestBody 写成 15 个实体字段的
        # AssetDetailRequest（与运行时完全不符）。故显式声明 request；
        # 响应仍由 AssetDetailSerializer 推断（与运行时一致），不覆写。
        # 取值域以 Asset.ASSET_STATUS_CHOICES 为唯一真值（DR-1）。
        request=inline_serializer(
            name="AssetStatusChange",
            fields={
                "status": serializers.ChoiceField(
                    choices=Asset.ASSET_STATUS_CHOICES,
                    help_text="目标状态（仅状态机合法边可转换）",
                ),
                "description": serializers.CharField(
                    required=True,
                    allow_blank=False,
                    help_text="变更说明（必填，数据修复须填写变更原因）",
                ),
            },
        ),
    )
    @action(detail=True, methods=["post"], url_path="change_status")
    def change_status(self, request: Any, recordcode: Any = None) -> Response:
        """废弃端点: 手动状态变更(仅限系统管理员数据修复, 不创建业务单据)"""
        asset = self.get_object()
        asset_code = asset.asset_code
        new_status = request.data.get("status")
        description = str(request.data.get("description") or "").strip()
        # 【BF-108 / AUD-05】运行时必填校验: inline_serializer 只影响文档不产生运行时校验,
        # 校验放 View 层(service 层 description 缺省空串被多个单测直调, 放 service 会连坐)。
        if not description:
            return error_response(message="变更说明不能为空（数据修复操作需填写变更原因）", status_code=400)
        asset = AssetService.change_asset_status(
            asset_code,
            new_status,
            description,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        serializer = AssetDetailSerializer(asset, context={"request": request})
        return success_response(
            data={"asset": serializer.data},
            message=f"状态已更改为: {ASSET_STATUS_MAP.get(new_status, new_status)}",
        )

    @extend_schema(
        description="更新资产申请人和资产保管人信息",
        parameters=[
            OpenApiParameter(
                name="change_outasset_employee", description="更新资产申请人和资产保管人信息", required=False, type=str
            )
        ],
    )
    @action(detail=True, methods=["POST"], url_path="change_outasset_employee")
    def change_outasset_employee(self, request: Any, recordcode: Any = None) -> Response:
        asset = self.get_object()
        asset_code = asset.asset_code
        applicant_jobcode = request.data.get("applicant_jobcode")
        manager_jobcode = request.data.get("manager_jobcode")
        asset = AssetService.change_outasset_employee(
            asset_code,
            applicant_jobcode,
            manager_jobcode,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        serializer = AssetDetailSerializer(asset, context={"request": request})
        return success_response(
            data={"asset": serializer.data},
            message=f"资产 {asset_code} 已更新资产申请人 {applicant_jobcode} 和资产保管人 {manager_jobcode}",
        )

    @extend_schema(
        summary="资产+合同联合详情",
        description=(
            "按资产编码返回资产与关联合同的联合详情。asset_code 由方法体手工读取"
            "（缺失即 400），drf-spectacular 不会为自定义 action 自动补出，"
            "故在此显式声明，否则 schema 缺参数、文档只能靠人工同步，长期必然漂移。"
        ),
        parameters=[
            OpenApiParameter(
                name="asset_code",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="资产编码（必填）",
            ),
        ],
    )
    @action(detail=False, methods=["get"], url_path="combined_details")
    def combined_details(self, request: Any) -> Response:
        asset_code = request.query_params.get("asset_code")
        if not asset_code:
            return error_response(message="请提供资产编码", status_code=400)
        if not AssetSelector.exists_by_code_for_user(asset_code, user=self.request.user):
            return error_response(message=f"资产 {asset_code} 不存在", status_code=404)
        data = CombinedAssetSerializer.get_asset_details_data(asset_code, user=self.request.user, request=request)
        return success_response(data=data, message="查询成功")

    @action(detail=False, methods=["get"], url_path="contract_by_asset/(?P<asset_code>[^/.]+)")
    def contract_by_asset(self, request: Any, asset_code: Any = None) -> Response:
        if not asset_code:
            return error_response(message="请提供资产编码", status_code=400)
        asset = AssetSelector.get_visible_asset_by_code(asset_code, user=self.request.user)
        if asset is None:
            return error_response(message=f"资产 {asset_code} 不存在", status_code=404)
        contract = asset.asset_contract_recordcode
        if contract is None:
            return error_response(message=f"资产 {asset_code} 未关联合同", status_code=404)
        # BF-170 批次 3 D4/R4 拍板豁免:本端点数据主体为合同财务域,资产仅作查询索引
        # 条件,不构成跨域耦合,故保留 ContractDetailSerializer(含财务字段);
        # 保护性断言见 tests/test_contract_brief_scope.py(认证 + 资产行级隔离门禁仍在)。
        serializer = ContractDetailSerializer(contract)
        return success_response(data=serializer.data, message="查询成功")

    @action(detail=False, methods=["post"], url_path="batch-create")
    def batch_create(self, request: Any) -> Any:
        serializer = AssetBatchCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return error_response(message="参数验证失败", status_code=400, errors=serializer.errors)
        result = AssetService.batch_create_asset(
            serializer.validated_data["items"],
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        # 【DR-1/B-8】响应组装复用 BatchResponseHelper; input_data 以用户原始输入回显
        # [BF-237 口径①] 显式传 context:batch_create 属 admin_actions(asset_admin+ 可达),
        # 而采购单价仅 system_admin 可见——不传则批量创建响应向 dept_manager/asset_admin 泄漏价格。
        return BatchResponseHelper.create_response(
            result,
            AssetDetailSerializer,
            message=f"批量创建完成,成功 {result['success_count']} 条,失败 {result['fail_count']} 条",
            request_items=serializer.initial_data.get("items"),
            context={"request": request},
        )

    batch_delete_serializer = AssetBatchDeleteSerializer
    batch_delete_service = AssetService.batch_delete_asset
    batch_delete_passes_user = True

    def batch_delete_prefilter(self, ids: list[str], request: Any) -> list[str]:
        # RBAC: 越权/不存在资产不进入删除流程(视同不存在)
        scoped_codes = AssetSelector.get_visible_asset_codes(self.get_queryset(), ids)
        return [code for code in ids if code in scoped_codes]

    @action(detail=True, methods=["post"], url_path="mark-broken")
    def mark_broken(self, request: Any, recordcode: Any = None) -> Response:
        """POST /assets/{recordcode}/mark-broken/ — 标记资产损坏"""
        asset = self.get_object()
        broken_record = AssetService.mark_asset_broken(
            asset_code=asset.asset_code,
            broken_reason=request.data.get("broken_reason", ""),
            broken_description=request.data.get("broken_description", ""),
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
        )
        return success_response(
            data=AssetDetailSerializer(broken_record.asset_recordcode, context={"request": request}).data,
            message="资产已标记为损坏",
        )

    @action(detail=True, methods=["post"], url_path="mark-lost")
    def mark_lost(self, request: Any, recordcode: Any = None) -> Response:
        """POST /assets/{recordcode}/mark-lost/ — 标记资产遗失"""
        asset = self.get_object()
        lost_record = AssetService.mark_asset_lost(
            asset_code=asset.asset_code,
            lost_reason=request.data.get("lost_reason", ""),
            last_known_location=request.data.get("last_known_location", ""),
            lost_description=request.data.get("lost_description", ""),
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
        )
        return success_response(
            data=AssetDetailSerializer(lost_record.asset_recordcode, context={"request": request}).data,
            message="资产已标记为遗失",
        )

    @action(detail=True, methods=["post"], url_path="found")
    def found_and_return(self, request: Any, recordcode: Any = None) -> Response:
        asset = self.get_object()
        # 【C-1 修复】find_and_return_asset 返回类型 Asset→FoundAsset(记录), 资产经 .asset_recordcode 取回
        found_record = AssetService.find_and_return_asset(
            asset_code=asset.asset_code,
            found_location=request.data.get("found_location", ""),
            found_description=request.data.get("found_description", ""),
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(
            data=AssetDetailSerializer(found_record.asset_recordcode, context={"request": request}).data,
            message="遗失资产已找回，已进入待发放",
        )

    @action(detail=True, methods=["post"], url_path="repair")
    def repair(self, request: Any, recordcode: Any = None) -> Response:
        asset = self.get_object()

        repair_record = RepairAssetService.create_repair_asset(
            asset_code=asset.asset_code,
            repair_reason=request.data.get("repair_reason", ""),
            repair_date=request.data.get("repair_date", ""),
            repair_description=request.data.get("repair_description", ""),
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
            user=request.user,
        )
        return success_response(data=RepairAssetDetailSerializer(repair_record).data, message="已送修")

    @action(detail=True, methods=["post"], url_path="repair-done")
    def repair_done(self, request: Any, recordcode: Any = None) -> Response:
        asset = self.get_object()

        repair_record = RepairAssetService.complete_repair(
            asset_code=asset.asset_code,
            actual_return_date=request.data.get("actual_return_date", ""),
            physical_grade_after=request.data.get("physical_grade_after", ""),
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
        )
        return success_response(data=RepairAssetDetailSerializer(repair_record).data, message="维修完成")

    @action(detail=True, methods=["post"], url_path="repair-failed")
    def repair_failed(self, request: Any, recordcode: Any = None) -> Response:
        asset = self.get_object()

        repair_record = RepairAssetService.fail_repair(
            asset_code=asset.asset_code,
            operator_jobcode=resolve_operator(request.user)[0],
            operator_name=resolve_operator(request.user)[1],
        )
        return success_response(data=RepairAssetDetailSerializer(repair_record).data, message="维修失败")

    # =====================================================================
    # P1-6: 以资产为中心的 Action 端点(规范文档路径对齐)
    # 这些端点是对现有子资源 API 的补充,提供规范文档定义的路径风格
    # =====================================================================

    @action(detail=True, methods=["get"], url_path="logs")
    def status_log(self, request: Any, recordcode: Any = None) -> Response:
        """GET /assets/{recordcode}/logs/ — 获取资产状态变更日志"""
        asset = self.get_object()
        logs = AssetSelector.get_operation_logs_for_asset(asset)
        return success_response(data=AssetOperationLogSerializer(logs, many=True, context={"request": request}).data)

    # OP-09 批次 8：显式声明 PNG 二进制响应（对齐运行时真实返回）——运行时返回
    # image/png（Content-Disposition inline），而此前由 spectacular 从
    # retrieve 默认分支推导出的 application/json + AssetDetail 是纯失真。
    # 信封后处理器只触 application/json 媒体，本端点不受 hook 影响。
    @extend_schema(responses={(200, "image/png"): OpenApiTypes.BINARY})
    @action(detail=True, methods=["get"], url_path="qr-code-image")
    def qr_code_image(self, request: Any, recordcode: Any = None) -> HttpResponse | Response:
        """GET /assets/{recordcode}/qr-code-image/ — 生成资产二维码 PNG 图片"""
        asset = self.get_object()
        try:
            from django.conf import settings
            from django.http import HttpResponse

            from apps.assetmanagement.services import AssetService

            base_url = settings.FRONTEND_BASE_URL
            png_data = AssetService.generate_qr_code_image(asset, base_url)
            response = HttpResponse(png_data, content_type="image/png")
            response["Content-Disposition"] = f'inline; filename="qr_{asset.asset_code}.png"'
            return response
        except ImportError:
            return error_response(message="缺少 qrcode 依赖,请安装:pip install qrcode[pil]", status_code=500)

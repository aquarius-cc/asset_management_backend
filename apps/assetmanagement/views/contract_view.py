"""
合同管理视图集
"""

from typing import Any

from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.openapi import OpenApiParameter  # type: ignore[attr-defined]
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response

from apps.assetmanagement.models import Contract
from apps.assetmanagement.selectors import ContractSelector
from apps.assetmanagement.serializers import (
    ContractBatchCreateSerializer,
    ContractBatchDeleteSerializer,
    ContractBatchPaymentRecordItemSerializer,
    ContractBatchPaymentRecordSerializer,
    ContractCreateSerializer,
    ContractDetailSerializer,
    ContractListSerializer,
    ContractUpdateSerializer,
)
from apps.assetmanagement.services import ContractService
from apps.assetmanagement.services.contract_update_service import update_contract_fields
from core.batch_mixins import BatchDeleteViewMixin
from core.excel_export import FilteredExportMixin
from core.mixins import LoggingMixin, PaginateAndRespondMixin, ResponseWrapperMixin
from core.pagination import CustomPageNumberPagination
from core.permissions import IsSystemAdmin, request_method, resolve_viewset_permissions
from core.schema import ForceFilterDiscoverySchema
from utils.response_utils import error_response, success_response
from utils.user_utils import resolve_operator

from ._mixins import AdminWritePermissionMixin, RecordcodeLookupMixin


# 合同读 action 收口(BF-127):矩阵 4.2 :144 系统配置行——合同仅 system_admin 可读,
# dept_manager/asset_admin/regular_user/auditor 全 ❌。读面与写面(admin_actions)分列,
# 便于矩阵行调整时独立变更;角色集合与 IsSystemAdmin 相同,按 DR-1 直接复用不建同义类。
_CONTRACT_READ_OVERRIDES = {
    "list": IsSystemAdmin,
    "retrieve": IsSystemAdmin,
    "getcontractByname": IsSystemAdmin,
    "statistics": IsSystemAdmin,
    "global_search": IsSystemAdmin,
}


class ContractViewSet(
    RecordcodeLookupMixin,
    AdminWritePermissionMixin,
    FilteredExportMixin,
    PaginateAndRespondMixin,
    BatchDeleteViewMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet[Contract],
):
    # BF-262: 导出端点 200 响应为 xlsx 二进制(非 list), spectacular 的 _is_list_view()
    # 启发式会关闭筛选参数发现; 运行时确实消费 filter_backends 三 backend。
    # 机制与边界见 core/schema.py; 名单是 **action 方法名**(OS-2)。
    schema = ForceFilterDiscoverySchema()

    pagination_class = CustomPageNumberPagination
    lookup_field = "recordcode"
    admin_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "batch_delete",
        "batch_create",
        "update_settlement_status",
        "payment_record",
        "payment_record_batch",
        "delete_payment",
        "approve_payment",
    ]

    def get_permissions(self) -> Any:
        """RBAC: 读写均收口 IsSystemAdmin(矩阵 :144 合同=仅 system_admin;BF-127 读面收口)"""
        # BF-170 批次 3 OP-04:合同导出绕过收口——公共 resolve 中 export_excel 短路
        # 优先于 action_overrides,dept_manager/asset_admin/auditor 持 CanExportExcel
        # 即可导出全量合同(金额/起止日期),绕过 BF-127。局部覆写:公共 resolve 优先级
        # 不动(控制回归面,impact=53 符号)。全仓无任何 ViewSet 在 action_overrides
        # 声明过 export_excel,故局部修与改公共优先级行为等价,选局部修仅为控面。
        if self.action == "export_excel":
            return [IsSystemAdmin()]
        return resolve_viewset_permissions(
            self.action,
            self.admin_actions,
            IsSystemAdmin,
            action_overrides=_CONTRACT_READ_OVERRIDES,
            method=request_method(self),
        )

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["contract_type", "contract_status"]
    # [BF-274] SearchFilter 消费面（P1 残余销项）：列表与导出共用 ?search=（FilteredExportMixin
    # 的 get_export_queryset 恒等于 filter_queryset(_export_base_queryset)），补声明即双侧对称。
    # 字段对齐 admin/asset_admin.py:74（合同后台检索口径）：编码/名称/供应商均为本表 CharField，
    # 零跨表 JOIN。list/export 经 _CONTRACT_READ_OVERRIDES 与 export_excel 局部覆写仍收口
    # IsSystemAdmin（BF-127/OP-04），本行不放宽任何权限面。
    search_fields = ["contract_code", "contract_name", "supplier_name"]
    ordering_fields = ["contract_code", "contract_start_date", "contract_amount"]
    ordering = ["-created_at"]

    # 导出配置(HIGH-12)
    export_columns = [
        {"header": "合同编码", "field": "contract_code"},
        {"header": "合同名称", "field": "contract_name"},
        {"header": "合同金额", "field": "contract_amount"},
        {"header": "合同状态", "field": "contract_status"},
        {"header": "签订日期", "field": "contract_start_date"},
        {"header": "到期日期", "field": "contract_end_date"},
    ]
    export_filename = "contracts_export.xlsx"
    export_sheet_name = "合同列表"

    def get_queryset(self) -> Any:
        # RBAC: Contract 为全局资源,仅按软删除过滤(Selector 单源;M-06)
        return ContractSelector.get_all_contracts()

    def get_serializer_class(self) -> type:
        if self.action == "list":
            return ContractListSerializer
        elif self.action == "create":
            return ContractCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return ContractUpdateSerializer
        return ContractDetailSerializer

    def perform_create(self, serializer: Any) -> None:
        """单条创建路由至 Service(B1 分层:B-5 同型,DR-1 禁止绕过业务入口)

        DRF 默认 `perform_create` 走 `ModelSerializer.create()`,即 `objects.create(**validated_data)`,
        会整体绕过 ContractService.create_contract,后果有三:
        ① 决策 2a 的期初已付规范化(转 approved 期初记录)不执行,amount_paid 被裸写;
        ② amount_unpaid 不经 _recalc_paid_amounts,创建后恒为 0;
        ③ 创建审计日志缺失(同文件的 destroy/batch_create 均已走 Service)。
        故此处显式改走 Service,并回填 instance 让 serializer.data 取到落库后的派生值。
        签名用 Any 与 role_view.py 先例一致,兼容 LoggingMixin / CreateModelMixin
        两条父链的 override 约束(LSP),避免 mypy 报参数类型不兼容。
        """
        contract_data = dict(serializer.validated_data)
        request = serializer.context["request"]
        operator_jobcode, operator_name = resolve_operator(request.user)
        contract = ContractService.create_contract(
            contract_data,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        serializer.instance = contract

    def perform_update(self, serializer: Any) -> None:
        """编辑收口:单路径走 contract_update_service(BF-246 发现 1-1/1-2)

        旧路径两处分叉已收口进 contract_update_service.update_contract_fields:
        ① 纯编辑无行锁全字段回写(TOCTOU,陈旧快照覆盖并发付款);
        ② 状态变更先 super().perform_update() 落库、后取锁,写先于锁。
        新路径锁内重读 + 定向写 + FSM/审计/重算单事务单锁(DR-1);
        serializer.instance 必须回填为 Service 返回的新实例,否则响应
        序列化旧快照(test_put_status_change_routed_with_audit_and_recalc
        对 contract_name 的断言必红)。非法跳转由 Service 整体回滚
        (AppValidationError → 400,test_put_illegal_transition_400_and_rolls_back
        语义保持)。
        """
        operator_jobcode, operator_name = resolve_operator(serializer.context["request"].user)
        serializer.instance = update_contract_fields(
            serializer.instance.contract_code,
            dict(serializer.validated_data),
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

    def destroy(self, request: Any, *args: Any, **kwargs: Any) -> Response:
        contract = self.get_object()
        operator_jobcode, operator_name = resolve_operator(request.user)
        ContractService.delete_contract(
            contract.contract_code,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return success_response(message="删除成功")

    batch_delete_serializer = ContractBatchDeleteSerializer
    batch_delete_service = ContractService.batch_delete_contract

    # 【BF-258 补强2】补请求/响应 schema 声明,使 batch_create 进入 api-schema-baseline。
    # 此前无 @extend_schema:基线缺 requestBody 且响应误声明泛型 envelope + $ref ContractDetail
    # (drf-spectacular 对自定义 action 的默认猜测,与运行时 success_items 结构不符)。
    # 信封由 core/envelope_schema.py::envelope_postprocessor 自动包裹(非信封 200 → {code,message,data}),
    # 故此处只声明 data 层,勿手写 code/message/data 造成双层信封。
    # fail_items.input_data 用 JSONField 松声明:经 BatchOperationMixin._normalize_input_data
    # 递归归一后形状不固定(模型实例降级 pk 字符串/原始输入整条回写双路径),过紧声明反被 --check 卡。
    # 【叠放顺序实证】@extend_schema 须置于 @action 之上(本文件 update_settlement_status :267 同型):
    # DRF @action 会把被装饰函数包装成 Action 对象,若 @extend_schema 在其下则声明挂错对象而静默失效。
    @extend_schema(
        request=ContractBatchCreateSerializer,
        responses={
            200: inline_serializer(
                "ContractBatchCreateResponse",
                {
                    "total": serializers.IntegerField(help_text="提交总条数"),
                    "success_count": serializers.IntegerField(help_text="成功条数"),
                    "fail_count": serializers.IntegerField(help_text="失败条数"),
                    "success_items": ContractCreateSerializer(many=True, help_text="成功条目(含派生金额回显)"),
                    "fail_items": serializers.ListField(
                        child=inline_serializer(
                            "ContractBatchCreateFailItem",
                            {
                                "index": serializers.IntegerField(help_text="失败条目在 items 中的下标"),
                                "error_code": serializers.CharField(help_text="业务错误码(如 PAYMENT_EXCEEDS_CEILING)"),
                                "error_message": serializers.CharField(help_text="错误描述"),
                                "row_number": serializers.IntegerField(allow_null=True, help_text="Excel 行号(可空)"),
                                "input_data": serializers.JSONField(help_text="原始输入(归一化后,形状不固定)"),
                            },
                        ),
                        help_text="失败条目列表",
                    ),
                },
            )
        },
    )
    @action(detail=False, methods=["post"], url_path="batch-create")
    def batch_create(self, request: Any) -> Response:
        serializer = ContractBatchCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        operator_jobcode, operator_name = resolve_operator(request.user)
        result = ContractService.batch_create_contract(
            serializer.validated_data["items"],
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return success_response(
            data={
                "total": result["total"],
                "success_count": result["success_count"],
                "fail_count": result["fail_count"],
                "success_items": [ContractCreateSerializer(item).data for item in result.get("success_items", [])],
                "fail_items": result["fail_items"],
            },
            message=f"批量创建完成,成功 {result['success_count']} 条,失败 {result['fail_count']} 条",
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(name="name", type=OpenApiTypes.STR, location=OpenApiParameter.PATH, required=True)
        ],
        responses={200: ContractDetailSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="get_contract_by_name/(?P<name>[^/.]+)")
    def getcontractByname(self, request: Any, name: Any = None) -> Response:
        name = name.strip() if name else ""
        if not name:
            return error_response(message="合同名称参数不能为空", status_code=400)
        contracts = ContractSelector.search_contracts(keyword=name)
        page = self.paginate_queryset(contracts)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(contracts, many=True)
        return success_response(data={"count": contracts.count(), "results": serializer.data}, message="查询成功")

    @action(detail=False, methods=["get"], url_path="statistics")
    def statistics(self, request: Any) -> Response:
        stats = ContractService.get_contract_statistics()
        return success_response(data=stats, message="查询成功")

    @extend_schema(
        summary="更新结算状态",
        # 直接读 request.data.get("status")，无运行时 Serializer，故基线缺
        # requestBody。取值域与 ContractService.update_settlement_status 的
        # 校验域一致（Contract.CONTRACT_STATUS_CHOICES，全部合同状态）。
        request=inline_serializer(
            name="ContractSettlementStatus",
            fields={
                "status": serializers.ChoiceField(
                    choices=Contract.CONTRACT_STATUS_CHOICES,
                    help_text="目标合同状态",
                ),
            },
        ),
    )
    @action(detail=True, methods=["post"], url_path="update_settlement_status")
    def update_settlement_status(self, request: Any, recordcode: Any = None) -> Response:
        new_status = request.data.get("status")
        if not new_status:
            valid_statuses = ", ".join(dict(Contract.CONTRACT_STATUS_CHOICES))
            return error_response(message=f"请提供结算状态(可选: {valid_statuses})", status_code=400)
        contract = self.get_object()
        operator_jobcode, operator_name = resolve_operator(request.user)
        updated = ContractService.update_settlement_status(
            contract.contract_code,
            new_status,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        serializer = ContractDetailSerializer(instance=updated)
        return success_response(data={"contract": serializer.data}, message="结算状态更新成功")

    @extend_schema(
        summary="添加付款记录",
        # 直接读 request.data.get(...)，无运行时 Serializer，
        # 故基线缺 requestBody。amount 的范围校验（<=9999999999.99、有限数）
        # 在方法体内手工完成，此处只声明文档结构，不复制校验逻辑。
        # payment_date / payment_method 为 BF-054 新增（历史付款可回填真实日期与支付方式）。
        request=inline_serializer(
            name="ContractPaymentRecord",
            fields={
                "amount": serializers.DecimalField(
                    max_digits=12,
                    decimal_places=2,
                    help_text="付款金额（须为有限数且不超过 9999999999.99）",
                ),
                "description": serializers.CharField(
                    required=False,
                    allow_blank=True,
                    help_text="付款说明（默认空串）",
                ),
                "payment_date": serializers.DateField(
                    required=False,
                    help_text="付款发生日期 YYYY-MM-DD（默认当天）",
                ),
                "payment_method": serializers.CharField(
                    required=False,
                    default="bank_transfer",
                    help_text="支付方式（自由文本，仅存于付款明细，不参与查询）",
                ),
            },
        ),
    )
    @action(detail=True, methods=["post"], url_path="payment_record")
    def payment_record(self, request: Any, recordcode: Any = None) -> Response:
        # 【BF-092/I-11】复用批量端点共享的 item 校验器,消除与 batch_serializers 的重复校验(DR-1)
        serializer = ContractBatchPaymentRecordItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        contract = self.get_object()
        vd = serializer.validated_data
        operator_jobcode, operator_name = resolve_operator(request.user)
        updated = ContractService.add_payment_record(
            contract.contract_code,
            vd["amount"],
            vd["description"],
            payment_date=str(vd["payment_date"]) if vd.get("payment_date") else None,
            payment_method=vd["payment_method"],
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        detail_serializer = ContractDetailSerializer(instance=updated)
        return success_response(data={"contract": detail_serializer.data}, message="付款记录添加成功")

    @extend_schema(
        summary="批量回填历史付款记录",
        description=(
            "上传已执行合同时一次性回填其历史付款,替代「每笔发 add + approve 两次请求」。"
            "每条回填记录由服务端内部 add → approve 两步落到 approved 状态;该状态不开放为入参,"
            "以保持审批环节的单一入口与可追溯性。需保留待审核状态时请改用单条 "
            "POST /contracts/{recordcode}/payment_record/ 端点。"
        ),
        request=ContractBatchPaymentRecordSerializer,
        responses={200: ContractDetailSerializer},
    )
    @action(detail=True, methods=["post"], url_path="payment_record/batch")
    def payment_record_batch(self, request: Any, recordcode: Any = None) -> Response:
        serializer = ContractBatchPaymentRecordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        contract = self.get_object()
        items = [
            {
                "amount": item["amount"],
                "description": item.get("description") or "",
                "payment_date": str(item["payment_date"]) if item.get("payment_date") else None,
                "payment_method": item.get("payment_method") or "bank_transfer",
            }
            for item in serializer.validated_data["items"]
        ]
        operator_jobcode, operator_name = resolve_operator(request.user)
        result = ContractService.add_payment_record_batch(
            contract.contract_code,
            items,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        updated = ContractSelector.get_contract_by_code(contract.contract_code) or contract
        return success_response(
            data={
                "total": result["total"],
                "success_count": result["success_count"],
                "fail_count": result["fail_count"],
                "success_items": result["success_items"],
                "fail_items": result["fail_items"],
                "contract": ContractDetailSerializer(instance=updated).data,
            },
            message=f"历史付款回填完成,成功 {result['success_count']} 条,失败 {result['fail_count']} 条",
        )

    @extend_schema(
        summary="全局模糊搜索合同",
        parameters=[
            OpenApiParameter(name="keyword", type=OpenApiTypes.STR, location=OpenApiParameter.QUERY, required=True),
            OpenApiParameter(name="page", type=OpenApiTypes.INT, location=OpenApiParameter.QUERY),
            OpenApiParameter(name="page_size", type=OpenApiTypes.INT, location=OpenApiParameter.QUERY, default=20),
        ],
        responses={200: ContractDetailSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="search")
    def global_search(self, request: Any) -> Response:
        keyword = request.query_params.get("keyword", "").strip()
        if not keyword:
            return error_response(message="请提供搜索关键词", status_code=400)
        contracts = ContractSelector.search_contracts(keyword=keyword)
        page = self.paginate_queryset(contracts)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(contracts, many=True)
        return success_response(data={"count": contracts.count(), "results": serializer.data}, message="查询成功")

    @action(detail=True, methods=["post"], url_path=r"payment_record/(?P<payment_id>[^/]+)/delete")
    def delete_payment(self, request: Any, recordcode: Any = None, payment_id: Any = None) -> Response:
        """删除支付记录(软删除)"""
        contract = self.get_object()
        operator_jobcode, operator_name = resolve_operator(request.user)
        updated = ContractService.delete_payment_record(
            contract.contract_code,
            payment_id,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        serializer = ContractDetailSerializer(instance=updated)
        return success_response(data={"contract": serializer.data}, message="支付记录删除成功")

    @action(detail=True, methods=["post"], url_path=r"payment_record/(?P<payment_id>[^/]+)/approve")
    def approve_payment(self, request: Any, recordcode: Any = None, payment_id: Any = None) -> Response:
        """审核通过支付记录"""
        contract = self.get_object()
        operator_jobcode, operator_name = resolve_operator(request.user)
        updated = ContractService.approve_payment_record(
            contract.contract_code,
            payment_id,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        serializer = ContractDetailSerializer(instance=updated)
        return success_response(data={"contract": serializer.data}, message="支付记录审核成功")

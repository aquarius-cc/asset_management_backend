"""
资产 CRUD 相关序列化器

包含 Asset、AssetCreate、AssetDetail、AssetUpdate、CombinedAsset、
AssetOperationLog、CombineSearch 等序列化器。
"""

from decimal import Decimal
from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.assetmanagement.interfaces import (
    get_employee_queryset,
    get_employee_serializer_class,
)
from apps.assetmanagement.models import Asset, AssetOperationLog, AssetType, Contract, Storage
from apps.assetmanagement.selectors import AssetSelector
from apps.assetmanagement.serializers.base_model_serializers import (
    AssetTypeSerializer,
    ContractBriefSerializer,
    HardDiskSNSimpleSerializer,
    StorageSerializer,
    StrictUnknownFieldMixin,
)
from core.field_visibility import (
    should_strip_purchase_price,
    strip_purchase_price_fields,
    strip_purchase_price_from_snapshot,
)
from core.permissions import is_system_admin


def _person_name_with_snapshot(nested: Any, snapshot: str | None) -> str | None:
    """活数据优先、快照兜底；两侧皆空落 None（对齐 CharField allow_null 输出）。

    【BF-223/3-3】列表页三 name 字段（入库人/申请人/保管人）原直取 FK employee_name，
    员工硬删（SET_NULL）后恒为 None，责任人姓名丢失。本 helper 在嵌套员工为空时回退
    0026/0027 快照列。末级 None（非 ''）——与现有 CharField(source=..., allow_null=True)
    的 null 输出逐位对齐，保 spectacular schema 零 diff。
    """
    live = getattr(nested, "employee_name", None) if nested is not None else None
    return live or snapshot or None


class AssetListSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """资产列表序列化器(精简版)"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # [BF-237 口径①] 采购单价仅 system_admin 可见(2026-12-21 拍板):
        # 运行时按 context["request"] 角色剔除;schema 生成期(spectacular)无 request
        # → 字段保留 → OpenAPI 静态声明不变(基线零 diff;对非管理员属「过声明」,
        # 账本 BF-237 §五留痕)。剔除实现单源 core/field_visibility(DR-1)。
        strip_purchase_price_fields(self)

    type_category = serializers.CharField(source="asset_type_recordcode.type_code", read_only=True)
    asset_type_name = serializers.CharField(source="asset_type_recordcode.type_name", read_only=True, allow_null=True)
    contract_code = serializers.CharField(
        source="asset_contract_recordcode.contract_code", read_only=True, allow_null=True
    )
    contract_name = serializers.CharField(
        source="asset_contract_recordcode.contract_name", read_only=True, allow_null=True
    )
    storage_code = serializers.CharField(
        source="asset_storage_recordcode.storage_code", read_only=True, allow_null=True
    )
    storage_name = serializers.CharField(
        source="asset_storage_recordcode.storage_name", read_only=True, allow_null=True
    )
    entry_person_name = serializers.SerializerMethodField()
    applicant_name = serializers.SerializerMethodField()
    manager_name = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_entry_person_name(self, obj: Asset) -> str | None:
        return _person_name_with_snapshot(
            getattr(obj, "asset_entry_person_recordcode", None), obj.asset_entry_person_name_snapshot
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_applicant_name(self, obj: Asset) -> str | None:
        return _person_name_with_snapshot(
            getattr(obj, "asset_applicant_recordcode", None), obj.asset_applicant_name_snapshot
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_manager_name(self, obj: Asset) -> str | None:
        return _person_name_with_snapshot(
            getattr(obj, "asset_manager_recordcode", None), obj.asset_manager_name_snapshot
        )

    class Meta:
        model = Asset
        fields = [
            "recordcode",
            "asset_code",
            "asset_name",
            "asset_brand",
            "asset_unit",
            "asset_purchase_number",
            "asset_specification",
            "asset_purchase_price",
            "asset_purchase_date",
            "asset_warranty_period",
            "asset_current_status",
            "asset_description",
            "asset_using_location",
            "asset_entry_date",
            "type_category",
            "asset_type_name",
            "contract_code",
            "contract_name",
            "storage_code",
            "storage_name",
            "entry_person_name",
            "applicant_name",
            "manager_name",
            "is_active",
            "version",
        ]
        read_only_fields = fields


# ==================== 保持向后兼容 ====================
AssetSerializer = AssetListSerializer


class AssetDetailSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    # 使用 source 参数映射后端字段名到前端字段名(读取时)
    asset_type = AssetTypeSerializer(source="asset_type_recordcode", read_only=True)
    asset_contract = ContractBriefSerializer(source="asset_contract_recordcode", read_only=True)
    asset_storage = StorageSerializer(source="asset_storage_recordcode", read_only=True)
    asset_entry_person = get_employee_serializer_class()(source="asset_entry_person_recordcode", read_only=True)
    asset_applicant = get_employee_serializer_class()(source="asset_applicant_recordcode", read_only=True)
    asset_manager = get_employee_serializer_class()(source="asset_manager_recordcode", read_only=True)
    harddisk_sns = HardDiskSNSimpleSerializer(many=True, read_only=True)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # [BF-237 口径①] 采购单价仅 system_admin 可见——同 AssetListSerializer。
        # 本序列化器亦被 RecycleAssetDetailSerializer 嵌套引用(:147),但嵌套实例在
        # 自身 __init__ 时点看不到 context(DRF deepcopy 重建 + context 委托 root),
        # 故嵌套路径由父序列化器调 strip_nested_purchase_price 显式剔除,此处只覆盖
        # 顶层实例(list/retrieve/各自定义 action 响应)。
        strip_purchase_price_fields(self)

    class Meta:
        model = Asset
        fields = [
            "recordcode",
            "asset_code",
            "asset_name",
            "asset_brand",
            "asset_unit",
            "asset_purchase_number",
            "asset_specification",
            "asset_purchase_price",
            "asset_purchase_date",
            "asset_warranty_period",
            "asset_current_status",
            "asset_description",
            "asset_using_location",
            "asset_entry_date",
            "asset_type",
            "asset_contract",
            "asset_storage",
            "asset_entry_person",
            "asset_applicant",
            "asset_manager",
            "harddisk_sns",
            "is_active",
            "version",
            # [批次2/M2] 人员快照列（derive-all 派生）——只读暴露供前端 fallback
            # （嵌套员工为空时兜底显示姓名/工号）；:133 read_only_fields=fields 自动只读。
            "asset_manager_name_snapshot",
            "asset_manager_jobcode_snapshot",
            "asset_applicant_name_snapshot",
            "asset_applicant_jobcode_snapshot",
            "asset_entry_person_name_snapshot",
            "asset_entry_person_jobcode_snapshot",
        ]
        # [OP-11] 兜底类全字段只读：本类被 retrieve 侧与自定义读 action 复用（get_serializer_class 兜底 /
        # mark_broken / mark_lost / found_and_return 响应、asset_group_children_view、recycle 嵌套），皆读面。
        # 防将来误用于写路径时 asset_current_status 等字段被直写（「未上膛的枪」上膛）。
        # 副作用：schema 响应字段全标 readOnly，api-schema-baseline.json 同步重导（随本提交）。
        read_only_fields = fields


class AssetUpdateSerializer(StrictUnknownFieldMixin, serializers.ModelSerializer):  # type: ignore[type-arg]
    """资产更新序列化器

    排除 recordcode 和 asset_code(后端自动生成,不可修改)。
    排除 asset_current_status(状态变更只允许走 FSM 专用入口,禁止经通用更新接口直改)。
    未知字段一律 400(StrictUnknownFieldMixin,DRF 默认静默忽略被收紧)。
    前端传入业务编码(asset_type_code/contract_code/storage_code/employee_jobcode),
    DRF SlugRelatedField 自动转换为 recordcode 存入数据库。

    乐观锁: version 必填(write_only),承载客户端加载时的版本快照,服务端锁内比对,
    不一致抛 ResourceConflictError(VERSION_CONFLICT, 409)。严格必填对 PUT/PATCH 均生效
    (validate() 显式校验存在性,覆盖 partial=True 忽略 required 的 PATCH 路径)。
    """

    # 乐观锁版本号: 必填、write_only(不进响应投影,详情由 AssetDetailSerializer 输出)、>=1
    version = serializers.IntegerField(required=True, write_only=True, min_value=1)

    # FK 字段:前端传入业务编码,DRF 自动转换为 recordcode
    asset_type = serializers.SlugRelatedField(
        slug_field="type_code",
        queryset=AssetType.objects.filter(is_deleted=False),
        source="asset_type_recordcode",
        required=False,
    )
    asset_contract = serializers.SlugRelatedField(
        slug_field="contract_code",
        queryset=Contract.objects.filter(is_deleted=False),
        source="asset_contract_recordcode",
        allow_null=True,
        required=False,
    )
    asset_storage = serializers.SlugRelatedField(
        slug_field="storage_code",
        queryset=Storage.objects.filter(is_deleted=False),
        source="asset_storage_recordcode",
        allow_null=True,
        required=False,
    )
    asset_entry_person = serializers.SlugRelatedField(
        slug_field="employee_jobcode",
        queryset=get_employee_queryset(),
        source="asset_entry_person_recordcode",
        allow_null=True,
        required=False,
    )
    asset_applicant = serializers.SlugRelatedField(
        slug_field="employee_jobcode",
        queryset=get_employee_queryset(),
        source="asset_applicant_recordcode",
        allow_null=True,
        required=False,
    )
    asset_manager = serializers.SlugRelatedField(
        slug_field="employee_jobcode",
        queryset=get_employee_queryset(),
        source="asset_manager_recordcode",
        allow_null=True,
        required=False,
    )

    class Meta:
        model = Asset
        fields = [
            "asset_name",
            "asset_purchase_price",
            "asset_purchase_number",
            "asset_unit",
            "asset_brand",
            "asset_specification",
            "asset_type",
            "asset_contract",
            "asset_purchase_date",
            "asset_warranty_period",
            "asset_entry_date",
            "asset_storage",
            "asset_entry_person",
            "asset_applicant",
            "asset_manager",
            "asset_using_location",
            "asset_description",
            "version",
        ]
        extra_kwargs = {
            "asset_name": {"required": False},
            "asset_purchase_price": {"required": False, "write_only": True},
            "asset_purchase_date": {"required": False},
            "asset_entry_date": {"required": False},
        }

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        """显式校验 version 存在性: PATCH(partial=True) 时 DRF 忽略 required,
        此处补卡口,保证 PUT/PATCH 严格必填语义一致。"""
        if "version" not in attrs:
            raise serializers.ValidationError({"version": "该字段必填"})
        return attrs


class AssetCreateSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """资产创建序列化器

    前端传入业务编码(asset_type_code/contract_code/storage_code/employee_jobcode),
    DRF SlugRelatedField 自动转换为 recordcode 存入数据库。

    字段名约定(前端字段名 → 后端模型字段名):
    - asset_type → asset_type_recordcode: 传入 AssetType.asset_type_code(如 "AT001")
    - asset_contract → asset_contract_recordcode: 传入 Contract.contract_code(如 "CT001")
    - asset_storage → asset_storage_recordcode: 传入 Storage.storage_code(如 "ST001")
    - asset_entry_person → asset_entry_person_recordcode: 传入 Employee.employee_jobcode(如 "E001")
    - asset_applicant → asset_applicant_recordcode: 传入 Employee.employee_jobcode(如 "E002")
    - asset_manager → asset_manager_recordcode: 传入 Employee.employee_jobcode(如 "E003")

    节点:asset_current_status 不在 fields 中(创建初始状态统一由
    AssetService.create_asset 注入 in_store 枚举,禁止客户端指定,CT-3)。
    """

    asset_code = serializers.CharField(max_length=64, read_only=True)

    # FK 字段:前端传入业务编码,DRF 自动转换为 recordcode
    # 使用 source 参数映射前端字段名到后端模型字段名
    asset_type = serializers.SlugRelatedField(
        slug_field="type_code",
        queryset=AssetType.objects.filter(is_deleted=False),
        source="asset_type_recordcode",
    )
    asset_contract = serializers.SlugRelatedField(
        slug_field="contract_code",
        queryset=Contract.objects.filter(is_deleted=False),
        source="asset_contract_recordcode",
        allow_null=True,
        required=False,
    )
    asset_storage = serializers.SlugRelatedField(
        slug_field="storage_code",
        queryset=Storage.objects.filter(is_deleted=False),
        source="asset_storage_recordcode",
        allow_null=True,
        required=False,
    )
    asset_entry_person = serializers.SlugRelatedField(
        slug_field="employee_jobcode",
        queryset=get_employee_queryset(),
        source="asset_entry_person_recordcode",
        allow_null=True,
        required=False,
    )
    asset_applicant = serializers.SlugRelatedField(
        slug_field="employee_jobcode",
        queryset=get_employee_queryset(),
        source="asset_applicant_recordcode",
        allow_null=True,
        required=False,
    )
    asset_manager = serializers.SlugRelatedField(
        slug_field="employee_jobcode",
        queryset=get_employee_queryset(),
        source="asset_manager_recordcode",
        allow_null=True,
        required=False,
    )

    class Meta:
        model = Asset
        fields = [
            "asset_code",
            "asset_name",
            "asset_purchase_price",
            "asset_purchase_number",
            "asset_unit",
            "asset_brand",
            "asset_specification",
            "asset_type",
            "asset_contract",
            "asset_purchase_date",
            "asset_warranty_period",
            "asset_entry_date",
            "asset_storage",
            "asset_entry_person",
            "asset_applicant",
            "asset_manager",
            "asset_using_location",
            "asset_description",
        ]
        extra_kwargs = {
            "asset_name": {"required": True},
            "asset_purchase_price": {"required": True, "write_only": True},
            "asset_purchase_date": {"required": True},
            "asset_entry_date": {"required": True},
            # min_value=1: 录入倍数必须 ≥1。服务层 AssetCodeGenerator.generate 虽有
            # 同值守卫,但其 ValueError 未被 View 捕获 → 客户端错误被渲染为 500;
            # 在序列化层前移为 400,并使「录入倍数 N ≥ 1」成为显式契约(与批量创建
            # AssetBatchItemSerializer.asset_purchase_number 的 min_value=1 对齐)。
            "asset_purchase_number": {"required": False, "default": 1, "min_value": 1},
            "asset_warranty_period": {"required": False, "default": 0},
            "asset_unit": {"required": False, "allow_blank": True, "allow_null": True},
            "asset_brand": {"required": False, "allow_blank": True, "allow_null": True},
            "asset_specification": {"required": False, "allow_blank": True, "allow_null": True},
            "asset_using_location": {"required": False, "allow_blank": True, "allow_null": True},
            "asset_description": {"required": False, "allow_blank": True, "allow_null": True},
        }

    def validate_asset_purchase_price(self, value: Any) -> Any:
        if isinstance(value, (int, float)):
            return Decimal(str(value))
        return value


class CombinedAssetSerializer(serializers.Serializer):  # type: ignore[type-arg]
    contract_code = serializers.CharField()
    asset_code = serializers.CharField()
    asset_name = serializers.CharField()
    asset_purchase_price = serializers.DecimalField(max_digits=10, decimal_places=2)
    asset_purchase_number = serializers.IntegerField()
    asset_unit = serializers.CharField(allow_blank=True, allow_null=True)
    asset_brand = serializers.CharField(allow_blank=True, allow_null=True)
    asset_specification = serializers.CharField()
    asset_type = serializers.CharField()
    asset_classification = serializers.CharField()
    # 【P1-21 修复】字段名拼写修正:purhase → purchase
    asset_purchase_date = serializers.DateField()
    asset_warranty_period = serializers.IntegerField()
    asset_entry_date = serializers.DateField()
    asset_storage = serializers.CharField()
    asset_entry_person = serializers.CharField()
    asset_entry_person_name = serializers.CharField()
    asset_manager = serializers.CharField()
    asset_status = serializers.CharField()
    asset_description = serializers.CharField(allow_blank=True, allow_null=True)
    contract_name = serializers.CharField()
    contract_type = serializers.CharField()
    supplier_name = serializers.CharField(allow_blank=True, allow_null=True)
    contract_amount = serializers.DecimalField(max_digits=12, decimal_places=2, allow_null=True)
    settlemented_price = serializers.DecimalField(max_digits=12, decimal_places=2, allow_null=True)
    contract_total_quantity = serializers.IntegerField(allow_null=True)
    contract_start_date = serializers.DateField(allow_null=True)
    contract_end_date = serializers.DateField(allow_null=True)
    contract_status = serializers.CharField(allow_blank=True, allow_null=True)
    amount_paid = serializers.DecimalField(max_digits=12, decimal_places=2, allow_null=True)
    amount_unpaid = serializers.DecimalField(max_digits=12, decimal_places=2, allow_null=True)
    paid_record = serializers.CharField(allow_blank=True, allow_null=True)

    @classmethod
    def get_asset_details_data(cls, asset_code: str, *, user: Any, request: Any) -> dict[str, Any]:
        """[BF-237 口径①] request 必填(仅关键字):本 classmethod 是 combined_details
        的无 context 旁路——AssetDetailSerializer 手工实例化不传 context 则角色剔除
        静默失效。调用方(asset_view.py combined_details)透传 request.user 所在请求。"""
        database_asset = AssetSelector.get_asset_detail_by_code(asset_code, user=user)
        if not database_asset:
            return {"asset_code": asset_code}
        return AssetDetailSerializer(database_asset, context={"request": request}).data


class AssetOperationLogSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """
    资产操作记录序列化器

    asset_name 和 asset_specification 直接从模型字段读取(冗余存储),
    删除 Asset 不影响操作日志记录。
    """

    operation_type_display = serializers.CharField(source="get_operation_type_display", read_only=True)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # [BF-182 / M-22-F14-A] ip_address 仅系统管理员可见（2026-11-06 拍板 A）：
        # 运行时按 context["request"] 角色剔除。schema 生成期（spectacular）无 request →
        # 字段保留 → OpenAPI 静态声明不变（基线零 diff；对非管理员属「过声明」，账本 BF-182 留痕）。
        # 角色判定复用 core.permissions.is_system_admin 单源（DR-1，与前端 usePermission().isAdmin 对称）。
        request = self.context.get("request")
        if request is not None and not is_system_admin(request.user):
            self.fields.pop("ip_address", None)

    def to_representation(self, instance: Any) -> dict[str, Any]:
        """[BF-238] 非 system_admin 递归剥离 before_data/after_data 快照中的采购单价键。

        为何在 to_representation 而非 __init__：before_data/after_data 是模型实例的
        运行时 JSONField 值，构造期不存在，__init__ 只能控制声明字段（如上方
        ip_address）。本方法对序列化结果做值级剔除，与 M-22 的字段级剔除互补。
        context 委托机制同构（many=True 子实例经 root 可见），7 个日志读端点
        （operation_log_views 6 视图 + asset_view logs action）均传 context，
        一处改动全覆盖。无 request（spectacular 生成期）不剥离 → schema 基线零 diff。
        写侧快照保持明文（管理员审计完整性）；单价刻意不入 OC-3 登记表
        AUDIT_SENSITIVE_FIELD_MASKERS（BF-243/254 拍板，登记表仅 employee_phone）。
        """
        data = super().to_representation(instance)
        if not should_strip_purchase_price(self.context.get("request")):
            return data
        for field_name in ("before_data", "after_data"):
            if field_name in data:
                data[field_name] = strip_purchase_price_from_snapshot(data[field_name])
        return data

    class Meta:
        model = AssetOperationLog
        fields = [
            "id",
            "logging_id",
            "asset_code",
            "asset_name",
            "asset_specification",
            "operation_type",
            "operation_type_display",
            "operation_time",
            "operator_jobcode",
            "operator_name",
            "before_data",
            "after_data",
            "description",
            "related_record_code",
            "related_record_type",
            "ip_address",
        ]
        read_only_fields = fields


class CombineSearchSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """
    资产组合搜索序列化器

    - 模糊字段:asset_name, asset_specification, asset_brand
    - 精确字段:asset_current_status, asset_type, asset_storage, asset_contract
    """

    # 模糊匹配字段(支持包含搜索)
    asset_name = serializers.CharField(required=False, allow_blank=True)
    asset_specification = serializers.CharField(required=False, allow_blank=True)
    asset_brand = serializers.CharField(required=False, allow_blank=True)

    # 精确匹配字段(字段名与 Asset 模型一致)
    asset_current_status = serializers.CharField(required=False, allow_blank=True)
    asset_type = serializers.CharField(required=False, allow_blank=True)
    asset_storage = serializers.CharField(required=False, allow_blank=True)
    asset_contract = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs: Any) -> None:
        # 去除空字符串,统一转为 None 或空值,便于后续过滤
        for key, value in attrs.items():
            if value == "":
                attrs[key] = None
        return attrs  # type: ignore[no-any-return]

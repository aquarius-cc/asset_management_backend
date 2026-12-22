"""
基础模型序列化器

包含 Storage, Contract, AssetType, HardDiskSN 等基础模型的序列化器。
"""

from collections.abc import Mapping
from typing import Any

from rest_framework import serializers

from apps.assetmanagement.constants import ASSET_TYPE_UPDATE_ALLOWED_FIELDS
from apps.assetmanagement.models import (
    AssetType,
    Contract,
    HardDiskSN,
    Storage,
)
from apps.assetmanagement.state_machine.contract_fsm import ContractFSM


class StrictUnknownFieldMixin:
    """拒绝未声明字段(DRF 默认静默忽略未知字段,此处显式收紧为 400)。

    供更新类 Serializer 复用,使"允许修改什么"以 Meta.fields 为唯一来源(DR-1)。
    """

    def to_internal_value(self, data: Any) -> Any:
        # 非 Mapping 载荷（如 JSON 数组）交回 DRF 原生处理，避免 set(data) 对 dict 求哈希崩 500
        if not isinstance(data, Mapping):
            return super().to_internal_value(data)  # type: ignore[misc]
        unknown = set(data) - set(self.fields)  # type: ignore[attr-defined]
        if unknown:
            raise serializers.ValidationError(dict.fromkeys(sorted(unknown), "未知字段，不允许更新"))
        return super().to_internal_value(data)  # type: ignore[misc]


class StorageSerializer(serializers.ModelSerializer[Storage]):
    class Meta:
        model = Storage
        fields = [
            "recordcode",
            "storage_code",
            "storage_name",
            "storage_address",
            "storage_type",
            "storage_description",
            "is_active",
        ]


class AssetTypeSerializer(serializers.ModelSerializer[AssetType]):
    """
    资产类型序列化器

    输出字段:
    - parent: FK ID(recordcode)
    - parent_type_code: 业务编码(方便前端显示)
    - path: 物化路径
    """

    parent_type_code = serializers.CharField(
        source="parent.type_code", read_only=True, allow_null=True, help_text="父级类型编码"
    )

    class Meta:
        model = AssetType
        fields = [
            "recordcode",
            "type_code",
            "type_name",
            "parent",
            "parent_type_code",
            "path",
            "level",
            "type_description",
            "sort_order",
            "is_active",
        ]


class AssetTypeUpdateSerializer(AssetTypeSerializer):
    """资产类型更新序列化器（M6 下沉 Service 配套）

    【M6】更新仅允许白名单字段（type_name/type_description/sort_order/is_active），
    type_code/parent/path/level/recordcode 等编码与层级字段一律只读——树形变更
    必须走受控路径（层级/物化路径/审计统一在服务层）。只读集合由白名单补集
    推导，与 Service 写入集合共用同一常量（DR-1）。继承基类以携带
    parent_type_code 等 declared 字段——DRF 对 Meta.fields 中无法解析为模型
    字段的名称抛 ImproperlyConfigured（build_unknown_field），故 fields 直接
    引用基类 Meta 而非重新声明（同 DepartmentUpdateSerializer 先例）。
    """

    class Meta(AssetTypeSerializer.Meta):
        read_only_fields = tuple(
            f for f in AssetTypeSerializer.Meta.fields if f not in ASSET_TYPE_UPDATE_ALLOWED_FIELDS
        )


# ==================== Contract 序列化器 ====================


class ContractListSerializer(serializers.ModelSerializer[Contract]):
    """
    合同列表序列化器
    用途:list action
    特点:精简字段,只读
    """

    class Meta:
        model = Contract
        fields = [
            "recordcode",
            "contract_code",
            "contract_name",
            "contract_type",
            "supplier_name",
            "contract_amount",
            "settlemented_price",
            "contract_total_quantity",
            "contract_start_date",
            "contract_end_date",
            "contract_status",
            "project_change",
            "amount_paid",
            "amount_unpaid",
            "is_active",
            "version",
        ]
        read_only_fields = fields


class ContractCreateSerializer(serializers.ModelSerializer[Contract]):
    """
    合同创建序列化器
    用途:create action
    特点:写入字段
    """

    recordcode = serializers.CharField(read_only=True)

    class Meta:
        model = Contract
        fields = [
            "recordcode",
            "contract_code",
            "contract_name",
            "contract_type",
            "supplier_name",
            "contract_amount",
            "settlemented_price",
            "contract_total_quantity",
            "contract_start_date",
            "contract_end_date",
            "contract_status",
            "project_change",
            "project_change_type",
            "project_change_description",
            "receive_check_date",
            "initial_check_date",
            "final_check_date",
            "paid_record",
            "amount_paid",
            "amount_unpaid",
            "contract_description",
            "sort_order",
            "is_active",
        ]
        extra_kwargs = {
            "contract_code": {"required": True},
            "contract_name": {"required": True},
            # 【BF-053 / 决策 2a】amount_paid 在创建入口的语义是「期初已付金额」输入,
            # Service 会将其规范化为一条 approved 期初付款记录后由 _recalc_paid_amounts 落库,
            # 因此保持可写;paid_record / amount_unpaid 为纯派生,一律禁止直写。
            "amount_paid": {"help_text": "期初已付金额:上传历史合同时的初始已付额,保存时自动转为一条已通过的付款记录"},
            "amount_unpaid": {"read_only": True},
        }
        read_only_fields = ["paid_record", "amount_unpaid"]


class ContractDetailSerializer(serializers.ModelSerializer[Contract]):
    """
    合同详情序列化器
    用途:retrieve action
    特点:完整字段,只读
    """

    allowed_next_states = serializers.SerializerMethodField()

    class Meta:
        model = Contract
        fields = [
            "recordcode",
            "contract_code",
            "contract_name",
            "contract_type",
            "supplier_name",
            "contract_amount",
            "settlemented_price",
            "contract_total_quantity",
            "contract_start_date",
            "contract_end_date",
            "contract_status",
            "allowed_next_states",
            "project_change",
            "project_change_type",
            "project_change_description",
            "receive_check_date",
            "initial_check_date",
            "final_check_date",
            "paid_record",
            "amount_paid",
            "amount_unpaid",
            "contract_description",
            "sort_order",
            "is_active",
            "created_at",
            "updated_at",
            "version",
        ]
        read_only_fields = fields

    def get_allowed_next_states(self, obj: Contract) -> list[str]:
        """委托 ContractFSM(DR-1 唯一实现),脏状态值防御性返回 []"""
        return ContractFSM.allowed_next_states(obj.contract_status)


class ContractUpdateSerializer(serializers.ModelSerializer[Contract]):
    """
    合同更新序列化器
    用途:update, partial_update action
    特点:写入字段,recordcode 只读
    """

    recordcode = serializers.CharField(read_only=True)

    class Meta:
        model = Contract
        fields = [
            "recordcode",
            "contract_code",
            "contract_name",
            "contract_type",
            "supplier_name",
            "contract_amount",
            "settlemented_price",
            "contract_total_quantity",
            "contract_start_date",
            "contract_end_date",
            "contract_status",
            "project_change",
            "project_change_type",
            "project_change_description",
            "receive_check_date",
            "initial_check_date",
            "final_check_date",
            "paid_record",
            "amount_paid",
            "amount_unpaid",
            "contract_description",
            "sort_order",
            "is_active",
        ]
        extra_kwargs = {
            "contract_name": {"required": False},
        }
        # 【BF-053 / Q-B】三字段全禁止直写:更新场景应走 payment_record 端点增删付款,
        # 而非直接改反规范化金额,否则 paid_record 明细与 amount_paid 立即分叉。
        # 【BF-246 加固 1】contract_code 转只读:合同编码为定位键不可篡改。
        # 该类未挂 StrictUnknownFieldMixin(:22,仅 asset 类使用),前端旧载荷
        # 带 contract_code 被静默忽略(read_only 语义),非 400。
        read_only_fields = ["paid_record", "amount_paid", "amount_unpaid", "contract_code"]


# ==================== 保持向后兼容 ====================
ContractSerializer = ContractCreateSerializer


class ContractBriefSerializer(serializers.ModelSerializer[Contract]):
    """
    合同摘要序列化器（白名单式，BF-170 批次 3 D4 拍板）

    用途:资产上下文的合同嵌套展示（资产详情 asset_contract / 出库详情 contract）。
    白名单仅含非财务展示字段,剔除 contract_amount / settlemented_price /
    amount_paid / amount_unpaid / paid_record 五个财务字段——资产上下文不应
    泄露合同财务域数据（合同读权限 BF-127 = system_admin-only）。

    豁免说明（R4 拍板,与 M-07 处置呼应）:contract_by_asset 端点数据主体为
    合同财务域,资产仅作查询索引条件,不构成跨域耦合,豁免剥离;保护性断言
    见 tests/test_contract_brief_scope.py（认证 + 资产行级隔离门禁仍在）。
    """

    class Meta:
        model = Contract
        fields = [
            "recordcode",
            "contract_code",
            "contract_name",
            "contract_type",
            "supplier_name",
            "contract_total_quantity",
            "contract_start_date",
            "contract_end_date",
            "contract_status",
            "contract_description",
            "sort_order",
            "is_active",
        ]
        read_only_fields = fields


class HardDiskSNSimpleSerializer(serializers.ModelSerializer[HardDiskSN]):
    """硬盘序列号精简序列化器(用于 Asset 详情嵌套)"""

    class Meta:
        model = HardDiskSN
        fields = [
            "recordcode",
            "harddisk_sn_code",
            "harddisk_type",
            "harddisk_capacity",
            "harddisk_status",
        ]


class HardDiskSNSerializer(serializers.ModelSerializer[HardDiskSN]):
    """硬盘序列号完整序列化器"""

    asset_code = serializers.CharField(source="asset_recordcode.asset_code", read_only=True)
    asset_name = serializers.CharField(source="asset_recordcode.asset_name", read_only=True)

    class Meta:
        model = HardDiskSN
        fields = [
            "recordcode",
            "asset_recordcode",
            "asset_code",
            "asset_name",
            "harddisk_sn_code",
            "harddisk_type",
            "harddisk_capacity",
            "harddisk_status",
            "harddisk_description",
            "version",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["recordcode", "created_at", "updated_at"]


class HardDiskSNCreateSerializer(serializers.ModelSerializer[HardDiskSN]):
    """硬盘序列号创建序列化器"""

    class Meta:
        model = HardDiskSN
        fields = [
            "asset_recordcode",
            "harddisk_sn_code",
            "harddisk_type",
            "harddisk_capacity",
            "harddisk_status",
            "harddisk_description",
        ]
        extra_kwargs = {
            "asset_recordcode": {"required": True},
            "harddisk_sn_code": {"required": True},
        }


class DiskItemSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """批量操作单条硬盘"""

    recordcode = serializers.CharField(required=False, help_text="已有记录的 recordcode(更新时传入)")
    harddisk_sn_code = serializers.CharField(max_length=100)
    harddisk_type = serializers.ChoiceField(choices=HardDiskSN.HARDDISK_TYPE_CHOICES, required=False)
    harddisk_capacity = serializers.CharField(required=False, max_length=20)
    harddisk_status = serializers.ChoiceField(choices=HardDiskSN.HARDDISK_STATUS_CHOICES, required=False)
    harddisk_description = serializers.CharField(required=False, allow_blank=True)


class HardDiskSNBatchSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """批量保存硬盘序列号(资产入库时调用)"""

    asset_recordcode = serializers.CharField(required=True)
    disks = DiskItemSerializer(many=True)

    def validate(self, data: Any) -> None:
        disks = data.get("disks", [])
        if not disks:
            raise serializers.ValidationError("硬盘列表不能为空")
        sn_codes = [d["harddisk_sn_code"].strip() for d in disks]
        if len(sn_codes) != len(set(sn_codes)):
            raise serializers.ValidationError("硬盘序列号不能重复")
        return data  # type: ignore[no-any-return]


class CodeField(serializers.Field):  # type: ignore[type-arg]
    def __init__(self, code_key: str, **kwargs: Any) -> None:
        self.code_key = code_key
        super().__init__(**kwargs)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, str):
            return {self.code_key: data}
        elif isinstance(data, dict) and self.code_key in data:
            return data
        raise serializers.ValidationError(f"请传入字符串或包含 {self.code_key} 的字典")

    def to_representation(self, value: Any) -> str | None:
        if hasattr(value, self.code_key):
            return getattr(value, self.code_key)  # type: ignore[no-any-return]
        elif isinstance(value, dict) and self.code_key in value:
            return value.get(self.code_key)
        return None


class ContractSimpleSerializer(serializers.Serializer):  # type: ignore[type-arg]
    contract_code = serializers.CharField(required=True)


class StorageSimpleSerializer(serializers.Serializer):  # type: ignore[type-arg]
    storage_code = serializers.CharField(required=True)


class AssettypeSimpleSerializer(serializers.Serializer):  # type: ignore[type-arg]
    type_code = serializers.CharField(required=True)

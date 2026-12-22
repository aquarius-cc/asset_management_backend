"""
通用批量操作序列化器

包含 Contract、Storage、AssetType 的批量创建/删除序列化器,
这些不隶属于特定模型模块,统一归入 batch_serializers。
"""

from typing import Any

from rest_framework import serializers

from core.batch_mixins import BaseBatchDeleteSerializer
from core.constants import MAX_BATCH_SIZE as DEFAULT_MAX_BATCH_SIZE


# ========== 合同批量操作序列化器 ==========


class ContractBatchDeleteSerializer(BaseBatchDeleteSerializer):
    """【P3-优化】批量删除合同请求校验"""

    ids = serializers.ListField(child=serializers.CharField(), required=True, help_text="合同编码列表")


class ContractBatchCreateItemSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """【新增】单条合同批量创建数据校验"""

    row_number = serializers.IntegerField(required=False, help_text="Excel 行号")
    contract_code = serializers.CharField(required=True, max_length=20, help_text="合同编码")
    contract_name = serializers.CharField(required=True, max_length=100, help_text="合同名称")
    # 【BF-055】前端 contractBatchImport.config.ts 一直构造该键,但本序列化器此前未声明,
    # DRF 对未声明键静默丢弃 —— 导入模板的「已付金额」列填了不落库。补上后由
    # ContractService.create_contract 规范化为一条 approved 期初付款记录。
    amount_paid = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, help_text="期初已付金额(保存时转为一条已通过的付款记录)"
    )
    # 【审查发现 3-1】前端导入模板与合同表单一直构造这三键,但本序列化器此前未声明,
    # DRF 对未声明键静默丢弃 ——「结算价格/初验日期/终验日期」列填了不落库。补上后由
    # ContractService.create_contract 经 create(**contract_data) 直接透传落库。
    # 三字段模型均 blank=True/null=True,故 allow_null=True 与「空白日期归一 null」前端契约对齐。
    settlemented_price = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, allow_null=True, help_text="最终结算金额(元)"
    )
    initial_check_date = serializers.DateField(required=False, allow_null=True, help_text="初步验收日期")
    final_check_date = serializers.DateField(required=False, allow_null=True, help_text="最终验收日期")
    contract_type = serializers.ChoiceField(
        choices=[
            ("tender_procurement", "招标采购合同"),
            ("service", "服务合同"),
            ("information_construction", "信息化建设合同"),
            ("direct_procurement", "直接采购合同"),
        ],
        required=False,
        default="tender_procurement",
        help_text="合同类型",
    )
    contract_amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, help_text="合同金额", write_only=True
    )
    supplier_name = serializers.CharField(required=False, max_length=100, help_text="合同供应商")
    contract_start_date = serializers.DateField(required=False, help_text="合同开始日期")
    contract_end_date = serializers.DateField(required=False, help_text="合同结束日期")
    contract_status = serializers.ChoiceField(
        choices=[
            ("purchasing", "供货中"),
            ("purchase_finished", "供货完成"),
            ("receive_check", "到货验收"),
            ("initial_check", "初步验收"),
            ("project_settlement", "结算中"),
            ("settlement_done", "结算完成"),
            ("final_check", "最终验收"),
            ("project_finished", "项目结束"),
        ],
        required=False,
        default="purchasing",
        help_text="合同状态",
    )


class ContractBatchCreateSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """【新增】批量创建合同请求校验"""

    MAX_BATCH_SIZE = DEFAULT_MAX_BATCH_SIZE  # DR-1: 常量单一来源(core/constants.py)
    items = ContractBatchCreateItemSerializer(many=True, required=True)

    def validate_items(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(value) > self.MAX_BATCH_SIZE:
            raise serializers.ValidationError(f"单次批量创建不能超过 {self.MAX_BATCH_SIZE} 条")
        # 检查编码重复
        codes = [item.get("contract_code") for item in value if item.get("contract_code")]
        if len(codes) != len(set(codes)):
            raise serializers.ValidationError("提交记录中存在重复的合同编码")
        return value


class ContractBatchPaymentRecordItemSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """单条历史付款回填数据校验(BF-054)

    【决策 Q-C】不开放 status 字段:回填条目一律由 Service 内部 add → approve 落到
    approved,保持「approved 仅由 approve_payment_record 产生」这一状态机单一入口。
    payment_method 为自由文本(仅存于 paid_record 明细,不参与查询),故不设 ChoiceField。
    """

    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=True, help_text="付款金额")
    description = serializers.CharField(required=False, allow_blank=True, default="", help_text="付款说明")
    payment_date = serializers.DateField(required=False, help_text="付款发生日期(YYYY-MM-DD),缺省取当天")
    payment_method = serializers.CharField(
        required=False, default="bank_transfer", help_text="支付方式(自由文本,如 bank_transfer/cash/check)"
    )


class ContractBatchPaymentRecordSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """【新增】批量回填历史付款记录请求校验(BF-054)

    形态与 ContractBatchCreateSerializer 同构(items + validate_items 长度/去重),
    供上传已执行合同时一次性录入其历史付款,替代「每笔发 add + approve 两次请求」。
    """

    MAX_BATCH_SIZE = DEFAULT_MAX_BATCH_SIZE  # DR-1: 常量单一来源(core/constants.py)
    items = ContractBatchPaymentRecordItemSerializer(many=True, required=True)

    def validate_items(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(value) > self.MAX_BATCH_SIZE:
            raise serializers.ValidationError(f"单次批量回填不能超过 {self.MAX_BATCH_SIZE} 条")
        if len(value) == 0:
            raise serializers.ValidationError("回填条目不能为空")
        return value


# ========== 仓库批量操作序列化器 ==========


class StorageBatchDeleteSerializer(BaseBatchDeleteSerializer):
    """批量删除仓库请求校验"""

    ids = serializers.ListField(child=serializers.CharField(), required=True, help_text="仓库编码列表")


class StorageBatchCreateItemSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """【新增】单条仓库批量创建数据校验"""

    row_number = serializers.IntegerField(required=False, help_text="Excel 行号")
    storage_code = serializers.CharField(required=True, max_length=20, help_text="仓库编码")
    storage_name = serializers.CharField(required=True, max_length=100, help_text="仓库名称")
    storage_address = serializers.CharField(required=True, max_length=200, help_text="仓库地址")
    storage_type = serializers.ChoiceField(
        choices=[("newasset", "新货仓库"), ("recycle", "回收仓库"), ("damaged", "待报废仓库")],
        required=False,
        default="newasset",
        help_text="仓库类型",
    )
    storage_description = serializers.CharField(required=False, allow_blank=True, default="", help_text="仓库描述")


class StorageBatchCreateSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """【新增】批量创建仓库请求校验"""

    MAX_BATCH_SIZE = DEFAULT_MAX_BATCH_SIZE  # DR-1: 常量单一来源(core/constants.py)
    items = StorageBatchCreateItemSerializer(many=True, required=True)

    def validate_items(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(value) > self.MAX_BATCH_SIZE:
            raise serializers.ValidationError(f"单次批量创建不能超过 {self.MAX_BATCH_SIZE} 条")
        # 检查编码重复
        codes = [item.get("storage_code") for item in value if item.get("storage_code")]
        if len(codes) != len(set(codes)):
            raise serializers.ValidationError("提交记录中存在重复的仓库编码")
        # 检查名称重复
        names = [item.get("storage_name") for item in value if item.get("storage_name")]
        if len(names) != len(set(names)):
            raise serializers.ValidationError("提交记录中存在重复的仓库名称")
        return value


# ========== 资产类型批量操作序列化器 ==========


class AssetTypeBatchDeleteSerializer(BaseBatchDeleteSerializer):
    """批量删除资产类型请求校验"""

    ids = serializers.ListField(child=serializers.CharField(), required=True, help_text="资产类型编码列表")


class AssetTypeBatchCreateItemSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """单条资产类型批量创建数据校验"""

    row_number = serializers.IntegerField(required=False, help_text="Excel 行号(前端传入,用于错误定位)")
    type_code = serializers.CharField(required=True, max_length=30, help_text="资产类型编码")
    type_name = serializers.CharField(required=True, max_length=100, help_text="资产类型名称")
    parent_type_code = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default="", help_text="父级类型业务编码"
    )
    level = serializers.IntegerField(required=False, default=0, help_text="层级")
    type_description = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default="", help_text="资产类型描述"
    )
    sort_order = serializers.IntegerField(required=False, default=0, help_text="排序")


class AssetTypeBatchCreateSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """【新增】批量创建资产类型请求校验"""

    MAX_BATCH_SIZE = DEFAULT_MAX_BATCH_SIZE  # DR-1: 常量单一来源(core/constants.py)
    items = AssetTypeBatchCreateItemSerializer(many=True, required=True)

    def validate_items(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(value) > self.MAX_BATCH_SIZE:
            raise serializers.ValidationError(f"单次批量创建不能超过 {self.MAX_BATCH_SIZE} 条")
        # 检查编码重复
        codes = [item.get("type_code") for item in value if item.get("type_code")]
        if len(codes) != len(set(codes)):
            raise serializers.ValidationError("提交记录中存在重复的资产类型编码")
        return value


# ========== 损坏资产批量操作序列化器 ==========


class BrokenAssetBatchCreateItemSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """单条损坏资产批量创建数据校验"""

    row_number = serializers.IntegerField(required=False, help_text="Excel 行号")
    asset_code = serializers.CharField(required=True, help_text="资产编码")
    broken_date = serializers.DateField(required=False, help_text="损坏日期")
    broken_reason = serializers.CharField(required=True, max_length=200, help_text="损坏原因")
    broken_description = serializers.CharField(required=False, allow_blank=True, default="", help_text="损坏描述")


class BrokenAssetBatchCreateSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """批量创建损坏资产请求校验"""

    MAX_BATCH_SIZE = DEFAULT_MAX_BATCH_SIZE  # DR-1: 常量单一来源(core/constants.py)
    items = BrokenAssetBatchCreateItemSerializer(many=True, required=True)

    def validate_items(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(value) > self.MAX_BATCH_SIZE:
            raise serializers.ValidationError(f"单次批量创建不能超过 {self.MAX_BATCH_SIZE} 条")
        return value


# ========== 遗失资产批量操作序列化器 ==========


class LostAssetBatchCreateItemSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """单条遗失资产批量创建数据校验"""

    row_number = serializers.IntegerField(required=False, help_text="Excel 行号")
    asset_code = serializers.CharField(required=True, help_text="资产编码")
    lost_date = serializers.DateField(required=True, help_text="遗失日期")
    lost_reason = serializers.CharField(required=True, max_length=200, help_text="遗失原因")
    lost_description = serializers.CharField(required=False, allow_blank=True, default="", help_text="遗失描述")


class LostAssetBatchCreateSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """批量创建遗失资产请求校验"""

    MAX_BATCH_SIZE = DEFAULT_MAX_BATCH_SIZE  # DR-1: 常量单一来源(core/constants.py)
    items = LostAssetBatchCreateItemSerializer(many=True, required=True)

    def validate_items(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(value) > self.MAX_BATCH_SIZE:
            raise serializers.ValidationError(f"单次批量创建不能超过 {self.MAX_BATCH_SIZE} 条")
        asset_codes = [item.get("asset_code") for item in value]
        if len(asset_codes) != len(set(asset_codes)):
            raise serializers.ValidationError("提交记录中存在重复的资产编码")
        return value


# ========== 资产生命周期批量删除序列化器(批次②b, BaseBatchDeleteSerializer 收敛) ==========


class BrokenAssetBatchDeleteSerializer(BaseBatchDeleteSerializer):
    """损坏资产记录批量删除请求校验"""

    ids = serializers.ListField(child=serializers.CharField(), required=True, help_text="损坏资产记录编码列表")


class LostAssetBatchDeleteSerializer(BaseBatchDeleteSerializer):
    """遗失资产记录批量删除请求校验"""

    ids = serializers.ListField(child=serializers.CharField(), required=True, help_text="遗失资产记录编码列表")


class FoundAssetBatchDeleteSerializer(BaseBatchDeleteSerializer):
    """找回资产记录批量删除请求校验"""

    ids = serializers.ListField(child=serializers.CharField(), required=True, help_text="找回资产记录编码列表")

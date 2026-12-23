"""
未登记资产序列化器

该模块定义 DRF 序列化器,用于 API 请求/响应的数据验证和转换。

【AGENTS 规范 - 序列化器设计】
- 输入校验:验证字段类型、必填项、业务规则
- 输出控制:控制响应字段,保护敏感信息
- 嵌套序列化:外键字段使用 PrimaryKeyRelatedField 或 StringRelatedField
- 文档化:字段添加 help_text

【序列化器列表】
- UnregisteredAssetCreateSerializer: 创建请求
- UnregisteredAssetUpdateSerializer: 更新请求
- UnregisteredAssetApproveSerializer: 审批请求
- UnregisteredAssetListSerializer: 列表响应(精简字段)
- UnregisteredAssetDetailSerializer: 详情响应(完整字段)
"""

from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.unregisteredasset.constants import UNREGISTERED_UPDATE_ALLOWED_FIELDS
from apps.unregisteredasset.models import UnregisteredAsset
from core.batch_mixins import BaseBatchDeleteSerializer
from core.field_visibility import strip_purchase_price_fields


class UnregisteredAssetCreateSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """
    未登记资产创建序列化器

    用于创建未登记资产申请的请求验证。

    【校验规则】
    - scenario_type: 必填,必须是有效选项
    - asset_name: 必填,最大长度 100
    - discovery_date: 必填,日期格式
    - discovery_location: 必填,最大长度 200
    - related_asset: S2/S3 场景必填
    """

    class Meta:
        model = UnregisteredAsset
        fields = [
            "scenario_type",
            "discovery_date",
            "discovery_location",
            "asset_name",
            "asset_brand",
            "asset_specification",
            "unregistered_asset_type",
            "estimated_value",
            "related_asset",
            "unregistered_asset_storage",
            "handle_description",
            "attachments",
        ]
        extra_kwargs = {
            "scenario_type": {
                "required": True,
                "help_text": "场景类型:s1_no_record/s2_no_outasset/s3_status_mismatch",
            },
            "discovery_date": {"required": True, "help_text": "发现日期,格式:YYYY-MM-DD"},
            "discovery_location": {"required": True, "help_text": "发现地点"},
            "asset_name": {"required": True, "help_text": "资产名称"},
            "asset_brand": {"required": False, "help_text": "资产品牌(可选)"},
            "asset_specification": {"required": False, "help_text": "资产规格(可选)"},
            "unregistered_asset_type": {"required": False, "help_text": "资产类型(可选)"},
            "estimated_value": {"required": False, "help_text": "预估价值(可选)"},
            "related_asset": {"required": False, "help_text": "关联资产编码(S2/S3场景必填)"},
            "unregistered_asset_storage": {"required": False, "help_text": "目标仓库(可选)"},
            "handle_description": {"required": False, "help_text": "处理说明(可选)"},
            "attachments": {"required": False, "help_text": "附件列表(可选,JSON数组格式)"},
        }

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        """
        跨字段校验

        【业务规则】
        - S2/S3 场景必须提供 related_asset
        - S1 场景不应提供 related_asset
        """
        scenario_type = data.get("scenario_type")
        related_asset = data.get("related_asset")

        if scenario_type in ["s2_no_outasset", "s3_status_mismatch"]:
            if not related_asset:
                raise serializers.ValidationError({"related_asset": f"{scenario_type} 场景必须关联现有资产"})

        if scenario_type == "s1_no_record" and related_asset:
            raise serializers.ValidationError({"related_asset": "S1 场景不应关联现有资产"})

        return data


class UnregisteredAssetUpdateSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """
    未登记资产更新序列化器

    用于更新未登记资产信息的请求验证。
    仅允许更新白名单内的字段。

    【第4批·步骤6】fields 引用 constants.UNREGISTERED_UPDATE_ALLOWED_FIELDS
    (DR-1 单源,与 Service 写入集合共用);CreateSerializer 保留 12 创建字段
    (创建期契约,含 scenario_type/discovery_date/related_asset,不经本白名单)。
    """

    class Meta:
        model = UnregisteredAsset
        fields = list(UNREGISTERED_UPDATE_ALLOWED_FIELDS)
        extra_kwargs = {field: {"required": False} for field in fields}


class UnregisteredAssetApproveSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """
    未登记资产审批序列化器

    用于审批处理的请求验证。
    """

    handle_type = serializers.ChoiceField(
        choices=[
            ("create_and_recycle", "新建资产并回收"),
            ("create_and_damaged", "新建资产并报废"),
            ("supplement_and_recycle", "补建记录并回收"),
            ("correct_and_recycle", "修正状态并回收"),
            ("reject", "拒绝处理"),
        ],
        required=True,
        help_text="处理方式",
    )
    approver = serializers.CharField(required=True, help_text="审批人工号")
    approval_remark = serializers.CharField(required=False, allow_blank=True, help_text="审批备注")


class UnregisteredAssetListSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """
    未登记资产列表序列化器

    用于列表响应,返回精简字段。
    """

    scenario_type_display = serializers.CharField(
        source="get_scenario_type_display", read_only=True, help_text="场景类型显示文本"
    )
    approval_status_display = serializers.CharField(
        source="get_approval_status_display", read_only=True, help_text="审批状态显示文本"
    )
    # [BF-230] 发现人姓名兜底：活数据优先 → 快照兜底 → 末级 ""（非 None）。
    # 本域基线 discovery_person_name 为非空 string（无 nullable，在 required，
    # api-schema-baseline.json:26934-26938），故末级落 "" 且 extend_schema_field
    # 不加 allow_null（与 Asset 侧 entry_person_name 的 allow_null 口径不同，
    # 各自按基线对齐）。help_text 保留以维持基线 description="发现人姓名"。
    # 防御性冗余：DBA 绕过约束硬删员工时 FK 目标物理缺失，本域列表 select_related
    # 为 INNER JOIN（必填 FK），悬空行整行不可见 → 兜底当前不可达，为未来查询层
    # 放开留接口（BF-230 账本口径）。
    discovery_person_name = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(help_text="发现人姓名"))
    def get_discovery_person_name(self, obj: UnregisteredAsset) -> str:
        try:
            emp = obj.discovery_person
        except ObjectDoesNotExist:
            emp = None
        if emp is not None:
            live = getattr(emp, "employee_name", None)
            if live:
                return str(live)
        return str(obj.discovery_person_name_snapshot or "")

    class Meta:
        model = UnregisteredAsset
        fields = [
            "id",
            "unregistered_code",
            "scenario_type",
            "scenario_type_display",
            "asset_name",
            "discovery_date",
            "discovery_location",
            "approval_status",
            "approval_status_display",
            "discovery_person_name",
            "created_at",
        ]


class UnregisteredAssetDetailSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """
    未登记资产详情序列化器

    用于详情响应,返回完整字段。

    【BF-251 口径①扩展】estimated_value 为 asset_purchase_price 审批前同义字段
    （handlers.py:83），随 PURCHASE_PRICE_FIELDS 剔除面纳入角色门控——非
    system_admin 的 retrieve/create/update/batch-create 响应不返回该字段。
    顶层序列化器 __init__ 内 self.context 即构造期传入 context（无嵌套时序问题）。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        strip_purchase_price_fields(self)

    scenario_type_display = serializers.CharField(source="get_scenario_type_display", read_only=True)
    handle_type_display = serializers.CharField(source="get_handle_type_display", read_only=True)
    approval_status_display = serializers.CharField(source="get_approval_status_display", read_only=True)
    discovery_person = serializers.SerializerMethodField()
    approver = serializers.SerializerMethodField()
    related_asset = serializers.SerializerMethodField()
    result_asset = serializers.SerializerMethodField()

    class Meta:
        model = UnregisteredAsset
        fields = [
            "id",
            "unregistered_code",
            "scenario_type",
            "scenario_type_display",
            "discovery_date",
            "discovery_location",
            "discovery_person",
            "asset_name",
            "asset_brand",
            "asset_specification",
            "unregistered_asset_type",
            "estimated_value",
            "related_asset",
            "handle_type",
            "handle_type_display",
            "unregistered_asset_storage",
            "handle_description",
            "approval_status",
            "approval_status_display",
            "approver",
            "approval_date",
            "approval_remark",
            "result_asset",
            "result_recycle_asset",
            "result_damaged_asset",
            "attachments",
            "created_at",
            "updated_at",
        ]

    def get_discovery_person(self, obj: UnregisteredAsset) -> dict[str, Any] | None:
        """获取发现人信息"""
        # [BF-230] 悬空兜底（论证走 # 注释不进 schema，保基线 description 逐字节零漂移）：
        # DBA 绕过约束硬删员工时 FK 目标物理缺失，obj.discovery_person 抛
        # RelatedObjectDoesNotExist（ObjectDoesNotExist 子类，继承 AttributeError 非假值，
        # 直取即冒泡 500——本域真正的读侧爆点）。捕获后回退快照 dict 保持 {jobcode,name}
        # 形状；两侧皆空仍返 None（基线 :26699 已 nullable → schema 零漂移）。
        # 防御性冗余：应用内硬删被 DB 约束拒（提交期 IntegrityError 回滚），DBA 绕过为
        # 低概率运维场景，为未来查询层放开留接口（BF-230 账本口径）。
        try:
            emp = obj.discovery_person
        except ObjectDoesNotExist:
            emp = None
        if emp is not None:
            return {
                "jobcode": emp.employee_jobcode,
                "name": emp.employee_name,
            }
        # 悬空/缺失：回退快照（活数据优先原则的兜底分支）
        jobcode = obj.discovery_person_jobcode_snapshot
        name = obj.discovery_person_name_snapshot
        if jobcode or name:
            return {"jobcode": jobcode, "name": name}
        return None

    def get_approver(self, obj: UnregisteredAsset) -> dict[str, Any] | None:
        """获取审批人信息"""
        # [BF-231] FK 目标物理缺失（DBA 绕过约束）时描述符抛 RelatedObjectDoesNotExist
        # （ObjectDoesNotExist 子类），直取冒泡 500；捕获后回退 None 维持 nullable 契约。
        try:
            approver = obj.approver
        except ObjectDoesNotExist:
            approver = None
        if approver is not None:
            return {
                "jobcode": approver.employee_jobcode,
                "name": approver.employee_name,
            }
        return None

    def get_related_asset(self, obj: UnregisteredAsset) -> dict[str, Any] | None:
        """获取关联资产信息"""
        # [BF-231] FK 目标物理缺失（DBA 绕过约束）时描述符抛 RelatedObjectDoesNotExist
        # （ObjectDoesNotExist 子类），直取冒泡 500；捕获后回退 None 维持 nullable 契约。
        try:
            asset = obj.related_asset
        except ObjectDoesNotExist:
            asset = None
        if asset is not None:
            return {
                "code": asset.asset_code,
                "name": asset.asset_name,
            }
        return None

    def get_result_asset(self, obj: UnregisteredAsset) -> dict[str, Any] | None:
        """获取结果资产信息"""
        # [BF-231] FK 目标物理缺失（DBA 绕过约束）时描述符抛 RelatedObjectDoesNotExist
        # （ObjectDoesNotExist 子类），直取冒泡 500；捕获后回退 None 维持 nullable 契约。
        try:
            asset = obj.result_asset
        except ObjectDoesNotExist:
            asset = None
        if asset is not None:
            return {
                "code": asset.asset_code,
                "name": asset.asset_name,
                "status": asset.asset_current_status,
            }
        return None


class UnregisteredAssetBatchDeleteSerializer(BaseBatchDeleteSerializer):
    """未登记资产批量删除请求校验(批次③收编, 与其他域同骨架)"""

    ids = serializers.ListField(child=serializers.CharField(), required=True, help_text="未登记资产编码列表")

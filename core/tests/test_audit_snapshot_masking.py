"""OP-05 审计快照脱敏单元测试(OC-3 唯一实现, DR-1/DR-4)

mask_sensitive_snapshot: 递归脱敏、幂等、未登记字段原样透传、None/空串透传、非 str 不崩。
BF-243/254 契约锁: 采购单价及派生面刻意不入登记表(写侧明文+读侧剔除)边界断言。
"""

import pytest

from core.audit_sanitizer import mask_sensitive_snapshot
from utils.string_utils import mask_phone_number


class TestMaskSensitiveSnapshot:
    def test_top_level_phone_masked(self):
        data = {"employee_phone": "13812345678", "employee_name": "张三"}
        result = mask_sensitive_snapshot(data)

        assert result["employee_phone"] == "138****5678"
        assert result["employee_name"] == "张三"

    def test_nested_dict_masked(self):
        data = {"before": {"employee_phone": "13812345678"}}
        result = mask_sensitive_snapshot(data)

        assert result["before"]["employee_phone"] == "138****5678"

    def test_unregistered_field_passthrough(self):
        data = {"employee_name": "13812345678", "other_phone": "13812345678"}
        result = mask_sensitive_snapshot(data)

        # 仅登记字段名脱敏, 未登记字段(即使值形似手机号)原样透传
        assert result == data

    def test_none_and_empty_passthrough(self):
        assert mask_sensitive_snapshot(None) is None
        assert mask_sensitive_snapshot({}) == {}
        assert mask_sensitive_snapshot({"employee_phone": ""}) == {"employee_phone": ""}
        assert mask_sensitive_snapshot({"employee_phone": None}) == {"employee_phone": None}

    def test_non_str_value_not_crash(self):
        data = {"employee_phone": 13812345678, "count": 3}
        result = mask_sensitive_snapshot(data)

        assert result == data

    def test_idempotent(self):
        once = mask_sensitive_snapshot({"employee_phone": "13812345678"})
        twice = mask_sensitive_snapshot(once)

        # 幂等: 已脱敏值再脱敏结果不变(掩码值 12 位, 前 3 后 4 重新掩码结果相同)
        assert twice == once
        assert mask_phone_number("138****5678") == "138****5678"


class TestMaskerRegistryExtensible:
    """【MA-19】登记机制可扩展: 新 PII 字段登记 masker 后即生效(不动生产登记表)"""

    def test_new_field_registration_takes_effect(self, monkeypatch):
        from core import audit_sanitizer

        fake_field = "test_extensible_pii_field"
        monkeypatch.setitem(audit_sanitizer.AUDIT_SENSITIVE_FIELD_MASKERS, fake_field, mask_phone_number)

        result = audit_sanitizer.mask_sensitive_snapshot({fake_field: "13812345678"})
        assert result[fake_field] == "138****5678"

    def test_registry_covers_known_pii_fields(self):
        """登记表须覆盖唯一已知 PII 键 employee_phone(防误删); 新增键须同步本断言(MA-19 按需另批)."""
        from core import audit_sanitizer

        assert {"employee_phone"} <= set(audit_sanitizer.AUDIT_SENSITIVE_FIELD_MASKERS)


class TestPurchasePriceNotInMaskerRegistry:
    """【BF-243/254 契约锁】采购单价及派生面刻意不入 OC-3 登记表(写侧明文+读侧剔除)。

    裁定留痕: 管理员需审计真实前后价格; masker 仅对非空 str 生效、跑在 _to_json_safe
    (Decimal→str)之前、不递归 list——机制不匹配, 读侧由序列化器 to_representation 按角色
    剔除(core/field_visibility)。本类锁死「单价不入登记表」边界: 若有人误把采购单价字段
    加进 AUDIT_SENSITIVE_FIELD_MASKERS, isdisjoint 断言即红(先红后绿验证锚)。
    """

    def test_purchase_price_fields_disjoint_from_masker_registry(self):
        from core import audit_sanitizer
        from core.field_visibility import PURCHASE_PRICE_FIELDS

        # 三字段全集(asset_purchase_price/price_display/estimated_value)均不得入登记表
        assert PURCHASE_PRICE_FIELDS.isdisjoint(audit_sanitizer.AUDIT_SENSITIVE_FIELD_MASKERS)
        # 显式钉住三字段(防 PURCHASE_PRICE_FIELDS 缩水成空集后 isdisjoint 假绿)
        assert PURCHASE_PRICE_FIELDS == {"asset_purchase_price", "price_display", "estimated_value"}

    @pytest.mark.parametrize("field", ["asset_purchase_price", "price_display", "estimated_value"])
    def test_purchase_price_str_value_passthrough_unmasked(self, field):
        """str 形态采购单价经 mask_sensitive_snapshot 原样透传(不掩码、不剔除键)。"""
        data = {field: "1000.00", "employee_name": "张三"}
        result = mask_sensitive_snapshot(data)

        assert result == data  # 未登记字段原样透传, 采购单价键与值均不变

    def test_employee_phone_still_masked_contraproof(self):
        """反证: 同快照内 employee_phone 仍被掩码(登记表生效), 采购单价不受影响。"""
        data = {"asset_purchase_price": "1000.00", "employee_phone": "13812345678"}
        result = mask_sensitive_snapshot(data)

        assert result["asset_purchase_price"] == "1000.00"  # 单价明文保留
        assert result["employee_phone"] == "138****5678"  # 手机号照常掩码

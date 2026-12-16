"""软删写集封闭不变量回归测试（D-16/W-3，CT-4 双红链①的 Django 侧）。

范围（vFinal.4 Step ④ #3）：
  1. 写集精确性：内存改业务字段 + is_active=False → delete() → 重载断言
     仅 tombstone（is_deleted/updated_at）变化，业务字段与 is_active 保持库中原值。
  2. is_active 不变量：参数化 Asset/Employee/RecycleAsset/RepairAsset →
     is_active 不在常量且删后库中值未变。
  3. 常量封闭性：常量恰为 ("is_deleted", "updated_at") 二元组（Django 侧镜像 A1）。
  4. T6 枚举守卫：apps.get_models() 注册具体模型中，BaseModel 具体子类
     一律未覆写 delete()（运行时递归兜底护栏规则 D 的"静态仅直接继承"边界；
     间接/多级子类由此用例覆盖）。

造数纪律（P2-15 先例 test_recordcode_retry.py）：core/tests 无 app conftest
fixtures，直接 import apps/*/tests/factories.py 与本地构造。

updated_at 断言用 >=（P2-8）：防同微秒删除 flaky；auto_now 在 update_fields
路径显式写入，正常时钟下严格前进，>= 兼容极端同刻。

双红链①取证：临时把 is_active 加入常量 → 用例 1/2/3 红 → 还原绿。
"""

from datetime import date

import pytest
from django.apps import apps as django_apps

from apps.assetmanagement.models import Asset, OutAsset, RecycleAsset, RepairAsset
from apps.assetmanagement.tests.factories import AssetFactory
from apps.usermanagement.models import Employee
from core.models import SOFT_DELETE_UPDATE_FIELDS, BaseModel


def _make_asset(**overrides):
    """造 Asset（AssetFactory 仅需 AssetType，SubFactory 自动建；无 user 依赖）。

    注意：is_active/asset_name 等字段名即模型字段名（is_active 继承自 BaseModel，
    无前缀）——Django kwargs 须用真实字段名，禁自造 asset_ 前缀。
    """
    fields: dict = {"asset_code": "SDWS-A001", "asset_name": "写集测试资产"}
    fields.update(overrides)
    return AssetFactory(**fields)


def _make_employee(**overrides) -> Employee:
    """构造未保存 Employee（test_recordcode_retry.py 先例：必填 4 字段）。"""
    fields: dict = {
        "employee_jobcode": "SDWS-EMP",
        "employee_name": "写集员工",
        "employee_phone": "13700000001",
        "employee_location": "写集位置",
    }
    fields.update(overrides)
    return Employee(**fields)


def _make_recycle_asset(asset) -> RecycleAsset:
    """造 RecycleAsset。

    必填：outasset_recordcode（OneOne FK 非空）+ recycle_asset_date。
    OutAsset 自身必填仅 outasset_number(default=1)/outasset_date(default=now)，
    裸建即可；asset_recordcode 在 OutAsset 上可空。
    """
    outasset = OutAsset.objects.create(asset_recordcode=asset)
    return RecycleAsset.objects.create(
        outasset_recordcode=outasset,
        asset_recordcode=asset,
        recycle_asset_date=date(2026, 1, 1),
    )


def _make_repair_asset(asset) -> RepairAsset:
    """造 RepairAsset（必填：repair_date/repair_status/repair_reason；asset FK 可空）。"""
    return RepairAsset.objects.create(
        asset_recordcode=asset,
        repair_date=date(2026, 1, 1),
        repair_status=RepairAsset.RepairStatus.IN_PROGRESS,
        repair_reason="写集测试",
    )


# ==================== 用例 1：写集精确性 ====================


@pytest.mark.django_db
class TestDeleteWritesOnlyTombstoneFields:
    """delete() 只写 tombstone 字段，业务字段与 is_active 在库中保持原值。"""

    def test_delete_writes_only_tombstone_fields(self):
        asset = _make_asset(is_active=False, asset_name="原名称")
        asset.refresh_from_db()
        original_updated_at = asset.updated_at
        original_recordcode = asset.recordcode

        # 内存改业务字段 + is_active（delete() 不应持久化这些变更）
        asset.asset_name = "内存改名不应落库"
        asset.is_active = True
        asset.delete()

        fresh = Asset.all_objects.get(recordcode=original_recordcode)
        assert fresh.is_deleted is True
        assert fresh.updated_at >= original_updated_at  # P2-8：>= 防同微秒 flaky
        assert fresh.asset_name == "原名称"  # 业务字段保持库中原值
        assert fresh.is_active is False  # is_active 保持库中原值（禁追加红线）
        assert fresh.recordcode == original_recordcode  # recordcode 不变（不重试路径）

    def test_delete_with_dirty_business_fields_persists_only_tombstone(self):
        """业务字段脏内存 + delete()：库中业务字段零变化（写集封闭的行为证）。"""
        asset = _make_asset(asset_purchase_price=1000)
        asset.refresh_from_db()

        asset.asset_purchase_price = 999999  # 脏内存
        asset.delete()

        fresh = asset.__class__.all_objects.get(recordcode=asset.recordcode)
        assert fresh.asset_purchase_price == 1000  # 脏内存未落库
        assert fresh.is_deleted is True


# ==================== 用例 2：is_active 不变量（参数化） ====================


@pytest.mark.django_db
@pytest.mark.parametrize(
    "model_name",
    ["Asset", "Employee", "RecycleAsset", "RepairAsset"],
)
class TestDeleteNeverIncludesIsActive:
    """is_active 不在封闭写集，且删后库中 is_active 值不变（四模型参数化）。"""

    def _make_instance(self, model_name):
        if model_name == "Asset":
            asset = _make_asset(is_active=False)
            asset.refresh_from_db()
            return asset
        if model_name == "Employee":
            emp = _make_employee(is_active=False)
            emp.save()
            emp.refresh_from_db()
            return emp
        asset = _make_asset()
        asset.refresh_from_db()
        if model_name == "RecycleAsset":
            return _make_recycle_asset(asset)
        return _make_repair_asset(asset)

    def test_is_active_not_in_constant(self, model_name):
        assert "is_active" not in SOFT_DELETE_UPDATE_FIELDS

    def test_delete_keeps_is_active_unchanged_in_db(self, model_name):
        instance = self._make_instance(model_name)
        original_is_active = instance.is_active
        original_recordcode = instance.recordcode

        instance.delete()

        fresh = instance.__class__.all_objects.get(recordcode=original_recordcode)
        assert fresh.is_deleted is True
        assert fresh.is_active == original_is_active  # 库中 is_active 未变（禁追加红线）


# ==================== 用例 3：常量封闭性 ====================


class TestDeleteConstantIsClosedSet:
    """常量恰为 ("is_deleted", "updated_at") 二元组（Django 侧镜像护栏 A1）。"""

    def test_constant_is_exact_closed_tuple(self):
        assert SOFT_DELETE_UPDATE_FIELDS == ("is_deleted", "updated_at")

    def test_constant_is_tuple_not_mutable(self):
        """tuple 不可变——封闭性由类型保证（list 可被误 append）。"""
        assert isinstance(SOFT_DELETE_UPDATE_FIELDS, tuple)


# ==================== 用例 4：T6 枚举守卫（运行时兜底） ====================


@pytest.mark.django_db
class TestAllConcreteBaseModelsInheritDelete:
    """apps.get_models() 注册具体模型中，BaseModel 具体子类一律未覆写 delete()。

    运行时递归兜底护栏规则 D 的"静态仅识别直接继承"能力边界：
    间接/多级子类（未来若出现抽象中间层）由此用例覆盖。
    不硬编码子类计数——新增合法子类不误红，新增覆写即红。
    """

    def test_no_concrete_subclass_overrides_delete(self):
        overriders = []
        for model in django_apps.get_models():
            if not isinstance(model, type) or not issubclass(model, BaseModel):
                continue
            if model is BaseModel:
                continue
            if model._meta.abstract:  # 抽象中间层豁免（未来若出现）
                continue
            if model.delete is not BaseModel.delete:
                overriders.append(model.__name__)
        assert not overriders, (
            f"以下 BaseModel 具体子类覆写了 delete()，须走 §5.2 审批 + 豁免登记（软删写集封闭不变量）: {overriders}"
        )

    def test_all_registered_concrete_subclasses_checked(self):
        """枚举有效性自检：get_models() 确实枚举到 BaseModel 具体子类（防假绿）。"""
        concrete = [
            m
            for m in django_apps.get_models()
            if isinstance(m, type) and issubclass(m, BaseModel) and m is not BaseModel and not m._meta.abstract
        ]
        # 取证头时点为 21 个（assetmanagement 14 + unregisteredasset 1 + usermanagement 6）；
        # 不断言精确数（新增合法子类不误红），只断言枚举非空且均继承 BaseModel.delete。
        assert len(concrete) > 0
        for model in concrete:
            assert model.delete is BaseModel.delete

"""[P3-9] recordcode 碰撞重试与异常链判定测试（CT-4 回归锚）。

范围（阶段 3 批次 2，定稿方案第 4 节）：
- S0 函数级：is_recordcode_conflict 异常链判定直断言（覆盖率归属锚——
  save 路径测试只负责重试次数与最终异常，不替代函数级断言）：
  直接 sqlstate=23505 / pgcode=23505 回退 / __cause__ 包装链 /
  23505 但消息不含 recordcode → False / sqlite UNIQUE 分支 / 无 recordcode → False
- S1 save 路径：一次冲突后成功 / 连续 3 次冲突抛出（生成器调用 3 次，
  不 skip，两库都跑）/ 非 recordcode 冲突立即抛出（生成器只调用 1 次）/
  update_fields 路径不重试 / delete() 软删路径不重试

断言纪律：回滚断言用新查询；生成器调用次数用 mock.call_count 直断言；
连续冲突用例 patch 生成器固定返回同一重复码（真实 3 连撞概率≈0，
不可依赖随机碰撞），两库（SQLite/PostgreSQL）均执行不 skip。
"""

from unittest.mock import patch

import pytest
from django.db import IntegrityError

from apps.assetmanagement.models.recycle_asset import RecycleAsset
from apps.usermanagement.models import Employee
from core.models import RECORDCODE_MAX_ATTEMPTS, BaseModel, is_recordcode_conflict


def _make_employee(**overrides) -> Employee:
    """构造未保存 Employee 实例（必填字段齐备，recordcode 留空触发生成）。"""
    fields: dict[str, object] = {
        "employee_jobcode": "P39-EMP",
        "employee_name": "P39员工",
        "employee_phone": "13700003901",
        "employee_location": "P39位置",
    }
    fields.update(overrides)
    return Employee(**fields)  # type: ignore[arg-type]


# ==================== S0 函数级：is_recordcode_conflict ====================


class TestIsRecordcodeConflict:
    """is_recordcode_conflict 异常链判定直断言（不依赖 save 路径）。"""

    def test_postgresql_direct_sqlstate_23505(self):
        """sqlstate=23505 且消息含 recordcode → True。"""
        exc = IntegrityError("duplicate key value violates unique constraint am_employee_recordcode_key")
        exc.sqlstate = "23505"  # type: ignore[attr-defined]
        assert is_recordcode_conflict(exc, "postgresql") is True

    def test_postgresql_pgcode_fallback_23505(self):
        """无 sqlstate 但 pgcode=23505 回退 → True。"""
        exc = IntegrityError("duplicate key value violates unique constraint am_employee_recordcode_key")
        exc.pgcode = "23505"  # type: ignore[attr-defined]
        assert is_recordcode_conflict(exc, "postgresql") is True

    def test_postgresql_cause_chain_sqlstate_23505(self):
        """包装异常 __cause__ 带 sqlstate=23505 → True（Django 包装不转发 sqlstate）。"""
        inner = IntegrityError("duplicate key value violates unique constraint am_employee_recordcode_key")
        inner.sqlstate = "23505"  # type: ignore[attr-defined]
        outer = IntegrityError("wrapper message without sqlstate")
        outer.__cause__ = inner
        assert is_recordcode_conflict(outer, "postgresql") is True

    def test_sqlite_unique_constraint_failed_recordcode(self):
        """sqlite 分支：消息含 recordcode + UNIQUE constraint failed → True。"""
        exc = IntegrityError("UNIQUE constraint failed: am_employee.recordcode")
        assert is_recordcode_conflict(exc, "sqlite") is True

    def test_sqlstate_23505_but_message_without_recordcode(self):
        """23505 但消息不含 recordcode → False（非 recordcode 冲突）。"""
        exc = IntegrityError("UNIQUE constraint failed: am_employee.employee_phone")
        exc.sqlstate = "23505"  # type: ignore[attr-defined]
        assert is_recordcode_conflict(exc, "postgresql") is False

    def test_message_without_recordcode_returns_false(self):
        """消息不含 recordcode → False（前提不成立，任意 vendor）。"""
        exc = IntegrityError("some other integrity error")
        exc.sqlstate = "23505"  # type: ignore[attr-defined]
        assert is_recordcode_conflict(exc, "postgresql") is False
        assert is_recordcode_conflict(exc, "sqlite") is False


# ==================== S1 save 路径 ====================


@pytest.mark.django_db
class TestRecordcodeRetrySavePath:
    """save 路径：重试次数 / 最终异常 / 不重试用例（生成器调用次数直断言）。"""

    def test_retry_once_then_success(self):
        """一次冲突后成功：预创建重复码 + 生成器按序 [重复码, 新码] → 第二次成功。"""
        dup_code = "P39-DUP-ONCE"
        Employee.objects.create(
            employee_jobcode="P39-SEED1",
            employee_name="P39种子1",
            employee_phone="13700003911",
            employee_location="P39位置",
            recordcode=dup_code,
        )
        with patch(
            "core.models.generate_recordcode_with_prefix",
            side_effect=[dup_code, "P39-NEW-ONCE"],
        ) as mock_gen:
            emp = _make_employee(employee_jobcode="P39-RETRY1", employee_phone="13700003912")
            emp.save()
        assert emp.recordcode == "P39-NEW-ONCE"
        assert mock_gen.call_count == 2
        # 库中真实落盘为新码
        assert Employee.objects.filter(employee_jobcode="P39-RETRY1").first().recordcode == "P39-NEW-ONCE"

    def test_three_conflicts_raise_and_generator_called_three_times(self):
        """连续 3 次冲突：生成器固定返回同一重复码 → 抛出，调用 3 次，事务仍可查询。"""
        dup_code = "P39-DUP-3X"
        Employee.objects.create(
            employee_jobcode="P39-SEED2",
            employee_name="P39种子2",
            employee_phone="13700003921",
            employee_location="P39位置",
            recordcode=dup_code,
        )
        with patch("core.models.generate_recordcode_with_prefix", return_value=dup_code) as mock_gen:
            emp = _make_employee(employee_jobcode="P39-RETRY3", employee_phone="13700003922")
            with pytest.raises(IntegrityError):
                emp.save()
        # 断言调用 RECORDCODE_MAX_ATTEMPTS 次（1 初始 + 2 重生成）
        assert mock_gen.call_count == RECORDCODE_MAX_ATTEMPTS
        # 事务仍可查询（savepoint 逐次回滚，未污染外层）
        assert Employee.objects.filter(employee_jobcode="P39-SEED2").exists()

    def test_non_recordcode_conflict_no_retry(self):
        """非 recordcode 冲突（重复手机号）→ 立即抛出，生成器只调用 1 次。"""
        Employee.objects.create(
            employee_jobcode="P39-SEED3",
            employee_name="P39种子3",
            employee_phone="13700003931",
            employee_location="P39位置",
        )
        with patch("core.models.generate_recordcode_with_prefix", return_value="P39-UNIQ-3") as mock_gen:
            emp = _make_employee(
                employee_jobcode="P39-PHONE",
                employee_phone="13700003931",  # 与 P39-SEED3 重号
            )
            with pytest.raises(IntegrityError):
                emp.save()
        assert mock_gen.call_count == 1

    def test_update_fields_path_no_retry(self):
        """update_fields 路径（含软删）→ 生成器不调用，直接保存。"""
        emp = Employee.objects.create(
            employee_jobcode="P39-UF",
            employee_name="P39原名称",
            employee_phone="13700003941",
            employee_location="P39位置",
        )
        with patch("core.models.generate_recordcode_with_prefix") as mock_gen:
            emp.employee_name = "P39新名称"
            emp.save(update_fields=["employee_name"])
        mock_gen.assert_not_called()
        assert Employee.objects.filter(employee_jobcode="P39-UF").first().employee_name == "P39新名称"

    def test_delete_soft_delete_path_no_retry(self):
        """delete() 软删路径（update_fields）→ 生成器不调用，不重生成 recordcode。"""
        emp = Employee.objects.create(
            employee_jobcode="P39-DEL",
            employee_name="P39待删",
            employee_phone="13700003951",
            employee_location="P39位置",
        )
        original_recordcode = emp.recordcode
        with patch("core.models.generate_recordcode_with_prefix") as mock_gen:
            emp.delete()
        mock_gen.assert_not_called()
        fresh = Employee.all_objects.get(employee_jobcode="P39-DEL")
        assert fresh.is_deleted is True
        assert fresh.recordcode == original_recordcode


# ==================== S2 继承路径静态守卫（R2，零 fixture） ====================


class TestRecycleAssetInheritsBaseModelSave:
    """R2 轻量静态守卫：RecycleAsset 继承 BaseModel.save 的 recordcode 重试路径（DR-1）。

    真实 3 连撞需 Asset+OutAsset fixture（定义在 apps/assetmanagement/tests/conftest.py，
    core/tests 取不到），故用零成本静态守卫覆盖同一不变量：
    - 继承关系在场（BaseModel 子类）；
    - save 未被覆写（继承路径单一来源，重试逻辑对 RecycleAsset 天然生效）；
    - 前缀正确（RECYCLE，BaseModel.save 以 self.RECORDCODE_PREFIX 生成）。
    """

    def test_recycle_asset_is_basemodel_subclass(self):
        """RecycleAsset 是 BaseModel 子类 → 继承 save() 重试路径。"""
        assert issubclass(RecycleAsset, BaseModel)

    def test_recycle_asset_does_not_override_save(self):
        """RecycleAsset 未覆写 save → 与 BaseModel.save 同一函数对象（DR-1 单源）。"""
        assert RecycleAsset.save is BaseModel.save

    def test_recycle_asset_recordcode_prefix_is_recycle(self):
        """前缀为 RECYCLE → BaseModel.save 生成 RECYCLE-* 编码，冲突判定走同一路径。"""
        assert RecycleAsset.RECORDCODE_PREFIX == "RECYCLE"

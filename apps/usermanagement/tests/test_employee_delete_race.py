"""BF-223/3-4 员工删除守卫行锁回归测试（B 方案：单删+批删双路径）。

范围：
- 锁形态（PG-only，requires_row_lock 挡 SQLite）：delete_employee / batch_delete_employee
  删除 SELECT 含 FOR UPDATE 强锁且不含 NO KEY——钉住「删除侧强锁」，与资产 FK INSERT 的
  FOR KEY SHARE 冲突，使「先挂后删」被串行化。
- 确定性交错（PG-only）：先挂后删——挂接方持弱锁先提交 → 删除方 HAS_RELATED_ASSETS、
  员工未删、资产存在（照 test_asset_contract_race.test_attach_then_delete_rejected 范式）。
- 行为三分支（SQLite 可跑）：HAS_RELATED_ASSETS / NOT_FOUND / 成功——交既有
  test_service_coverage 兜底，此处仅补「锁内重取」新路径的单删/批删基线，避免重复（DRY/CT-4）。

PG 来源注记：锁形态/真并发用例仅 PostgreSQL 生效（requires_row_lock 挡 SQLite），
CI postgres 照常执行；SQLite 下 skip 不视为失败。
"""

import threading
import time
from collections.abc import Callable

import pytest
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext

from apps.assetmanagement.models import Asset
from apps.assetmanagement.tests.factories import AssetTypeFactory, StorageFactory
from apps.usermanagement.models import Employee
from apps.usermanagement.services import EmployeeService
from core.exceptions import AppValidationError


# SQLite 不支持 select_for_update 行级锁，真并发/锁形态用例守卫（CI 为 Postgres 照常执行）
requires_row_lock = pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="SQLite 不支持 select_for_update 行级锁，跳过真并发/锁形态用例（CI 为 Postgres）",
)


def run_in_thread(target: Callable[[], None], errors: list[str]) -> threading.Thread:
    """独立线程执行 target；异常收口进 errors 由主线程断言（照 test_asset_contract_race 范式）。"""

    def _target() -> None:
        try:
            target()
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            connections.close_all()  # 关闭本线程 DB 连接，防悬挂会话阻塞测试库销毁

    thread = threading.Thread(target=_target)
    thread.start()
    return thread


def _make_employee(jobcode: str, name: str, department) -> Employee:
    return Employee.objects.create(
        employee_jobcode=jobcode,
        employee_name=name,
        employee_department=department,
        employee_phone=f"139{abs(hash(jobcode)) % 10**8:08d}",
    )


def _make_asset(storage, asset_type, code: str, *, employee=None) -> Asset:
    """最小资产造数：挂员工 FK 触发快照派生 + 使删除守卫 HAS_RELATED_ASSETS。"""
    data: dict = {
        "asset_code": code,
        "asset_name": f"竞态资产-{code}",
        "asset_purchase_price": 100.00,
        "asset_purchase_date": "2024-01-01",
        "asset_entry_date": "2024-01-01",
        "asset_storage_recordcode": storage,
        "asset_type_recordcode": asset_type,
        "asset_current_status": Asset.AssetStatus.IN_STORE,
    }
    if employee is not None:
        data["asset_entry_person_recordcode"] = employee
    return Asset.objects.create(**data)


def _make_storage_and_type():
    """测试内自建仓库 + 资产类型（assetmanagement 工厂，usermanagement 测试不可见其 fixture）。"""
    return StorageFactory(), AssetTypeFactory(type_code=f"RT{abs(hash(object())) % 10**6:06d}", type_name="竞态类型")


@pytest.mark.django_db
@requires_row_lock
class TestEmployeeDeleteLockSqlShape:
    """C 组：锁形态断言（CaptureQueriesContext 捕获 SQL 锁子句，无需 EXPLAIN）"""

    def test_delete_employee_strong_lock_shape(self, db, department):
        """delete_employee 强锁：FOR UPDATE 且不含 NO KEY（单删路径）"""
        emp = _make_employee("LOCK-DEL-01", "锁形态员工", department)
        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            EmployeeService.delete_employee("LOCK-DEL-01", operator_jobcode="U001", operator_name="锁形态")
        lock_sql = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
        assert lock_sql, "delete_employee 未发出 FOR UPDATE 强锁"
        assert all("NO KEY" not in sql for sql in lock_sql)
        emp.refresh_from_db()
        assert emp.is_deleted

    def test_batch_delete_employee_strong_lock_shape(self, db, department):
        """batch_delete_employee 强锁：逐条 FOR UPDATE 且不含 NO KEY（批删路径）"""
        _make_employee("LOCK-BAT-01", "批删员工甲", department)
        _make_employee("LOCK-BAT-02", "批删员工乙", department)
        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            EmployeeService.batch_delete_employee(
                ["LOCK-BAT-01", "LOCK-BAT-02"], operator_jobcode="U001", operator_name="锁形态"
            )
        lock_sql = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
        assert lock_sql, "batch_delete_employee 未发出 FOR UPDATE 强锁"
        assert all("NO KEY" not in sql for sql in lock_sql)
        # 逐条取锁：两条员工各发一次删除 SELECT（非一次批量查询）
        assert len(lock_sql) >= 2


@pytest.mark.django_db(transaction=True)
@requires_row_lock
class TestEmployeeDeleteRace:
    """B 组：员工删除 vs 资产挂接真并发（确定性握手——持锁方先行，另一方确实撞锁）"""

    def test_attach_then_delete_rejected(self, db, department):
        """先挂后删：挂接方持弱锁先提交 → 删除方 HAS_RELATED_ASSETS、员工未删、资产存在"""
        storage, asset_type = _make_storage_and_type()
        emp = _make_employee("RACE-001", "竞态员工", department)
        errors: list[str] = []
        results: list[str] = []
        ev_locked = threading.Event()
        hold = threading.Event()

        def attacher_work() -> None:
            with transaction.atomic():
                # 持弱锁读员工（FOR NO KEY UPDATE），使删除方 FOR UPDATE 阻塞至本事务提交
                locked_emp = Employee.objects.select_for_update().get(employee_jobcode="RACE-001", is_deleted=False)
                ev_locked.set()
                hold.wait(timeout=5)
                _make_asset(storage, asset_type, "RACE-ASSET-01", employee=locked_emp)
                results.append("ok")  # 成功方结果须入列（list.append 为原子操作）

        def deleter_work() -> None:
            ev_locked.wait(timeout=5)
            time.sleep(0.3)  # 等挂接方持锁后才发起，保证确实撞锁
            try:
                EmployeeService.delete_employee("RACE-001", operator_jobcode="U002", operator_name="删除方")
                results.append("ok")
            except AppValidationError as exc:
                results.append(exc.error_code or "")

        t_attacher = run_in_thread(attacher_work, errors)
        assert ev_locked.wait(timeout=5), "挂接方未能取得员工行锁"
        t_deleter = run_in_thread(deleter_work, errors)
        time.sleep(0.5)  # 等删除方阻塞于行锁
        hold.set()
        t_attacher.join(timeout=30)
        t_deleter.join(timeout=30)

        assert errors == []
        assert sorted(results) == ["HAS_RELATED_ASSETS", "ok"]
        emp.refresh_from_db()
        assert not emp.is_deleted  # 员工未被删
        assert Asset.objects.filter(asset_code="RACE-ASSET-01").exists()


@pytest.mark.django_db
class TestEmployeeDeleteLockBehavior:
    """行为三分支基线（SQLite 可跑）：锁内重取新路径的 HAS_RELATED_ASSETS / NOT_FOUND / 成功

    完整行为覆盖交既有 test_service_coverage（DRY/CT-4），此处仅补「锁内重取」改造后
    单删/批删的基线锚，防止行锁改造引入行为回退。
    """

    def test_delete_rejected_when_asset_references_employee(self, db, department):
        """员工被资产引用 → HAS_RELATED_ASSETS（单删守卫锁内现查命中）"""
        storage, asset_type = _make_storage_and_type()
        emp = _make_employee("BEH-001", "被引用员工", department)
        _make_asset(storage, asset_type, "BEH-ASSET-01", employee=emp)
        with pytest.raises(AppValidationError) as exc:
            EmployeeService.delete_employee("BEH-001", operator_jobcode="U001", operator_name="测试")
        assert exc.value.error_code == "HAS_RELATED_ASSETS"
        emp.refresh_from_db()
        assert not emp.is_deleted

    def test_delete_not_found_for_missing_employee(self, db, department):
        """员工不存在 → NOT_FOUND（锁原语 DoesNotExist 映射，对齐删除域既有口径）"""
        with pytest.raises(AppValidationError) as exc:
            EmployeeService.delete_employee("NO-SUCH-CODE", operator_jobcode="U001", operator_name="测试")
        assert exc.value.error_code == "NOT_FOUND"

    def test_delete_success_when_no_reference(self, db, department):
        """无关联资产 → 软删成功 + 审计（单删成功分支基线）"""
        emp = _make_employee("BEH-002", "可删员工", department)
        EmployeeService.delete_employee("BEH-002", operator_jobcode="U001", operator_name="测试")
        emp.refresh_from_db()
        assert emp.is_deleted

    def test_batch_delete_rejected_when_asset_references_employee(self, db, department):
        """员工被资产引用 → 批删该条进 fail_items（HAS_RELATED_ASSETS，锁内现查命中）"""
        storage, asset_type = _make_storage_and_type()
        emp = _make_employee("BEH-003", "批删被引用员工", department)
        _make_asset(storage, asset_type, "BEH-ASSET-03", employee=emp)
        result = EmployeeService.batch_delete_employee(["BEH-003"], operator_jobcode="U001", operator_name="测试")
        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "HAS_RELATED_ASSETS"
        emp.refresh_from_db()
        assert not emp.is_deleted

    def test_batch_delete_not_found_for_missing_employee(self, db, department):
        """员工不存在 → 批删该条进 fail_items（NOT_FOUND，预计算快判）"""
        result = EmployeeService.batch_delete_employee(["NO-SUCH-CODE"], operator_jobcode="U001", operator_name="测试")
        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "NOT_FOUND"

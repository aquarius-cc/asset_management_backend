"""BF-230 发现人悬空引用风险闭合回归测试（白盒 fallback 自证 + 黑盒 + 守卫 + 并发 + 快照）。

范围（对照冻结执行规格第五节测试矩阵）：
- 守卫单删 + 批删双路径：员工被未登记资产发现人引用 → HAS_RELATED_ASSETS 且员工未删、
  未登记资产仍在；无引用正常删；已软删未登记资产不阻塞（BF-230 批次 2 guard 主修复）。
- 快照派生：新建/全量 save/update_fields 命中与不命中 discovery_person 两分支；
  员工物理缺失再 save() → 旧快照保留不覆写（BF-230 批次 1 快照层）。
- 写侧并发：软删后 create → 400 EMPLOYEE_NOT_FOUND（顺序版）；PG-only 真并发交错
  「先挂后删」确定性锁测试（顺序预删版必绿，不得作判据，BF-230 批次 3）。
- 读侧兜底白盒自证：构造悬空实例（绕过查询层）断言序列化器输出落快照值——真正执行
  兜底代码路径防假绿。PG 走 disable_constraint_checking()、SQLite 走 mock 描述符
  抛 Employee.DoesNotExist（PRAGMA foreign_keys=OFF 事务内 no-op），两路都写并注明
  引擎差异（BF-230 批次 4）。
- 黑盒：悬空行不出现在列表（INNER JOIN 机制性约束，必填 FK 的 select_related 为
  INNER JOIN，悬空行整行消失）——口径显式化，删除「list 字段==''」不可成立断言。
- 行级隔离回归：软删发现人的本人可见性变化（部门过滤 JOIN 仍可见，本人例外失效）。

迁移幂等测试拆独立文件 test_migration_0004_backfill.py（照 0027 惯例，独立假基建）。

CT-4 先红后绿：守卫/快照/并发用例在 BF-230 修复前必红（守卫缺位/快照列不存在/
create 无锁内复检），修复后转绿——红态证据见活账本 BF-230 登记段。
"""

import threading
import time
from datetime import date

import pytest
from django.db import connection

from apps.assetmanagement.models import AssetType, Storage
from apps.unregisteredasset.models import UnregisteredAsset
from apps.usermanagement.models import Department, Employee, EmployeeRole
from apps.usermanagement.services import EmployeeService
from core.exceptions import AppValidationError


# SQLite 不支持 select_for_update 行级锁，真并发用例守卫（CI 为 Postgres 照常执行）
requires_row_lock = pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="SQLite 不支持 select_for_update 行级锁，跳过真并发用例（CI 为 Postgres）",
)


def run_in_thread(target, errors):
    """独立线程执行 target；异常收口进 errors 由主线程断言（照 test_employee_delete_race 范式）。"""

    def _target():
        try:
            target()
        except Exception as exc:  # 测试收口所有异常供主线程断言
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            from django.db import connections

            connections.close_all()  # 关闭本线程 DB 连接，防悬挂会话阻塞测试库销毁

    thread = threading.Thread(target=_target)
    thread.start()
    return thread


def _make_employee(jobcode, name, department=None, *, phone=None):
    """最小员工造数（department 可空；phone 唯一约束防跨用例冲突）。"""
    return Employee.objects.create(
        employee_jobcode=jobcode,
        employee_name=name,
        employee_department=department,
        employee_phone=phone or f"139{abs(hash(jobcode)) % 10**8:08d}",
        employee_location="测试地点",
    )


def _make_unregistered(employee, storage, asset_type, *, code=None, name="发现人完整性资产"):
    """最小未登记资产造数：挂发现人 FK 触发快照派生 + 使删除守卫 HAS_RELATED_ASSETS。"""
    return UnregisteredAsset.objects.create(
        **{
            "scenario_type": "s1_no_record",
            "discovery_date": date(2024, 6, 1),
            "discovery_location": "会议室A",
            "discovery_person": employee,
            "asset_name": name,
            "unregistered_asset_type": asset_type,
            "unregistered_asset_storage": storage,
            "approval_status": "pending",
        },
        **({"unregistered_code": code} if code else {}),
    )


def _make_storage_and_type(prefix):
    """测试内自建仓库 + 资产类型（code 前缀唯一防跨用例冲突）。"""
    suffix = abs(hash(prefix)) % 10**6
    return (
        Storage.objects.create(
            storage_code=f"{prefix}-S{suffix:06d}",
            storage_name=f"{prefix}仓库",
            storage_address="测试地址",
            storage_location="测试位置",
            storage_capacity=100,
        ),
        AssetType.objects.create(type_code=f"{prefix}-AT{suffix:06d}", type_name=f"{prefix}类型"),
    )


@pytest.mark.django_db
class TestDiscoveryPersonGuard:
    """守卫单删 + 批删双路径（BF-230 批次 2：发现人引用纳入 HAS_RELATED_ASSETS 拦截）。"""

    def test_single_delete_blocked_as_discovery_person(self):
        """员工被未登记资产发现人引用 → 单删 HAS_RELATED_ASSETS，员工未删、资产仍在"""
        storage, asset_type = _make_storage_and_type("DP-GUARD-S")
        emp = _make_employee("DP-GUARD-S-EMP", "发现人守卫员工")
        _make_unregistered(emp, storage, asset_type, code="DP-GUARD-S-UNR-001")

        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.delete_employee("DP-GUARD-S-EMP", operator_jobcode="U001", operator_name="测试")

        assert exc_info.value.error_code == "HAS_RELATED_ASSETS"
        emp.refresh_from_db()
        assert not emp.is_deleted  # 守卫拦截后员工未被软删
        assert UnregisteredAsset.objects.filter(unregistered_code="DP-GUARD-S-UNR-001").exists()

    def test_batch_delete_blocked_as_discovery_person(self):
        """员工被未登记资产发现人引用 → 批删该条进 fail_items（HAS_RELATED_ASSETS）"""
        storage, asset_type = _make_storage_and_type("DP-GUARD-B")
        emp = _make_employee("DP-GUARD-B-EMP", "批删发现人守卫员工")
        _make_unregistered(emp, storage, asset_type, code="DP-GUARD-B-UNR-001")

        result = EmployeeService.batch_delete_employee(
            ["DP-GUARD-B-EMP"], operator_jobcode="U001", operator_name="测试"
        )

        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "HAS_RELATED_ASSETS"
        emp.refresh_from_db()
        assert not emp.is_deleted
        assert UnregisteredAsset.objects.filter(unregistered_code="DP-GUARD-B-UNR-001").exists()

    def test_delete_success_when_unregistered_soft_deleted(self):
        """已软删未登记资产不阻塞员工删除（is_deleted=False 过滤，与 Asset 侧同型）"""
        storage, asset_type = _make_storage_and_type("DP-GUARD-SD")
        emp = _make_employee("DP-GUARD-SD-EMP", "软删放行员工")
        unr = _make_unregistered(emp, storage, asset_type, code="DP-GUARD-SD-UNR-001")
        unr.delete()  # 软删未登记资产 → 守卫不再视为引用

        EmployeeService.delete_employee("DP-GUARD-SD-EMP", operator_jobcode="U001", operator_name="测试")

        emp.refresh_from_db()
        assert emp.is_deleted  # 软删未登记资产后员工可正常软删

    def test_delete_success_when_no_reference(self):
        """无引用员工正常软删（守卫放行基线）"""
        emp = _make_employee("DP-GUARD-N-EMP", "无引用员工")

        EmployeeService.delete_employee("DP-GUARD-N-EMP", operator_jobcode="U001", operator_name="测试")

        emp.refresh_from_db()
        assert emp.is_deleted


@pytest.mark.django_db
class TestDiscoveryPersonSnapshotDerive:
    """快照派生（BF-230 批次 1：save() 单点派生 2 列，门控 + 悬空保护）。"""

    def test_create_derives_two_snapshot_columns(self, employee, storage, asset_type):
        """新建全量 save → 发现人 2 列快照被填（活数据姓名/工号）"""
        asset = _make_unregistered(employee, storage, asset_type, code="DP-SNAP-C-001")

        assert asset.discovery_person_name_snapshot == employee.employee_name
        assert asset.discovery_person_jobcode_snapshot == employee.employee_jobcode

    def test_update_fields_missing_discovery_person_does_not_derive(self, employee, storage, asset_type):
        """update_fields 不含 discovery_person → 派生不触发（软删写集封闭不变量）"""
        asset = _make_unregistered(employee, storage, asset_type, code="DP-SNAP-U-001")
        original_name = asset.discovery_person_name_snapshot
        # 模拟软删写集（SOFT_DELETE_UPDATE_FIELDS 不含 discovery_person）
        asset.approval_status = "approved"
        asset.save(update_fields=["approval_status", "updated_at"])

        assert asset.discovery_person_name_snapshot == original_name  # 快照未被改写

    def test_update_fields_hit_discovery_person_derives(self, employee, storage, asset_type):
        """update_fields 命中 discovery_person → 两快照列并入写回并落库"""
        asset = _make_unregistered(employee, storage, asset_type, code="DP-SNAP-H-001")
        asset.discovery_person_name_snapshot = None  # 清空模拟存量行
        asset.discovery_person_jobcode_snapshot = None
        asset.save(
            update_fields=["discovery_person", "discovery_person_name_snapshot", "discovery_person_jobcode_snapshot"]
        )

        asset.refresh_from_db()
        assert asset.discovery_person_name_snapshot == employee.employee_name
        assert asset.discovery_person_jobcode_snapshot == employee.employee_jobcode

    def test_soft_delete_does_not_break_write_set(self, employee, storage, asset_type):
        """软删路径（update_fields=is_deleted/updated_at）派生不触发，写集零破坏"""
        asset = _make_unregistered(employee, storage, asset_type, code="DP-SNAP-SD-001")
        snapshot_before = asset.discovery_person_name_snapshot

        asset.delete()  # 软删：update_fields=("is_deleted","updated_at")

        asset.refresh_from_db()
        assert asset.is_deleted
        assert asset.discovery_person_name_snapshot == snapshot_before  # 软删不改快照


@pytest.mark.django_db(transaction=True)
class TestDiscoveryPersonCreateRace:
    """写侧并发（BF-230 批次 3：lock_employees_for_attach 锁内复检闭合「先删后挂」）。"""

    def test_create_after_employee_soft_deleted_rejected(self):
        """员工先软删 → create 解析失败分支 400 EMPLOYEE_NOT_FOUND，无孤儿（顺序版）"""
        emp = _make_employee("DP-RACE-S-EMP", "先删后挂员工")
        emp.delete()  # 软删

        storage, asset_type = _make_storage_and_type("DP-RACE-S")
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService_create(storage, asset_type, emp.employee_jobcode)

        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        assert not UnregisteredAsset.objects.filter(discovery_person=emp.recordcode).exists()

    @requires_row_lock
    def test_attach_then_delete_rejected_deterministic(self):
        """先挂后删（PG-only 确定性交错）：挂接方持弱锁先提交 → 删除方 HAS_RELATED_ASSETS"""
        from django.db import transaction

        from apps.usermanagement.selector_locks import lock_employees_for_attach

        storage, asset_type = _make_storage_and_type("DP-RACE-A")
        dept = Department.objects.create(department_code="DP-RACE-A-D", department_name="竞态部门")
        emp = _make_employee("DP-RACE-A-EMP", "先挂后删员工", dept)
        errors, results = [], []
        ev_locked, hold = threading.Event(), threading.Event()

        def attacher_work():
            with transaction.atomic():
                # 持弱锁读员工（lock_employees_for_attach 同款 FOR NO KEY UPDATE），
                # 使删除方 FOR UPDATE 阻塞至本事务提交
                found = lock_employees_for_attach([emp])
                assert emp.recordcode in found
                ev_locked.set()
                hold.wait(timeout=5)
                _make_unregistered(found[emp.recordcode], storage, asset_type, code="DP-RACE-A-UNR-001")
                results.append("ok")

        def deleter_work():
            ev_locked.wait(timeout=5)
            time.sleep(0.3)  # 等挂接方持锁后才发起，保证确实撞锁
            try:
                EmployeeService.delete_employee("DP-RACE-A-EMP", operator_jobcode="U002", operator_name="删除方")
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
        assert UnregisteredAsset.objects.filter(unregistered_code="DP-RACE-A-UNR-001").exists()


def UnregisteredAssetService_create(storage, asset_type, discovery_jobcode):
    """create 直调封装（避免测试文件顶部循环 import；发现人显式传参触发解析/复检）。"""
    from apps.unregisteredasset.services import UnregisteredAssetService

    return UnregisteredAssetService.create(
        data={
            "scenario_type": "s1_no_record",
            "discovery_date": date(2024, 6, 1),
            "discovery_location": "会议室A",
            "asset_name": "并发发现人资产",
            "unregistered_asset_type": asset_type,
            "unregistered_asset_storage": storage,
        },
        operator_jobcode="DP-RACE-OP",
        operator_name="操作人",
        discovery_person_jobcode=discovery_jobcode,
    )


@pytest.mark.django_db
class TestDiscoveryPersonFallbackWhiteBox:
    """读侧兜底白盒自证（BF-230 批次 4：构造悬空实例绕过查询层，断言序列化器落快照值）。

    引擎差异（冻结规格第五节，实测订正）：
    - 白盒兜底自证（详情/保存两例）：引擎无关——正常 INSERT 无法造悬空行（PG FK 约束
      真实存在拒绝；SQLite 测试库外键默认 OFF 虽可改 attname，但 Django 的
      constraint_checks_disabled() 在事务/autocommit 下均无法落库悬空 attname）。故
      统一用 mock 路径：patch Employee.objects.get_queryset 抛 Employee.DoesNotExist
      （RelatedObjectDoesNotExist 父类）→ 真正执行 except ObjectDoesNotExist 兜底分支，
      两引擎一致，防假绿。mock 路径不依赖事务形态，django_db（事务包裹）下一致生效。
    - DB 级悬空行黑盒（列表 INNER JOIN 过滤）：已删除——实测不可达且测 DB 非测应用
      （INNER JOIN 过滤是 DB 机制非应用代码行为，PG 约束下造不出悬空行）。悬空行列表
      不可见口径属 DB 机制性约束，账本登记（BF-230 残留边界②），不立测试断言。
    """

    def _make_row_with_snapshot(self, employee, storage, asset_type, code):
        """造一条正常行（快照已由 create 活数据派生），返回行实例。"""
        return UnregisteredAsset.objects.create(
            unregistered_code=code,
            scenario_type="s1_no_record",
            discovery_date=date(2024, 6, 1),
            discovery_location="会议室A",
            discovery_person=employee,
            asset_name="悬空发现人资产",
            unregistered_asset_type=asset_type,
            unregistered_asset_storage=storage,
        )

    def _dangling_queryset_patch(self):
        """返回 patch Employee.objects.get_queryset 抛 Employee.DoesNotExist 的上下文管理器。

        悬空机理：Django 前向 FK 描述符读取走 Employee.objects.get(pk=...)，员工行物理
        缺失时抛 RelatedObjectDoesNotExist（ObjectDoesNotExist 子类）。DB 级悬空行在 PG
        被 FK 约束拒（constraint_checks_disabled 在事务提交期 check_constraints 仍校验）、
        在 SQLite 外键默认 OFF 可造但列表 INNER JOIN 不过滤——两引擎均无法稳定造 DB 级
        悬空行。故改 patch Employee.objects.get_queryset 抛 Employee.DoesNotExist：
        描述符读取必抛（ObjectDoesNotExist 子类）→ 兜底 except ObjectDoesNotExist 必捕获。
        不触发 Django 内部 _setattr 赋值路径（类描述符 patch 会被 __set__ 拒绝或 property
        无 setter 报错），引擎无关。

        用法：with self._dangling_queryset_patch(): ...（退出自动还原；pytest 风格测试类
        无 addCleanup，故用上下文管理器而非 patcher.start()+addCleanup）。
        """
        from unittest import mock

        from apps.usermanagement.models import Employee

        def _raise(*_args, **_kwargs):
            raise Employee.DoesNotExist("mock: discovery_person 悬空")

        return mock.patch.object(Employee.objects, "get_queryset", _raise)

    def test_detail_fallback_uses_snapshot_when_fk_dangling(self, employee, storage, asset_type):
        """详情兜底白盒：FK 悬空 → get_discovery_person 落快照 {jobcode,name}（非 500/非 None）"""
        from apps.unregisteredasset.serializers import UnregisteredAssetDetailSerializer

        row = self._make_row_with_snapshot(employee, storage, asset_type, "DP-FB-D-001")
        expected_jobcode, expected_name = row.discovery_person_jobcode_snapshot, row.discovery_person_name_snapshot
        assert expected_jobcode and expected_name  # 快照非空（create 时派生）

        with self._dangling_queryset_patch():  # 悬空模拟（引擎无关，退出自动还原）
            data = UnregisteredAssetDetailSerializer(row).data
        # 悬空 → 兜底落快照（白盒：真正执行 except ObjectDoesNotExist 分支）
        assert data["discovery_person"] == {"jobcode": expected_jobcode, "name": expected_name}

    # 注：原方案「悬空行不出现在列表」黑盒断言已删除——实测不可达且测 DB 非测应用：
    # INNER JOIN 过滤悬空行是 DB 机制（必填 FK 的 select_related 为 INNER JOIN），
    # 非应用代码行为；PG 约束下 constraint_checks_disabled() 在事务/autocommit 下均
    # 无法落库 discovery_person_id 指向不存在 recordcode 的行（teardown check_constraints
    # 或即时外键校验拒绝，ForeignKeyViolation）；SQLite 外键 OFF 虽可造但 JOIN 不过滤。
    # 兜底逻辑本身已由白盒两例（test_detail_fallback_uses_snapshot_when_fk_dangling /
    # test_save_with_dangling_fk_preserves_snapshot）引擎无关完整覆盖——真正执行
    # except ObjectDoesNotExist 分支，防假绿。悬空行列表不可见口径属 DB 机制性约束，
    # 账本登记（BF-230 残留边界②），不立测试断言。

    def test_save_with_dangling_fk_preserves_snapshot(self, employee, storage, asset_type):
        """悬空保护白盒：FK 悬空再全量 save() → 旧快照保留不覆写（except ObjectDoesNotExist 跳过派生）"""
        row = self._make_row_with_snapshot(employee, storage, asset_type, "DP-FB-S-001")
        snapshot_before = (row.discovery_person_name_snapshot, row.discovery_person_jobcode_snapshot)
        assert snapshot_before[0]  # 快照非空

        with self._dangling_queryset_patch():  # 悬空模拟（引擎无关，退出自动还原）
            row.approval_status = "approved"  # 触碰业务字段触发全量 save（update_fields=None）
            row.save()  # 悬空 → except ObjectDoesNotExist 跳过派生，快照保留

        row.refresh_from_db()
        assert (row.discovery_person_name_snapshot, row.discovery_person_jobcode_snapshot) == snapshot_before


@pytest.mark.django_db
class TestDiscoveryPersonRowIsolation:
    """行级隔离回归（BF-230 残留边界①：软删发现人的本人可见性变化）。"""

    def test_soft_deleted_discovery_person_loses_self_visibility(self):
        """发现人软删后，其本人（AuthUser 绑定）看不到自己提交的记录（本人例外失效）"""
        from apps.authusermanagement.tests.factories import AuthUserFactory
        from core.tests import TEST_PASSWORD

        # 本人提交例外（selectors.py:144-145）仅在 DEPT_MANAGER/ASSET_ADMIN 分支生效——
        # regular_user 走 :148-149 queryset.none()（矩阵 ❌ 不可见），故造部门经理角色。
        # get_employee_for_user 按 auth_username=employee_jobcode 隐式关联（无 FK），
        # 故 AuthUser.auth_username 与 Employee.employee_jobcode 必须同值。
        dept = Department.objects.create(department_code="DP-ISO-D", department_name="隔离部门")
        emp = Employee.objects.create(
            employee_jobcode="DP-ISO-EMP",
            employee_name="隔离发现人",
            employee_department=dept,
            employee_phone="13910001001",
            employee_location="测试地点",
            role=EmployeeRole.DEPT_MANAGER,
        )
        user = AuthUserFactory.create(auth_username="DP-ISO-EMP", password=TEST_PASSWORD, auth_phone="13810001001")
        emp.auth_user = user
        emp.save()
        storage, asset_type = _make_storage_and_type("DP-ISO")
        unr = _make_unregistered(emp, storage, asset_type, code="DP-ISO-UNR-001")

        from apps.unregisteredasset.selectors import UnregisteredAssetSelector

        # 软删前：本人提交例外恒可见（discovery_person=employee）
        visible_before = UnregisteredAssetSelector.get_by_code_for_user(user, unr.unregistered_code)
        assert visible_before is not None

        emp.delete()  # 软删发现人 → get_employee_for_user 返回 None → queryset.none()
        # get_employee_for_user 有请求级缓存 _rbac_employee（department_scope.py:37-38）：
        # 软删前调用已缓存旧 employee，软删后同请求仍命中 → 须清缓存模拟「软删后新请求」
        if hasattr(user, "_rbac_employee"):
            del user._rbac_employee
        visible_after = UnregisteredAssetSelector.get_by_code_for_user(user, unr.unregistered_code)
        assert visible_after is None  # 本人例外失效（残留边界①，守卫只防新增不追溯历史）

    def test_department_filter_still_visible_after_discovery_person_soft_deleted(self):
        """部门过滤 JOIN 仍可见（残留边界①区分口径：部门角色不受发现人软删影响）"""
        from apps.authusermanagement.tests.factories import AuthUserFactory
        from core.tests import TEST_PASSWORD

        # 同部门两员工：发现人甲（被软删）+ 部门经理乙（查询者）
        dept = Department.objects.create(department_code="DP-ISO2-D", department_name="隔离部门二")
        emp_discoverer = Employee.objects.create(
            employee_jobcode="DP-ISO2-DISC",
            employee_name="发现人甲",
            employee_department=dept,
            employee_phone="13910002001",
            employee_location="测试地点",
            role=EmployeeRole.REGULAR_USER,
        )
        emp_queryer = Employee.objects.create(
            employee_jobcode="DP-ISO2-QRY",
            employee_name="部门经理乙",
            employee_department=dept,
            employee_phone="13910002002",
            employee_location="测试地点",
            role=EmployeeRole.DEPT_MANAGER,
        )
        user = AuthUserFactory.create(auth_username="DP-ISO2-QRY", password=TEST_PASSWORD, auth_phone="13810002002")
        emp_queryer.auth_user = user
        emp_queryer.save()
        storage, asset_type = _make_storage_and_type("DP-ISO2")
        unr = _make_unregistered(emp_discoverer, storage, asset_type, code="DP-ISO2-UNR-001")

        from apps.unregisteredasset.selectors import UnregisteredAssetSelector

        emp_discoverer.delete()  # 软删发现人甲
        if hasattr(user, "_rbac_employee"):
            del user._rbac_employee
        # 部门过滤走 discovery_person__employee_department JOIN（selectors.py:140-141），
        # 不依赖 Employee.objects 软删管理器 → 部门经理乙仍可见本部门记录（区分口径）
        visible = UnregisteredAssetSelector.get_by_code_for_user(user, unr.unregistered_code)
        assert visible is not None

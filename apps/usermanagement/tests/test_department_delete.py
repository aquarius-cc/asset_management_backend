"""[BF-215] 部门单条删除守卫收口测试(S1 闭环,CT-4 回归锚)。

范围(零 Bug 收口终稿 Phase B,方案 A 拍板:新增用例全部落本文件,存量文件零改动):
- B1  Service 层:双守卫 / 已软删 NOT_FOUND / 叶子成功+审计计数+operator 透传
- B1a 缓存端到端锚:delete_department → save 钩子 → descendants 缓存键被清(自身+祖先)
- B2  审计落库:captureOnCommitCallbacks 嵌套纪律 + 失败不上抛 + 指标口径
- B3  API 层:400+error_code / 200 信封 / 403 / 404 / 接线锚 / 批量成功+operator
- B4  残余竞态 strict-xfail(BF-216 另立项)+ 锁 SQL 形态(requires_row_lock PG-only)

PG 来源注记:B4 锁形态用例仅 PostgreSQL 生效(requires_row_lock 挡 SQLite,
CI postgres:16 照常执行);其余用例双引擎可跑。
红绿直证(CT-4,BF-210 同法):临时废除 delete_department 守卫/审计调用点
→ 本文件守卫用例点名红 → 还原 → 全绿。
残余竞态用例断言"修复后期望行为":当前 DID NOT RAISE → XFAIL(绿);
BF-216 落地后 XPASS → strict 翻红 → 强制摘标记并同步账本。
"""

import threading
import time
from collections.abc import Callable

import pytest
from django.core.cache import cache
from django.db import connection, connections, transaction
from django.test import TestCase as DjangoTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from prometheus_client import REGISTRY
from rest_framework.test import APIClient

from apps.authusermanagement.models import AuthUser
from apps.usermanagement.audit_adapter import DepartmentAuditAdapter
from apps.usermanagement.employee_serializers import EmployeeCreateSerializer
from apps.usermanagement.models import Department, Employee, EmployeeRole
from apps.usermanagement.selectors import DepartmentSelector
from apps.usermanagement.services import DepartmentService, EmployeeService
from apps.usermanagement.tests.factories import DepartmentFactory
from apps.usermanagement.utils.department_cache import descendants_cache_key
from core.exceptions import AppValidationError
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD
from utils.user_utils import resolve_operator


# SQLite 不支持 select_for_update 行级锁,锁形态用例守卫(CI 为 Postgres 照常执行)
requires_row_lock = pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="SQLite 不支持 select_for_update 行级锁,跳过锁形态用例(CI 为 Postgres)",
)

METRIC = "asset_mgmt_audit_write_failed_total"


def _metric_value(channel: str) -> float | None:
    return REGISTRY.get_sample_value(METRIC, {"channel": channel})


_phone_seq = 0


def _next_phone() -> str:
    """手机号序列(规避 employee_phone/auth_phone 唯一约束冲突,同 _make_user 先例)。"""
    global _phone_seq
    _phone_seq += 1
    return f"139{_phone_seq:08d}"


def run_in_thread(target: Callable[[], None], errors: list[str]) -> threading.Thread:
    """独立线程执行 target;异常收口进 errors 由主线程断言(test_asset_contract_race.py:35-48 同构)。"""

    def _target() -> None:
        try:
            target()
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            connections.close_all()  # 关闭本线程 DB 连接,防悬挂会话阻塞测试库销毁

    thread = threading.Thread(target=_target)
    thread.start()
    return thread


def _make_user_client(username: str, role: EmployeeRole):
    """自足用户构造(先例:test_batch_delete_view_api._make_user + 工厂自带惯例)。

    Employee 无 auth_user FK 绑定且 auth_username == employee_jobcode →
    resolve_operator 命中第二级命名约定(无 FK 且无命名约定命中才兜底第三级 auth_username)。
    """
    user = AuthUser.objects.create_user(auth_username=username, password=TEST_PASSWORD, auth_phone=_next_phone())
    Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}员工",
        employee_department=None,
        role=role,
        employee_phone=_next_phone(),
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.fixture
def sys_admin(db):
    """system_admin:(client, user) 元组(user 供 resolve_operator 动态断言)。"""
    return _make_user_client("TD_SYS", EmployeeRole.SYSTEM_ADMIN)


@pytest.fixture
def regular_user(db):
    """regular_user:(client, user) 元组(403 门禁断言)。"""
    return _make_user_client("TD_REG", EmployeeRole.REGULAR_USER)


@pytest.fixture
def leaf_dept(db):
    """叶子部门:无员工、无子部门,可直接删除。"""
    return DepartmentFactory(
        department_code="TD_LEAF",
        department_name="TD叶部门",
        department_information="TD信息员",
    )


@pytest.fixture
def race_serializer(leaf_dept):
    """【B4①】部门存活时的序列化器校验(SlugRelatedField 捕获 Department 实例)。

    置于夹具:其失败报 ERROR 而非被 XFAIL 吞掉,防假绿。
    """
    serializer = EmployeeCreateSerializer(
        data={
            "employee_jobcode": "TD_RACE1",
            "employee_name": "竞态员工",
            "employee_phone": _next_phone(),
            "employee_location": "TD竞态位置",
            "employee_department_code": leaf_dept.department_code,
        }
    )
    assert serializer.is_valid(), serializer.errors
    return serializer


@pytest.mark.django_db
class TestDeleteDepartmentServiceGuards:
    """B1 Service 层守卫与审计计数(单条/批量收敛同源 delete_department)。"""

    def test_delete_with_employees_rejected(self, department, test_employee, monkeypatch):
        """有员工 → DEPT_HAS_EMPLOYEES,部门未删、审计不触发。"""
        audit_calls = []
        monkeypatch.setattr(DepartmentAuditAdapter, "log_delete", lambda *a, **k: audit_calls.append((a, k)))
        with pytest.raises(AppValidationError) as exc_info:
            DepartmentService.delete_department(department)
        assert exc_info.value.error_code == "DEPT_HAS_EMPLOYEES"
        assert Department.objects.filter(department_code=department.department_code).count() == 1
        assert Department.all_objects.get(department_code=department.department_code).is_deleted is False
        assert audit_calls == []

    def test_delete_with_children_rejected(self, department, child_department, monkeypatch):
        """有子部门 → HAS_CHILD_DEPARTMENTS,部门未删、审计不触发。"""
        audit_calls = []
        monkeypatch.setattr(DepartmentAuditAdapter, "log_delete", lambda *a, **k: audit_calls.append((a, k)))
        with pytest.raises(AppValidationError) as exc_info:
            DepartmentService.delete_department(department)
        assert exc_info.value.error_code == "HAS_CHILD_DEPARTMENTS"
        assert Department.objects.filter(department_code=department.department_code).count() == 1
        assert Department.all_objects.get(department_code=department.department_code).is_deleted is False
        assert audit_calls == []

    def test_delete_soft_deleted_raises_not_found_no_duplicate_audit(self, leaf_dept, monkeypatch):
        """已软删 → NOT_FOUND,不重复审计(锁内幂等保护)。"""
        audit_calls = []
        monkeypatch.setattr(DepartmentAuditAdapter, "log_delete", lambda *a, **k: audit_calls.append((a, k)))
        DepartmentService.delete_department(leaf_dept)
        assert len(audit_calls) == 1
        with pytest.raises(AppValidationError) as exc_info:
            DepartmentService.delete_department(leaf_dept)
        assert exc_info.value.error_code == "NOT_FOUND"
        assert len(audit_calls) == 1

    def test_delete_leaf_success_soft_delete_and_audit_once(self, leaf_dept, monkeypatch):
        """叶子删除成功 → 软删生效 + log_delete 恰好一次 + operator 位置透传。"""
        audit_calls = []
        monkeypatch.setattr(DepartmentAuditAdapter, "log_delete", lambda *a, **k: audit_calls.append((a, k)))
        DepartmentService.delete_department(leaf_dept, operator_jobcode="TD_OP1", operator_name="操作员甲")
        assert Department.objects.filter(department_code="TD_LEAF").count() == 0
        assert Department.all_objects.get(department_code="TD_LEAF").is_deleted is True
        assert len(audit_calls) == 1
        assert audit_calls[0][0] == ("TD_LEAF", "TD叶部门", "TD_OP1", "操作员甲")


@pytest.mark.django_db
class TestDeleteDepartmentCacheInvalidation:
    """B1a 缓存端到端锚:delete_department → save 钩子 → descendants 缓存键被清。"""

    def test_delete_child_invalidates_self_and_parent_cache(self, department, child_department):
        """删子部门 → 子自身键 + 父键同清(save 钩子链路端到端直证)。

        批次4/发现6: delete_department 内 save() 缓存失效改 on_commit,
        单层 capture 同时覆盖 save 缓存回调与审计回调(勿套双层)。
        """
        parent_key = descendants_cache_key(department.recordcode)
        child_key = descendants_cache_key(child_department.recordcode)
        cache.set(parent_key, ["STALE_PARENT"], 300)
        cache.set(child_key, ["STALE_CHILD"], 300)
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            DepartmentService.delete_department(child_department)
        assert cache.get(parent_key) is None
        assert cache.get(child_key) is None


@pytest.mark.django_db
class TestDeleteDepartmentAuditWrite:
    """B2 审计落库(captureOnCommitCallbacks 嵌套纪律,先例 test_audit_write_failure.py:57-65)。"""

    def test_delete_writes_audit_log_with_operator(self, leaf_dept):
        """叶子删除成功 → AuditLog 恰一条 delete + operator/before_data 字段正确。"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            DepartmentService.delete_department(leaf_dept, operator_jobcode="TD_OP2", operator_name="操作员乙")
        logs = AuditLog.objects.filter(
            app_label="department", operation_type="delete", record_code=leaf_dept.department_code
        )
        assert logs.count() == 1
        log = logs.order_by("-id").first()
        assert log.operator_jobcode == "TD_OP2"
        assert log.operator_name == "操作员乙"
        assert log.before_data == {"department_code": "TD_LEAF", "department_name": "TD叶部门"}

    def test_audit_write_failure_counted_not_raised(self, leaf_dept):
        """审计写失败 → 仅计数(generic_audit_log +1,dispatch 不双计)不上抛,部门仍已删。"""
        before = _metric_value("generic_audit_log") or 0
        before_dispatch = _metric_value("generic_audit_dispatch") or 0
        with pytest.MonkeyPatch.context() as mp:

            def broken_create(*args: object, **kwargs: object):
                raise RuntimeError("audit db down")

            # monkeypatch 必须包住 captureOnCommitCallbacks:回调仅在 capture 退出时执行,
            # patch 作用域先退出则回调执行时已恢复原实现(假绿,先例注释直证)
            mp.setattr(AuditLog.objects, "create", broken_create)
            with DjangoTestCase.captureOnCommitCallbacks(execute=True):
                DepartmentService.delete_department(leaf_dept, operator_jobcode="TD_OP3")
        assert Department.all_objects.get(department_code="TD_LEAF").is_deleted is True
        assert (_metric_value("generic_audit_log") or 0) == before + 1
        assert (_metric_value("generic_audit_dispatch") or 0) == before_dispatch


@pytest.mark.django_db
class TestDepartmentDeleteApi:
    """B3 API 层契约(400+error_code / 200 信封 / 403 / 404 / 接线锚 / 批量+operator)。"""

    def test_api_delete_with_employee_rejected(self, sys_admin, department, test_employee):
        """有员工 → 400 + data.error_code,部门仍可见。"""
        client, _user = sys_admin
        resp = client.delete(reverse("departments-detail", kwargs={"department_code": department.department_code}))
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == 400
        assert body["data"]["error_code"] == "DEPT_HAS_EMPLOYEES"
        assert Department.objects.filter(department_code=department.department_code).count() == 1

    def test_api_delete_with_children_rejected(self, sys_admin, department, child_department):
        """有子部门 → 400 + HAS_CHILD_DEPARTMENTS,部门仍可见。"""
        client, _user = sys_admin
        resp = client.delete(reverse("departments-detail", kwargs={"department_code": department.department_code}))
        assert resp.status_code == 400
        body = resp.json()
        assert body["data"]["error_code"] == "HAS_CHILD_DEPARTMENTS"
        assert Department.objects.filter(department_code=department.department_code).count() == 1

    def test_api_delete_leaf_success_envelope_and_audit(self, sys_admin, leaf_dept):
        """叶子成功 → 200 code=0'删除成功' + 软删 + AuditLog 一条 + operator=resolve_operator 动态值。"""
        client, user = sys_admin
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.delete(reverse("departments-detail", kwargs={"department_code": leaf_dept.department_code}))
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 0
        assert body["message"] == "删除成功"
        assert Department.objects.filter(department_code="TD_LEAF").count() == 0
        assert Department.all_objects.get(department_code="TD_LEAF").is_deleted is True
        log = (
            AuditLog.objects.filter(app_label="department", operation_type="delete", record_code="TD_LEAF")
            .order_by("-id")
            .first()
        )
        assert log is not None
        expected = resolve_operator(user)
        assert log.operator_jobcode == expected[0]
        assert log.operator_name == expected[1]

    def test_api_delete_regular_user_403(self, regular_user, leaf_dept):
        """普通用户 → 403(IsSystemAdmin 门禁),部门未删。"""
        client, _user = regular_user
        resp = client.delete(reverse("departments-detail", kwargs={"department_code": leaf_dept.department_code}))
        assert resp.status_code == 403
        assert Department.objects.filter(department_code="TD_LEAF").count() == 1

    def test_api_delete_nonexistent_404(self, sys_admin):
        """不存在 code → 404(get_object 常规走查不到路径)。"""
        client, _user = sys_admin
        resp = client.delete(reverse("departments-detail", kwargs={"department_code": "TD_NO_SUCH"}))
        assert resp.status_code == 404

    def test_api_single_delete_wired_to_service(self, sys_admin, leaf_dept, monkeypatch):
        """接线回归锚:单条 DELETE 恰调用一次 DepartmentService.delete_department(防回潮裸 perform_destroy)。"""
        client, _user = sys_admin
        calls = []
        original = DepartmentService.delete_department

        def spy(dept, **kwargs):
            calls.append((dept.department_code, kwargs))
            return original(dept, **kwargs)

        monkeypatch.setattr(DepartmentService, "delete_department", spy)
        resp = client.delete(reverse("departments-detail", kwargs={"department_code": leaf_dept.department_code}))
        assert resp.status_code == 200
        assert len(calls) == 1
        assert calls[0][0] == "TD_LEAF"
        assert calls[0][1]["operator_jobcode"]
        assert calls[0][1]["operator_name"]

    def test_api_batch_delete_success_with_operator(self, sys_admin, leaf_dept):
        """批量删除成功 → 响应契约不变 + AuditLog operator 透传(防 passes_operator 回潮)。"""
        client, user = sys_admin
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.post(reverse("departments-batch-delete"), {"ids": [leaf_dept.department_code]}, format="json")
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 0
        assert body["data"]["success_count"] == 1
        assert body["data"]["fail_count"] == 0
        assert body["data"]["success_ids"] == ["TD_LEAF"]
        expected = resolve_operator(user)
        log = (
            AuditLog.objects.filter(app_label="department", operation_type="delete", record_code="TD_LEAF")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.operator_jobcode == expected[0]
        assert log.operator_name == expected[1]


@pytest.mark.django_db
@requires_row_lock
class TestDeleteDepartmentLockSqlShape:
    """B4 锁 SQL 形态(C 组范式,test_asset_contract_race.py:205-216 同构)。"""

    def test_delete_department_strong_lock_shape(self, leaf_dept):
        """delete_department 发出 FOR UPDATE 强锁(不含 NO KEY)。"""
        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            DepartmentService.delete_department(leaf_dept)
        lock_sql = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
        assert lock_sql, "delete_department 未发出 FOR UPDATE 强锁"
        assert all("NO KEY" not in sql for sql in lock_sql)


@pytest.mark.django_db
class TestDeleteDepartmentResidualRace:
    """B4 残余竞态特征化 — 断言修复后期望行为(当前 DID NOT RAISE → XFAIL 绿)。

    确定性单线程交错构造(无 sleep/线程 — 模拟逻辑交错,无锁等待抖动):
    ① 序列化器校验在部门存活时通过(race_serializer 夹具,失败报 ERROR 防假绿)
    ② delete_department 软删提交
    ③ 期望:create_employee 被写侧守卫拒绝;现状:FK INSERT 放行
       (软删行物理仍在,FK 只查行存在)→ 断言失败 → XFAIL。
    BF-216 落地后 XPASS → strict 翻红 → 强制摘标记并同步账本。
    错误码口径随 BF-216 拍板(BF-210 修复⑤ CONTRACT_NOT_FOUND 写侧守卫同型,暂定 DEPARTMENT_NOT_FOUND)。
    """

    def test_attach_employee_after_delete_commit_rejected(self, race_serializer, leaf_dept):
        """先删后挂:删除方先提交 → 挂接方应被拒绝(BF-216 修复后期望)。"""
        DepartmentService.delete_department(leaf_dept)
        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.create_employee(race_serializer.validated_data)
        assert exc_info.value.error_code == "DEPARTMENT_NOT_FOUND"


@pytest.mark.django_db
@requires_row_lock
class TestDepartmentCreateGuardLockSqlShape:
    """【BF-216】写侧守卫弱锁 SQL 形态(C 组范式,test_asset_contract_race.py:205-227 同构)。

    守卫弱锁须发 FOR NO KEY UPDATE(PG);锁键 recordcode;锁内复检 is_deleted=False。
    """

    def test_create_employee_guard_weak_lock_shape(self, leaf_dept):
        """create_employee 挂部门守卫发 FOR NO KEY UPDATE 弱锁(C 组范式)。"""
        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            EmployeeService.create_employee(
                {
                    "employee_jobcode": "TD_LOCK1",
                    "employee_name": "锁形态员工",
                    "employee_phone": _next_phone(),
                    "employee_location": "TD锁形态位置",
                    "employee_department": leaf_dept,
                }
            )
        weak_sql = [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        assert weak_sql, "create_employee 守卫未发出 FOR NO KEY UPDATE 弱锁"

    def test_create_department_parent_relock_weak_lock_shape(self, leaf_dept):
        """create_department 父级重锁发 FOR NO KEY UPDATE 弱锁(C 组范式)。"""
        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            DepartmentService.create_department(
                {
                    "department_code": "TD_CHILD1",
                    "department_name": "TD子部门",
                    "department_information": "TD信息员",
                    "parent": leaf_dept,
                }
            )
        weak_sql = [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        assert weak_sql, "create_department 父级重锁未发出 FOR NO KEY UPDATE 弱锁"


@pytest.mark.django_db(transaction=True)
@requires_row_lock
class TestDepartmentCreateRace:
    """【BF-216】写侧守卫真并发(B 组范式,test_asset_contract_race.py:121-202 同构)。

    确定性握手——持锁方先行,另一方确实撞锁;夹具行随 transaction=True 已提交、跨线程连接可见。
    仅 create 两条(员工挂接 / 子部门挂接);update 侧本批未修(转 BF-222),加入必红。
    """

    def test_delete_then_attach_employee_rejected(self, leaf_dept):
        """先删后挂:删除方持强锁先提交 → 挂接方 DEPARTMENT_NOT_FOUND、零员工。"""
        code = leaf_dept.department_code
        errors: list[str] = []
        results: list[str] = []
        ev_locked = threading.Event()
        hold = threading.Event()
        payload = {
            "employee_jobcode": "TD_race_attach",
            "employee_name": "竞态挂接员工",
            "employee_phone": _next_phone(),
            "employee_location": "TD竞态位置",
            "employee_department": leaf_dept,
        }

        def deleter_work() -> None:
            with transaction.atomic():
                DepartmentSelector.lock_row_for_delete(code)  # 持强锁,制造确定性竞态窗口
                ev_locked.set()
                hold.wait(timeout=5)
                leaf_dept.delete()  # 软删提交(行锁内)
                results.append("ok")

        def creator_work() -> None:
            ev_locked.wait(timeout=5)
            time.sleep(0.3)  # 等删除方持锁后才发起,保证确实撞锁
            try:
                EmployeeService.create_employee(dict(payload))
                results.append("ok")
            except AppValidationError as exc:
                results.append(exc.error_code or "")

        t_deleter = run_in_thread(deleter_work, errors)
        assert ev_locked.wait(timeout=5), "删除方未能取得部门行锁"
        t_creator = run_in_thread(creator_work, errors)
        time.sleep(0.5)  # 等挂接方阻塞于行锁
        hold.set()
        t_deleter.join(timeout=30)
        t_creator.join(timeout=30)

        assert errors == []
        assert sorted(results) == ["DEPARTMENT_NOT_FOUND", "ok"]
        assert Employee.objects.filter(employee_jobcode="TD_race_attach").count() == 0

    def test_delete_then_create_child_department_rejected(self, leaf_dept):
        """先删后建子:删除方持强锁先提交 → 建子方 DEPARTMENT_NOT_FOUND、零子部门。"""
        code = leaf_dept.department_code
        errors: list[str] = []
        results: list[str] = []
        ev_locked = threading.Event()
        hold = threading.Event()
        child_payload = {
            "department_code": "TD_race_child",
            "department_name": "竞态子部门",
            "department_information": "TD信息员",
            "parent": leaf_dept,
        }

        def deleter_work() -> None:
            with transaction.atomic():
                DepartmentSelector.lock_row_for_delete(code)  # 持强锁,制造确定性竞态窗口
                ev_locked.set()
                hold.wait(timeout=5)
                leaf_dept.delete()  # 软删提交(行锁内)
                results.append("ok")

        def creator_work() -> None:
            ev_locked.wait(timeout=5)
            time.sleep(0.3)  # 等删除方持锁后才发起,保证确实撞锁
            try:
                DepartmentService.create_department(dict(child_payload))
                results.append("ok")
            except AppValidationError as exc:
                results.append(exc.error_code or "")

        t_deleter = run_in_thread(deleter_work, errors)
        assert ev_locked.wait(timeout=5), "删除方未能取得部门行锁"
        t_creator = run_in_thread(creator_work, errors)
        time.sleep(0.5)  # 等建子方阻塞于行锁
        hold.set()
        t_deleter.join(timeout=30)
        t_creator.join(timeout=30)

        assert errors == []
        assert sorted(results) == ["DEPARTMENT_NOT_FOUND", "ok"]
        assert Department.objects.filter(department_code="TD_race_child").count() == 0

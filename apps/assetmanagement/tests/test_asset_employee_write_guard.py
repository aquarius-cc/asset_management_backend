"""G2 写侧竞态收口(BF-223/3-4 尾项)——批次① 证伪闸口

范围(本文件当前仅覆盖批次①,后续批次按序追加):
- 写面 6(recycle_asset_service.py:411/414 cancel_recycle 回填 applicant/manager)
  降级清空语义:员工在回收记录存续期间被软删 → 取消回收仍须成功且 FK 清空
- 写面 7(out_asset_service.py:386-388 cancel_outasset 快照回填)
  同型降级语义,但**禁顺序预删冒充**: _resolve_snapshot_employee 经
  EmployeeSelector.get_employee_by_jobcode(默认管理器排软删)对已软删员工返 None,
  restore 仍为 True → setattr(..., None) 已清空 → 顺序版断言修复前即绿(假通过)。
  故须 mock resolver 返回已解析实例后再软删,才能真实走到"挂接孤儿"分支。

判据(冻结版口径,红不出来即停):
- 写面 6: 顺序构造即可,断言 FK is None 必红(修复前 :411 直取 FK 实例挂孤儿)
- 写面 7: 必须 mock resolver 后再软删,断言 FK is None 必红
"""

from unittest import mock

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from apps.assetmanagement.models import Asset, OutAsset, RecycleAsset
from apps.assetmanagement.services import OutAssetService, RecycleAssetService
from apps.assetmanagement.services.asset_service import AssetService
from apps.assetmanagement.tests.factories import AssetFactory, AssetTypeFactory, StorageFactory
from apps.usermanagement.tests.factories import EmployeeFactory
from core.exceptions import AppValidationError, NotFoundError


# SQLite 不支持 select_for_update 行级锁,锁形态用例守卫(本地实测 DB 为 PostgreSQL,照常执行)
requires_row_lock = pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="SQLite 不支持 select_for_update 行级锁,跳过锁形态用例(CI 为 Postgres)",
)


def _make_outasset(asset, applicant, manager, *, with_snapshot: bool):
    """造带人员 FK 的出库记录。

    with_snapshot=True 时写入 original_applicant/original_manager(jobcode 形态),
    供 cancel_outasset 的 _resolve_snapshot_employee 解析;否则出库单无快照,
    _restore_asset_fields 的循环走 fallback 分支同样取不到人。
    """
    asset.asset_applicant_recordcode = applicant
    asset.asset_manager_recordcode = manager
    asset.asset_current_status = Asset.AssetStatus.IN_USE
    asset.save(update_fields=["asset_applicant_recordcode", "asset_manager_recordcode", "asset_current_status"])

    snapshot = {}
    if with_snapshot:
        snapshot["original_applicant"] = {"jobcode": applicant.employee_jobcode, "name": applicant.employee_name}
        snapshot["original_manager"] = {"jobcode": manager.employee_jobcode, "name": manager.employee_name}
    return OutAsset.objects.create(asset_recordcode=asset, outasset_date="2024-01-01", outasset_snapshot=snapshot)


def _soft_delete(employee):
    """软删员工(只改 is_deleted,物理行保留 → FK 仍可解析到实例)"""
    employee.is_deleted = True
    employee.save(update_fields=["is_deleted"])


@pytest.mark.django_db
class TestDegradeOnSoftDeletedEmployee:
    """批次① 证伪闸口: 写面 6/7 降级清空语义"""

    def test_cancel_recycle_with_soft_deleted_applicant_degrades_to_clear(
        self, asset, storage, asset_type, department, full_scope_user
    ):
        """写面 6(顺序构造,判据:必红)——回收后员工软删,取消回收须成功且 FK 清空

        造数必须走 OutAssetService.create_outasset 真实路径: 只有它写
        outasset_applicant_recordcode/manager_recordcode(:75-76) 与 outasset_snapshot(:79)。
        裸 OutAsset.objects.create(conftest 的 outasset 夹具形态)不写人员 FK,
        回填源恒 None → :410 真值守卫为假 → 回填分支不执行 → 判据假绿。
        View.create 直传 serializer.validated_data(out_asset_view.py:230-234),
        绕过 serializer.create 的 pop(:126-128),故生产路径确实带人员字段。
        """
        # 独立员工: 出库人须在回收后仍可软删且不被 asset fixture 的 entry_person 引用干扰
        applicant = EmployeeFactory(employee_jobcode="W6-APL", employee_name="申请人己", employee_department=department)
        manager = EmployeeFactory(employee_jobcode="W6-MGR", employee_name="保管人庚", employee_department=department)
        # 回收操作人须保持活跃: 它写 RecycleAsset.operator_employee,非回填源,不参与降级断言
        operator = EmployeeFactory(
            employee_jobcode="W6-OPR", employee_name="回收操作人", employee_department=department
        )

        outasset = OutAssetService.create_outasset(
            {
                "asset_recordcode": asset,
                "outasset_applicant": applicant,
                "outasset_manager": manager,
                "outasset_using_location": "测试地点",
                "outasset_date": "2024-01-01",
                "outasset_type": "borrow",
            },
            user=full_scope_user,
        )
        assert outasset.outasset_applicant_recordcode_id, "前置: 出库应写入 OutAsset 人员 FK(否则判据假绿)"

        RecycleAssetService.create_recycle_asset(
            {
                "outasset_recordcode": outasset,
                "recycle_asset_storage": storage,
                "recycle_asset_date": "2024-07-01",
                "recycle_asset_number": 1,
            },
            operator_jobcode=operator.employee_jobcode,
            user=full_scope_user,
        )
        # 软删对象须是回填源本人(outasset.outasset_applicant/manager_recordcode),
        # 而非 operator/夹具员工——否则 :410 真值守卫虽真但回填的仍是活员工 → 断言假绿
        _soft_delete(applicant)
        _soft_delete(manager)

        # 取回收记录并取消回收
        recycle = RecycleAsset.objects.filter(outasset_recordcode=outasset, is_deleted=False).first()
        assert recycle is not None, "前置: 回收记录应已创建"

        result = RecycleAssetService.batch_delete_recycle_asset([recycle.recordcode], user=full_scope_user)

        assert result["success_count"] == 1, f"取消回收应成功(降级清空),实际 fail_items={result['fail_items']}"
        asset.refresh_from_db()
        assert asset.asset_applicant_recordcode is None, "申请人工号应降级清空(非挂软删孤儿)"
        assert asset.asset_manager_recordcode is None, "保管人工号应降级清空(非挂软删孤儿)"

    def test_cancel_outasset_with_soft_deleted_applicant_degrades_to_clear(
        self, asset, storage, asset_type, employee, full_scope_user
    ):
        """写面 7(mock resolver 后再软删,判据:必红;顺序预删版必绿不得用作判据)"""
        outasset = _make_outasset(asset, employee, employee, with_snapshot=True)

        # 关键: resolver 返回已解析实例(此刻员工活跃)后立刻软删,
        # 调用方 setattr 仍持该已解析实例 → 修复前会挂上软删孤儿。
        # 顺序预删版走不到此分支(resolver 直接返 None → 已清空 → 断言假绿),故不得用作判据。
        original_resolve = OutAssetService._resolve_snapshot_employee
        resolved_holder: dict = {}
        soft_deleted = {"flag": False}

        def resolve_then_soft_delete(snapshot, original_key, fallback_key):
            ok, value = original_resolve(snapshot, original_key, fallback_key)
            resolved_holder[original_key] = value
            # 首次解析到活实例后立即软删,模拟"解析后、赋值前"的并发软删
            if value is not None and not soft_deleted["flag"]:
                soft_deleted["flag"] = True
                _soft_delete(employee)
            return ok, value

        with mock.patch.object(OutAssetService, "_resolve_snapshot_employee", side_effect=resolve_then_soft_delete):
            result = OutAssetService.batch_delete_outasset([outasset.recordcode], user=full_scope_user)

        assert resolved_holder, "前置: resolver 应被调用"
        assert any(v is not None for v in resolved_holder.values()), "前置: 首次解析应拿到活实例(否则测的是顺序版)"
        assert result["success_count"] == 1, f"取消出库应成功(降级清空),实际 fail_items={result['fail_items']}"
        asset.refresh_from_db()
        assert asset.asset_applicant_recordcode is None, "申请人工号应降级清空(非挂软删孤儿)"
        assert asset.asset_manager_recordcode is None, "保管人工号应降级清空(非挂软删孤儿)"


# ==================== 批次② 拒绝分支(写面 1/2/4/5 走 400,写面 3 走 404) ====================

_FK_KEYS = ("asset_entry_person_recordcode", "asset_applicant_recordcode", "asset_manager_recordcode")


def _asset_payload(storage, asset_type, name: str, **overrides):
    data: dict = {
        "asset_name": name,
        "asset_purchase_price": 100.00,
        "asset_purchase_date": "2024-01-01",
        "asset_entry_date": "2024-01-01",
        "asset_storage_recordcode": storage,
        "asset_type_recordcode": asset_type,
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
class TestEmployeeWriteGuardReject:
    """批次② 挂接语义拒绝: 软删员工挂接被拒 + 零写入(修复前全红)"""

    @pytest.mark.parametrize("fk_key", _FK_KEYS)
    def test_create_asset_soft_deleted_employee_rejected(
        self, storage, asset_type, department, full_scope_user, fk_key
    ):
        """写面 1: create_asset 三 FK 各自挂已软删员工 → EMPLOYEE_NOT_FOUND + 零资产"""
        victim = EmployeeFactory(
            employee_jobcode=f"R1-{fk_key[:4]}", employee_name="被删者", employee_department=department
        )
        _soft_delete(victim)
        payload = _asset_payload(storage, asset_type, "挂已删员工", **{fk_key: victim})

        with pytest.raises(AppValidationError) as exc_info:
            AssetService.create_asset(payload, user=full_scope_user)

        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        assert Asset.objects.count() == 0, "拒绝须零写入"

    @pytest.mark.parametrize("fk_key", _FK_KEYS)
    def test_update_asset_soft_deleted_employee_rejected(self, asset, department, full_scope_user, fk_key):
        """写面 2: update_asset 三 FK 各自改挂已软删员工 → EMPLOYEE_NOT_FOUND + 资产零变更"""
        victim = EmployeeFactory(
            employee_jobcode=f"R2-{fk_key[:4]}", employee_name="被删者2", employee_department=department
        )
        _soft_delete(victim)
        original = getattr(asset, fk_key)

        with pytest.raises(AppValidationError) as exc_info:
            AssetService.update_asset(
                asset.asset_code, {fk_key: victim, "version": asset.version}, user=full_scope_user
            )

        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        asset.refresh_from_db()
        assert getattr(asset, fk_key) == original, "拒绝须资产零变更"

    def test_change_outasset_employee_soft_deleted_rejected_404(self, asset, department, full_scope_user):
        """写面 3: change_outasset_employee 挂已软删员工 → 404(逐字文案,BF-012 拍板口径)"""
        victim = EmployeeFactory(employee_jobcode="R3-APL", employee_name="被删者3", employee_department=department)
        active = EmployeeFactory(employee_jobcode="R3-MGR", employee_name="活保管人", employee_department=department)
        _soft_delete(victim)

        with pytest.raises(NotFoundError) as exc_info:
            AssetService.change_outasset_employee(
                asset.asset_code,
                applicant_jobcode=victim.employee_jobcode,
                manager_jobcode=active.employee_jobcode,
                user=full_scope_user,
            )

        assert str(exc_info.value.detail) == f"员工 {victim.employee_jobcode} 不存在", "404 文案须逐字"
        asset.refresh_from_db()
        assert asset.asset_manager_recordcode != active, "拒绝须资产零变更"

    def test_build_asset_people_update_soft_deleted_rejected_zero_rows(
        self, asset, storage, asset_type, department, full_scope_user
    ):
        """写面 4: 出库挂已软删员工 → EMPLOYEE_NOT_FOUND 且 OutAsset 行数为 0(附属行一并回滚)"""
        victim = EmployeeFactory(employee_jobcode="R4-APL", employee_name="被删者4", employee_department=department)
        _soft_delete(victim)
        asset.asset_current_status = Asset.AssetStatus.IN_STORE
        asset.save(update_fields=["asset_current_status"])

        with pytest.raises(AppValidationError) as exc_info:
            OutAssetService.create_outasset(
                {
                    "asset_recordcode": asset,
                    "outasset_applicant": victim,
                    "outasset_date": "2024-01-01",
                    "outasset_type": "borrow",
                },
                user=full_scope_user,
            )

        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        assert OutAsset.objects.count() == 0, "拒绝须回滚附属 OutAsset 行"

    def test_do_recycle_asset_update_soft_deleted_rejected_zero_rows(self, department, full_scope_user):
        """写面 5: 回收挂已软删操作人 → EMPLOYEE_NOT_FOUND 且 RecycleAsset 行数为 0

        须传**已解析 Employee 实例**: 字符串 jobcode 经 _normalize_recycle_refs →
        get_employee_by_jobcode(默认管理器排软删)提前返 None → 守卫块不执行 → 测不到拒绝分支。
        """
        storage = StorageFactory(storage_code="R5-S", storage_name="R5仓", storage_address="地")
        asset_type = AssetTypeFactory(type_code="R5-T", type_name="R5型")
        owner = EmployeeFactory(employee_jobcode="R5-OWN", employee_name="R5归属人", employee_department=department)
        victim = EmployeeFactory(employee_jobcode="R5-VIC", employee_name="被删者5", employee_department=department)

        out_asset = AssetFactory(
            asset_code="R5-A",
            asset_name="R5资产",
            asset_purchase_price=100.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-01",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_entry_person_recordcode=owner,
            asset_current_status=Asset.AssetStatus.IN_STORE,
        )
        outasset = OutAssetService.create_outasset(
            {
                "asset_recordcode": out_asset,
                "outasset_applicant": owner,
                "outasset_date": "2024-01-01",
                "outasset_type": "borrow",
            },
            user=full_scope_user,
        )
        _soft_delete(victim)

        with pytest.raises(AppValidationError) as exc_info:
            RecycleAssetService.create_recycle_asset(
                {
                    "outasset_recordcode": outasset,
                    # 传实例绕过 _normalize_recycle_refs 的 jobcode 解析(否则提前返 None)
                    "recycle_asset_recycle_person_jobcode": victim,
                    "recycle_asset_date": "2024-07-01",
                    "recycle_asset_number": 1,
                },
                operator_jobcode=owner.employee_jobcode,
                user=full_scope_user,
            )

        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        assert RecycleAsset.objects.count() == 0, "拒绝须回滚附属 RecycleAsset 行"


@pytest.mark.django_db
class TestEmployeeWriteGuardNullFkPassThrough:
    """批次③ 空 FK 放行防回归: 合法空 FK 不得被误判为软删拒绝(修复前后均应绿)"""

    @pytest.mark.parametrize("fk_key", _FK_KEYS)
    def test_create_asset_null_fk_passes(self, storage, asset_type, full_scope_user, fk_key):
        """写面 1: 三 FK 显式传 None → 成功落库、FK 为空、零异常"""
        payload = _asset_payload(storage, asset_type, "空FK资产", **{fk_key: None})

        created = AssetService.create_asset(payload, user=full_scope_user)

        assert len(created) == 1
        created[0].refresh_from_db()
        assert getattr(created[0], fk_key) is None

    @pytest.mark.parametrize("fk_key", _FK_KEYS)
    def test_update_asset_null_fk_passes(self, asset, full_scope_user, fk_key):
        """写面 2: 三 FK 显式传 None → 成功且该 FK 清空"""
        updated = AssetService.update_asset(
            asset.asset_code, {fk_key: None, "version": asset.version}, user=full_scope_user
        )

        updated.refresh_from_db()
        assert getattr(updated, fk_key) is None


@pytest.mark.django_db
class TestEmployeeWriteGuardNonPersonFieldNoLock:
    """批次⑤ 防回归: 只改非人员字段不得触发员工锁查询(修复前后均应绿)"""

    def test_update_non_person_field_does_not_touch_guard(self, asset, full_scope_user, monkeypatch):
        """update_asset 仅改 asset_name → 员工守卫零调用"""
        calls: list = []
        monkeypatch.setattr(
            "apps.assetmanagement.services.employee_fk_guard.lock_employees_for_attach",
            lambda emps: calls.append(emps),
            raising=False,
        )

        AssetService.update_asset(
            asset.asset_code, {"asset_name": "仅改名", "version": asset.version}, user=full_scope_user
        )

        assert calls == [], "非人员字段更新不得触发员工锁查询"


# ==================== 批次④ 残余竞态 strict-xfail(修复后 XPASS 翻红 → 摘标记) ====================


@pytest.fixture
def race_employee_payload(department):
    """员工存活时的写侧入参(失败报 ERROR 而非被 XFAIL 吞,防假绿)。

    对齐 test_department_delete.py:126-130 的 race_serializer 范式。
    """
    return EmployeeFactory(employee_jobcode="W-RACE1", employee_name="竞态员工", employee_department=department)


@pytest.mark.django_db
class TestEmployeeWriteGuardResidualRace:
    """残余竞态特征化 — 断言修复后期望行为(当前挂接放行 → XFAIL 绿)。

    确定性单线程交错(无线程/ sleep — 模拟逻辑交错,无锁等待抖动):
    ① 员工存活(race_employee_payload)
    ② 员工软删提交
    ③ 期望: create_asset 被写侧守卫拒绝;现状: FK INSERT 放行
       (软删行物理仍在,DB FK 只验行存在)→ 断言失败 → XFAIL。
    G2 落地后 XPASS → strict 翻红 → 强制摘标记并同步账本。
    """

    def test_attach_employee_after_delete_commit_rejected(
        self, storage, asset_type, race_employee_payload, full_scope_user
    ):
        """先删后挂: 软删先提交 → 挂接方应被拒绝(G2 修复后期望)。"""
        _soft_delete(race_employee_payload)
        payload = _asset_payload(storage, asset_type, "先删后挂", asset_applicant_recordcode=race_employee_payload)

        with pytest.raises(AppValidationError) as exc_info:
            AssetService.create_asset(payload, user=full_scope_user)

        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"


# ==================== 批次⑤ 锁序 / 锁形态 / 去重(requires_row_lock PG-only) ====================


@pytest.mark.django_db
@requires_row_lock
class TestEmployeeLockOrderAndShape:
    """锁序按 recordcode 升序 + 员工弱锁 FOR NO KEY UPDATE / 删除侧 FOR UPDATE"""

    def test_lock_order_follows_recordcode_ascending_regardless_of_field_order(self, department, full_scope_user):
        """交换 applicant/manager 员工身份仍按 recordcode 升序加锁(防互换字段交叉死锁)"""
        from apps.usermanagement.selector_locks import lock_employees_for_attach

        first = EmployeeFactory(employee_jobcode="W-ORD-A", employee_name="序首", employee_department=department)
        second = EmployeeFactory(employee_jobcode="W-ORD-B", employee_name="序尾", employee_department=department)

        # 入参顺序刻意与 recordcode 升序相反: 第二次造的员工 recordcode 更大
        ordered_a = lock_employees_for_attach([second, first])
        ordered_b = lock_employees_for_attach([first, second])

        assert list(ordered_a) == list(ordered_b), "锁序须与入参字段顺序无关(仅由 recordcode 决定)"
        assert list(ordered_a) == sorted([first.recordcode, second.recordcode]), "锁序须为 recordcode 升序"

    def test_duplicate_employee_locked_once(self, department):
        """同一员工同时占 applicant/manager → 按 recordcode 去重只锁一次"""
        from apps.usermanagement.selector_locks import lock_employees_for_attach

        same = EmployeeFactory(employee_jobcode="W-DUP", employee_name="同人双岗", employee_department=department)

        result = lock_employees_for_attach([same, same])

        assert list(result) == [same.recordcode], "同一员工须去重只锁一次"

    def test_all_none_short_circuits(self):
        """全 None 入参 → 空映射短路,不发锁查询"""
        from apps.usermanagement.selector_locks import lock_employees_for_attach

        with CaptureQueriesContext(connection) as ctx:
            result = lock_employees_for_attach([None, None])

        assert result == {}
        assert not [q for q in ctx.captured_queries if "FOR " in q["sql"].upper()], "全 None 不得发锁查询"

    def test_write_guard_weak_lock_shape(self, asset, department, full_scope_user):
        """写侧守卫弱锁: FOR NO KEY UPDATE(对齐 TestContractLockSqlShape:218-227 范式)"""
        victim = EmployeeFactory(employee_jobcode="W-SHAP", employee_name="形态员工", employee_department=department)

        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            AssetService.update_asset(
                asset.asset_code,
                {"asset_applicant_recordcode": victim, "version": asset.version},
                user=full_scope_user,
            )

        weak_sql = [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        assert weak_sql, "写侧守卫未发出 FOR NO KEY UPDATE 弱锁"

    def test_delete_side_keeps_strong_lock_shape(self, department):
        """删除侧仍为 FOR UPDATE 强锁(不含 NO KEY) — 两侧锁形态差异是刻意设计"""
        from apps.usermanagement.services.employee_service import EmployeeService

        victim = EmployeeFactory(employee_jobcode="W-DEL", employee_name="待删员工", employee_department=department)

        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            try:
                EmployeeService._lock_employee_for_delete(victim.employee_jobcode)
            except AppValidationError:
                pass

        lock_sql = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
        assert lock_sql, "删除侧未发出 FOR UPDATE"
        assert all("NO KEY" not in sql for sql in lock_sql), "删除侧须保持强锁(与写侧弱锁差异为刻意设计)"

"""生命周期可见性失败关闭测试（B-47 后续·提交 2）

锁定 B-47 留存 6 处收口后的失败关闭语义:

1. 孤儿 FK 受控错误——RepairAsset/BrokenAsset/LostAsset 的 asset_recordcode
   为可空 FK(null=True),为 NULL 时原守卫 `if user is not None and obj.asset_recordcode
   is not None:` 跳过校验,随后审计日志 `obj.asset_recordcode.asset_code` 触发
   AttributeError 500。收口为 _visible_asset_of 后 → ASSET_NOT_FOUND 受控业务错误,
   且记录未删(失败关闭,不删数据)。FoundAsset.asset_recordcode 非可空,None 分支恒不触发。
2. 跨部门用户覆盖 6 处留存路径——D002 regular_user 对 D001 资产一律 ASSET_NOT_VISIBLE。
3. user=None 失败关闭——提交 1 机制层保证,不再静默跳过(不再默认管理员语义)。
4. 签名锁——7 个方法 user 改 kw-only 必填,Signature.bind 不执行函数体锁形态。

可见性失败不落审计:helper 在 delete/save 之前调用,校验不过即抛错,审计日志零写入。
"""

import inspect

import pytest
from django.contrib.auth import get_user_model

from apps.assetmanagement.models import (
    AssetOperationLog,
    BrokenAsset,
    DamagedAsset,
    FoundAsset,
    LostAsset,
    RepairAsset,
)
from apps.assetmanagement.selectors.damaged_asset_selector import DamagedAssetSelector
from apps.assetmanagement.services.asset_lifecycle_mixin import AssetLifecycleMixin
from apps.assetmanagement.services.damaged_asset_service import DamagedAssetService
from apps.usermanagement.models import Department, Employee, EmployeeRole
from core.exceptions import AppValidationError
from core.tests import TEST_PASSWORD


User = get_user_model()


# =====================================================================
# Fixtures(跨部门 D002 用户构造,与 conftest 的 D001 user 夹具隔离)
# =====================================================================


@pytest.fixture
def dept_b(db):
    return Department.objects.create(department_code="DEPT-C2-B", department_name="提交2-B部门")


@pytest.fixture
def cross_dept_user(db, dept_b):
    """D002 regular_user 的 AuthUser(对 D001 资产不可见)"""
    auth_user = User.objects.create_user(auth_username="c2_cross", password=TEST_PASSWORD)
    Employee.objects.create(
        employee_jobcode="c2_cross",
        employee_name="提交2跨部门用户",
        employee_department=dept_b,
        role=EmployeeRole.REGULAR_USER,
        employee_phone="13900000201",
    )
    return auth_user


@pytest.fixture
def completed_repair(db, asset):
    """已完成的维修记录(非 IN_PROGRESS,可删;关联 D001 资产)"""
    return RepairAsset.objects.create(
        asset_recordcode=asset,
        repair_date="2024-06-01",
        repair_reason="主板故障",
        repair_status=RepairAsset.RepairStatus.COMPLETED,
    )


@pytest.fixture
def orphan_repair(db):
    """孤儿维修记录:asset_recordcode 为 NULL(可空 FK),删除时原路径会 500"""
    return RepairAsset.objects.create(
        asset_recordcode=None,
        repair_date="2024-06-01",
        repair_reason="孤儿记录",
        repair_status=RepairAsset.RepairStatus.COMPLETED,
    )


@pytest.fixture
def orphan_broken(db):
    """孤儿损坏记录:asset_recordcode 为 NULL"""
    return BrokenAsset.objects.create(asset_recordcode=None, broken_reason="孤儿损坏")


@pytest.fixture
def orphan_lost(db):
    """孤儿遗失记录:asset_recordcode 为 NULL"""
    return LostAsset.objects.create(asset_recordcode=None, lost_reason="孤儿遗失")


# =====================================================================
# 1. 孤儿 FK 受控错误(500 → ASSET_NOT_FOUND,记录未删)
# =====================================================================


@pytest.mark.django_db
class TestOrphanFkControlledError:
    def test_delete_orphan_repair_raises_asset_not_found(self, orphan_repair, full_scope_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.delete_repair_asset(orphan_repair.recordcode, user=full_scope_user)
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"
        orphan_repair.refresh_from_db()
        assert orphan_repair.is_deleted is False  # 失败关闭:记录未删

    def test_delete_orphan_broken_raises_asset_not_found(self, orphan_broken, full_scope_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.delete_broken_asset(orphan_broken.recordcode, user=full_scope_user)
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"
        orphan_broken.refresh_from_db()
        assert orphan_broken.is_deleted is False

    def test_delete_orphan_lost_raises_asset_not_found(self, orphan_lost, full_scope_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.delete_lost_asset(orphan_lost.recordcode, user=full_scope_user)
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"
        orphan_lost.refresh_from_db()
        assert orphan_lost.is_deleted is False

    def test_orphan_fk_writes_no_audit_log(self, orphan_repair, full_scope_user):
        """可见性失败不落审计:校验不过即抛错,审计日志零写入"""
        log_count_before = AssetOperationLog.objects.count()
        with pytest.raises(AppValidationError):
            AssetLifecycleMixin.delete_repair_asset(orphan_repair.recordcode, user=full_scope_user)
        assert AssetOperationLog.objects.count() == log_count_before

    def test_found_asset_fk_non_nullable_helper_branch_unreachable(self, asset, full_scope_user):
        """FoundAsset.asset_recordcode 非可空——经 find 创建的记录删除走正常路径"""
        AssetLifecycleMixin.mark_asset_lost(asset_code=asset.asset_code, lost_reason="丢失", user=full_scope_user)
        AssetLifecycleMixin.find_and_return_asset(asset_code=asset.asset_code, user=full_scope_user)
        found = FoundAsset.objects.get(asset_recordcode=asset)
        # 非孤儿:正常删除成功(证明 helper 的 None 分支对 FoundAsset 恒不触发)
        result = AssetLifecycleMixin.delete_found_asset(found.recordcode, user=full_scope_user)
        assert result == {"recordcode": found.recordcode, "status": "deleted"}


# =====================================================================
# 2. 跨部门用户覆盖 6 处留存路径(D002 → D001 资产一律 ASSET_NOT_VISIBLE)
# =====================================================================


@pytest.mark.django_db
class TestCrossDeptVisibilityClosure:
    def test_delete_repair_cross_dept_raises(self, completed_repair, cross_dept_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.delete_repair_asset(completed_repair.recordcode, user=cross_dept_user)
        assert exc_info.value.error_code == "ASSET_NOT_VISIBLE"
        completed_repair.refresh_from_db()
        assert completed_repair.is_deleted is False

    def test_delete_broken_cross_dept_raises(self, asset, cross_dept_user, full_scope_user):
        record = AssetLifecycleMixin.mark_asset_broken(
            asset_code=asset.asset_code, broken_reason="摔坏", user=full_scope_user
        )
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.delete_broken_asset(record.recordcode, user=cross_dept_user)
        assert exc_info.value.error_code == "ASSET_NOT_VISIBLE"

    def test_delete_lost_cross_dept_raises(self, asset, cross_dept_user, full_scope_user):
        record = AssetLifecycleMixin.mark_asset_lost(
            asset_code=asset.asset_code, lost_reason="丢失", user=full_scope_user
        )
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.delete_lost_asset(record.recordcode, user=cross_dept_user)
        assert exc_info.value.error_code == "ASSET_NOT_VISIBLE"

    def test_delete_found_cross_dept_raises(self, asset, cross_dept_user, full_scope_user):
        AssetLifecycleMixin.mark_asset_lost(asset_code=asset.asset_code, lost_reason="丢失", user=full_scope_user)
        AssetLifecycleMixin.find_and_return_asset(asset_code=asset.asset_code, user=full_scope_user)
        found = FoundAsset.objects.get(asset_recordcode=asset)
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.delete_found_asset(found.recordcode, user=cross_dept_user)
        assert exc_info.value.error_code == "ASSET_NOT_VISIBLE"

    def test_update_lifecycle_record_cross_dept_raises(self, asset, cross_dept_user, full_scope_user):
        record = AssetLifecycleMixin.mark_asset_broken(
            asset_code=asset.asset_code, broken_reason="摔坏", user=full_scope_user
        )
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.update_lifecycle_record(
                BrokenAsset, record.recordcode, {"broken_description": "越权改"}, "损坏", user=cross_dept_user
            )
        assert exc_info.value.error_code == "ASSET_NOT_VISIBLE"

    def test_cancel_asset_recordcode_cross_dept_raises(self, damaged_asset, cross_dept_user):
        """damaged_selector:57 收口路径:跨部门用户 cancel → DAMAGED_ASSET_NOT_FOUND(不可见≡不存在)"""
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.cancel_asset_recordcode(damaged_asset.recordcode, user=cross_dept_user)
        assert exc_info.value.error_code == "DAMAGED_ASSET_NOT_FOUND"


# =====================================================================
# 3. user=None 失败关闭(提交 1 机制层,不再静默跳过)
# =====================================================================


@pytest.mark.django_db
class TestNoneUserFailClosed:
    def test_delete_repair_none_user_raises_not_visible(self, completed_repair):
        """None 不再被守卫跳过:经 ensure_asset_visible(None) → ASSET_NOT_VISIBLE"""
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.delete_repair_asset(completed_repair.recordcode, user=None)
        assert exc_info.value.error_code == "ASSET_NOT_VISIBLE"
        completed_repair.refresh_from_db()
        assert completed_repair.is_deleted is False

    def test_update_lifecycle_record_none_user_raises_not_visible(self, asset, full_scope_user):
        record = AssetLifecycleMixin.mark_asset_broken(
            asset_code=asset.asset_code, broken_reason="摔坏", user=full_scope_user
        )
        with pytest.raises(AppValidationError) as exc_info:
            AssetLifecycleMixin.update_lifecycle_record(
                BrokenAsset, record.recordcode, {"broken_description": "x"}, "损坏", user=None
            )
        assert exc_info.value.error_code == "ASSET_NOT_VISIBLE"

    def test_cancel_asset_recordcode_none_user_raises_not_found(self, damaged_asset):
        """None 经 get_asset_linked_queryset_for_user(None) → 空集 → DoesNotExist → DAMAGED_ASSET_NOT_FOUND"""
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.cancel_asset_recordcode(damaged_asset.recordcode, user=None)
        assert exc_info.value.error_code == "DAMAGED_ASSET_NOT_FOUND"

    def test_get_asset_recordcode_for_update_none_user_raises_does_not_exist(self, damaged_asset):
        """selector 层:None → 空集 → DoesNotExist(失败关闭非放行)"""
        with pytest.raises(DamagedAsset.DoesNotExist):
            DamagedAssetSelector.get_asset_recordcode_for_update(damaged_asset.recordcode, user=None)


# =====================================================================
# 4. 签名锁(7 个方法 user kw-only 必填,Signature.bind 不执行函数体)
# =====================================================================


class TestUserSignatureKwOnlyRequired:
    """inspect.signature + Signature.bind 锁「必填无默认值」(沿用 test_batch_delete_user_signature_closure.py 做法,
    bind 判定不执行函数体,规避体级 TypeError 伪绿)"""

    @pytest.mark.parametrize(
        ("func", "required_kwargs"),
        [
            (AssetLifecycleMixin.delete_repair_asset, {"recordcode": "R1"}),
            (AssetLifecycleMixin.delete_broken_asset, {"recordcode": "B1"}),
            (AssetLifecycleMixin.delete_lost_asset, {"recordcode": "L1"}),
            (AssetLifecycleMixin.delete_found_asset, {"recordcode": "F1"}),
            (
                AssetLifecycleMixin.update_lifecycle_record,
                {"model": object, "recordcode": "X1", "update_data": {}, "record_label": "x"},
            ),
            (DamagedAssetService.cancel_asset_recordcode, {"asset_recordcode_code": "D1"}),
            (DamagedAssetSelector.get_asset_recordcode_for_update, {"asset_recordcode": "D1"}),
        ],
    )
    def test_user_is_kw_only(self, func, required_kwargs):
        params = inspect.signature(func).parameters
        assert "user" in params, f"{func.__name__} 缺 user 形参"
        assert params["user"].kind is inspect.Parameter.KEYWORD_ONLY, f"{func.__name__}.user 非 kw-only"
        assert params["user"].default is inspect.Parameter.empty, f"{func.__name__}.user 有默认值(可选形态)"

    @pytest.mark.parametrize(
        ("func", "required_kwargs"),
        [
            (AssetLifecycleMixin.delete_repair_asset, {"recordcode": "R1"}),
            (AssetLifecycleMixin.delete_broken_asset, {"recordcode": "B1"}),
            (AssetLifecycleMixin.delete_lost_asset, {"recordcode": "L1"}),
            (AssetLifecycleMixin.delete_found_asset, {"recordcode": "F1"}),
            (
                AssetLifecycleMixin.update_lifecycle_record,
                {"model": object, "recordcode": "X1", "update_data": {}, "record_label": "x"},
            ),
            (DamagedAssetService.cancel_asset_recordcode, {"asset_recordcode_code": "D1"}),
            (DamagedAssetSelector.get_asset_recordcode_for_update, {"asset_recordcode": "D1"}),
        ],
    )
    def test_bind_without_user_raises_type_error(self, func, required_kwargs):
        """缺 user 的 Signature.bind 必 TypeError(忘传即暴露,非静默 None)"""
        with pytest.raises(TypeError):
            inspect.signature(func).bind(**required_kwargs)

    @pytest.mark.parametrize(
        ("func", "required_kwargs"),
        [
            (AssetLifecycleMixin.delete_repair_asset, {"recordcode": "R1"}),
            (AssetLifecycleMixin.delete_broken_asset, {"recordcode": "B1"}),
            (AssetLifecycleMixin.delete_lost_asset, {"recordcode": "L1"}),
            (AssetLifecycleMixin.delete_found_asset, {"recordcode": "F1"}),
            (
                AssetLifecycleMixin.update_lifecycle_record,
                {"model": object, "recordcode": "X1", "update_data": {}, "record_label": "x"},
            ),
            (DamagedAssetService.cancel_asset_recordcode, {"asset_recordcode_code": "D1"}),
            (DamagedAssetSelector.get_asset_recordcode_for_update, {"asset_recordcode": "D1"}),
        ],
    )
    def test_bind_with_user_succeeds(self, func, required_kwargs):
        """带 user 的 Signature.bind 成功(必填形态下合法调用可绑定)"""
        bound = inspect.signature(func).bind(user=object(), **required_kwargs)
        assert bound.arguments["user"] is not None

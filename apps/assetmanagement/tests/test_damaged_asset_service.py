"""待报废资产管理服务测试"""

from datetime import timedelta
from unittest import mock

import pytest
from django.db import IntegrityError
from django.test import TestCase as DjangoTestCase
from django.utils import timezone

from apps.assetmanagement.models import (
    Asset,
    AssetOperationLog,
    DamagedAsset,
    RepairAsset,
)
from apps.assetmanagement.selectors.damaged_asset_selector import DamagedAssetSelector
from apps.assetmanagement.services.damaged_asset_service import DamagedAssetService
from apps.assetmanagement.services.repair_asset_service import RepairAssetService
from apps.authusermanagement.models import AuthUser
from apps.authusermanagement.tests.factories import SuperUserFactory
from apps.usermanagement.models import Department, Employee, EmployeeRole
from core.exceptions import AppValidationError
from core.tests import TEST_PASSWORD


@pytest.fixture
def asset_in_use(db, storage, asset_type, user):
    """创建处于 in_use 状态的资产"""
    asset = Asset.objects.create(
        asset_code="A_DMG",
        asset_name="待报废测试",
        asset_purchase_price=3000.00,
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_current_status=Asset.AssetStatus.IN_USE,
    )
    asset.asset_applicant_recordcode = user
    asset.asset_manager_recordcode = user
    asset.save(update_fields=["asset_applicant_recordcode", "asset_manager_recordcode"])
    return asset


@pytest.fixture
def asset_recycled_pending(db, storage, asset_type, user):
    """创建处于 recycled_pending 状态的资产(可申请报废)"""
    asset = Asset.objects.create(
        asset_code="A_DMG_RP",
        asset_name="待报废测试",
        asset_purchase_price=3000.00,
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_current_status=Asset.AssetStatus.RECYCLED_PENDING,
    )
    asset.asset_applicant_recordcode = user
    asset.asset_manager_recordcode = user
    asset.save(update_fields=["asset_applicant_recordcode", "asset_manager_recordcode"])
    return asset


@pytest.fixture
def asset_broken(db, storage, asset_type, user):
    """创建处于 broken 状态的资产(可申请报废)"""
    asset = Asset.objects.create(
        asset_code="A_DMG_B",
        asset_name="待报废测试",
        asset_purchase_price=3000.00,
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_current_status=Asset.AssetStatus.BROKEN,
    )
    asset.asset_applicant_recordcode = user
    asset.asset_manager_recordcode = user
    asset.save(update_fields=["asset_applicant_recordcode", "asset_manager_recordcode"])
    return asset


@pytest.fixture
def asset_damaged(db, storage, asset_type, user):
    """创建处于 damaged 状态的资产"""
    asset = Asset.objects.create(
        asset_code="A_DMG_D",
        asset_name="待报废状态资产",
        asset_purchase_price=3000.00,
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_current_status=Asset.AssetStatus.DAMAGED,
    )
    asset.asset_applicant_recordcode = user
    asset.save(update_fields=["asset_applicant_recordcode"])
    return asset


@pytest.fixture
def pending_damaged(db, asset_in_use):
    """创建待审批的待报废记录"""
    return DamagedAsset.objects.create(
        asset_recordcode=asset_in_use,
        damaged_asset_number=1,
        approval_status="pending",
        original_status="in_use",
    )


@pytest.mark.django_db
class TestCreateDamagedAsset:
    def test_create_success(self, asset_recycled_pending, full_scope_user):
        data = {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}
        result = DamagedAssetService.create_damaged_asset(data, user=full_scope_user)
        assert result.pk is not None
        assert result.approval_status == "pending"

    def test_create_without_asset_raises(self, full_scope_user):
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.create_damaged_asset({}, user=full_scope_user)
        assert exc_info.value.error_code == "MISSING_ASSET_CODE"

    def test_create_duplicate_record_raises(self, asset_recycled_pending, full_scope_user):
        DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.create_damaged_asset(
                {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
            )
        assert exc_info.value.error_code == "DUPLICATE_DAMAGED_RECORD"

    def test_create_integrity_error_mapped_to_business_code(self, asset_recycled_pending, full_scope_user):
        """锁后查重窗口内并发插入: DB 唯一约束兜底映射为业务错误而非通用 400"""
        violation = IntegrityError(
            "duplicate key value violates unique constraint "
            "'am_damaged_asset_asset_recordcode_id_key'\n"
            "DETAIL: (asset_recordcode_id)=(ASSET-20260920-X) already exists"
        )
        with mock.patch.object(DamagedAsset.objects, "create", side_effect=violation):
            with pytest.raises(AppValidationError) as exc_info:
                DamagedAssetService.create_damaged_asset(
                    {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
                )
        assert exc_info.value.error_code == "DUPLICATE_DAMAGED_RECORD"

    def test_create_non_damaged_integrity_error_propagates(self, asset_recycled_pending, full_scope_user):
        """非待报废表唯一约束的完整性错误不得误标为 DUPLICATE_DAMAGED_RECORD"""
        other = IntegrityError("duplicate key value violates unique constraint 'am_asset_asset_code_key'")
        with mock.patch.object(DamagedAsset.objects, "create", side_effect=other):
            with pytest.raises(IntegrityError) as exc_info:
                DamagedAssetService.create_damaged_asset(
                    {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
                )
        assert "DUPLICATE_DAMAGED_RECORD" not in str(exc_info.value)

    def test_create_populates_original_status(self, asset_recycled_pending, full_scope_user):
        """创建时应自动记录申请前状态(审批拒绝回退依据,业务约束 §三.5)"""
        result = DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        result.refresh_from_db()
        assert result.original_status == "recycled_pending"
        asset_recycled_pending.refresh_from_db()
        assert asset_recycled_pending.asset_current_status == Asset.AssetStatus.DAMAGED

    def test_create_in_use_asset_raises(self, asset_in_use, full_scope_user):
        """in_use 资产不允许直接申请报废(须先回收),应抛出 InvalidTransitionError"""
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.create_damaged_asset(
                {"asset_recordcode": asset_in_use, "damaged_asset_number": 1}, user=full_scope_user
            )
        assert exc_info.value.error_code == "INVALID_STATE_TRANSITION"

    def test_create_from_broken_success(self, asset_broken, full_scope_user):
        """CT-3: broken → damaged Service 层正向路径"""
        result = DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_broken, "damaged_asset_number": 1}, user=full_scope_user
        )
        result.refresh_from_db()
        assert result.original_status == "broken"
        asset_broken.refresh_from_db()
        assert asset_broken.asset_current_status == Asset.AssetStatus.DAMAGED


@pytest.mark.django_db
class TestApproveAssetRecordcode:
    def test_approve_success(self, asset_damaged, user, full_scope_user):
        """审批通过:damaged → scrapped"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="broken",
        )
        result = DamagedAssetService.approve_asset_recordcode(
            asset_damaged.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        assert result["damaged_asset"].approval_status == "approved"
        assert result["waste_asset"].pk is not None
        asset_damaged.refresh_from_db()
        assert asset_damaged.asset_current_status == Asset.AssetStatus.SCRAPPED

    def test_approve_nonexistent_raises(self, user, full_scope_user):
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.approve_asset_recordcode(
                "NONEXIST", user.employee_jobcode, "审批人", user=full_scope_user
            )
        assert exc_info.value.error_code == "DAMAGED_ASSET_NOT_FOUND"

    def test_approve_non_pending_status_raises(self, asset_damaged, user, full_scope_user):
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="approved",
        )
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.approve_asset_recordcode(
                asset_damaged.recordcode, user.employee_jobcode, "审批人", user=full_scope_user
            )
        assert exc_info.value.error_code == "INVALID_APPROVAL_STATUS"

    def test_approve_registers_notification_on_commit(self, asset_damaged, user, full_scope_user):
        """审批通过注册 on_commit 通知:提交前不发送,提交后发送(B6)"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="broken",
        )
        with mock.patch("apps.notification.helpers.notify_dept_managers") as mock_notify:
            with DjangoTestCase.captureOnCommitCallbacks(execute=False) as callbacks:
                DamagedAssetService.approve_asset_recordcode(
                    asset_damaged.recordcode,
                    approver_jobcode=user.employee_jobcode,
                    operator_name="审批人",
                    user=full_scope_user,
                )
                mock_notify.assert_not_called()
            assert len(callbacks) == 1
            callbacks[0]()
        mock_notify.assert_called_once()
        kwargs = mock_notify.call_args.kwargs
        assert kwargs["notification_type"] == "approval"
        assert "审批通过" in kwargs["title"]
        assert "审批通过" in kwargs["message"]
        assert kwargs["priority"] == "high"
        assert kwargs["related_url"] == f"/main/assetdetails/{asset_damaged.asset_code}"


@pytest.mark.django_db
class TestRejectAssetRecordcode:
    def test_reject_to_broken(self, db, storage, asset_type, user, full_scope_user):
        """审批拒绝(原状态 broken):damaged → broken"""
        asset = Asset.objects.create(
            asset_code="A_BRK_R",
            asset_name="损坏资产",
            asset_purchase_price=2000,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-01",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status=Asset.AssetStatus.DAMAGED,
        )
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="broken",
        )
        result = DamagedAssetService.reject_asset_recordcode(
            asset.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        assert result.approval_status == "rejected"
        asset.refresh_from_db()
        assert asset.asset_current_status == Asset.AssetStatus.BROKEN

    def test_reject_to_lost(self, db, storage, asset_type, user, full_scope_user):
        """审批拒绝(原状态 lost):damaged → lost"""
        asset = Asset.objects.create(
            asset_code="A_LOST_R",
            asset_name="遗失资产",
            asset_purchase_price=2000,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-01",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status=Asset.AssetStatus.DAMAGED,
        )
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="lost",
        )
        result = DamagedAssetService.reject_asset_recordcode(
            asset.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        assert result.approval_status == "rejected"
        asset.refresh_from_db()
        assert asset.asset_current_status == Asset.AssetStatus.LOST

    def test_reject_nonexistent_raises(self, user, full_scope_user):
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.reject_asset_recordcode(
                "NONEXIST", user.employee_jobcode, "审批人", user=full_scope_user
            )
        assert exc_info.value.error_code == "DAMAGED_ASSET_NOT_FOUND"

    @pytest.mark.parametrize(
        ("original_status", "expected_status"),
        [
            ("in_use", "in_use"),
            ("recycled_pending", "recycled_pending"),
            (None, "recycled_pending"),
            ("in_store", "recycled_pending"),
        ],
    )
    def test_reject_returns_to_original_status(
        self, db, storage, asset_type, user, original_status, expected_status, full_scope_user
    ):
        """审批拒绝:damaged → 原状态;缺失/非法原状态兜底 recycled_pending"""
        asset = Asset.objects.create(
            asset_code="A_REJ_P",
            asset_name="回退测试资产",
            asset_purchase_price=2000,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-01",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status=Asset.AssetStatus.DAMAGED,
        )
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset,
            damaged_asset_number=1,
            approval_status="pending",
            original_status=original_status,
        )
        result = DamagedAssetService.reject_asset_recordcode(
            asset.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        assert result.approval_status == "rejected"
        asset.refresh_from_db()
        assert asset.asset_current_status == expected_status

    def test_reject_non_pending_status_raises(self, asset_damaged, user, full_scope_user):
        DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="rejected",
        )
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.reject_asset_recordcode(
                asset_damaged.recordcode, user.employee_jobcode, "审批人", user=full_scope_user
            )
        assert exc_info.value.error_code == "INVALID_APPROVAL_STATUS"

    def test_reject_registers_notification_on_commit(self, asset_damaged, user, full_scope_user):
        """审批拒绝注册 on_commit 通知:提交前不发送,提交后发送(B6)"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="broken",
        )
        with mock.patch("apps.notification.helpers.notify_dept_managers") as mock_notify:
            with DjangoTestCase.captureOnCommitCallbacks(execute=False) as callbacks:
                DamagedAssetService.reject_asset_recordcode(
                    asset_damaged.recordcode,
                    approver_jobcode=user.employee_jobcode,
                    operator_name="审批人",
                    user=full_scope_user,
                )
                mock_notify.assert_not_called()
            assert len(callbacks) == 1
            callbacks[0]()
        mock_notify.assert_called_once()
        kwargs = mock_notify.call_args.kwargs
        assert kwargs["notification_type"] == "approval"
        assert "拒绝" in kwargs["title"]
        assert "拒绝" in kwargs["message"]
        assert kwargs["priority"] == "medium"
        assert kwargs["related_url"] == f"/main/assetdetails/{asset_damaged.asset_code}"


@pytest.mark.django_db
class TestCancelAssetRecordcode:
    def test_cancel_success(self, asset_damaged, full_scope_user):
        """取消报废:damaged → original_status(in_use),与 reject 回退目标一致"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="in_use",
        )
        DamagedAssetService.cancel_asset_recordcode(
            asset_damaged.recordcode,
            operator_jobcode="U001",
            operator_name="操作人",
            user=full_scope_user,
        )
        asset_damaged.refresh_from_db()
        assert asset_damaged.asset_current_status == Asset.AssetStatus.IN_USE

    def test_cancel_success_batch_inherits_original_status(self, asset_damaged, full_scope_user):
        """批量取消经委托自动继承新回退语义:original_status="broken" → broken"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="broken",
        )
        result = DamagedAssetService.batch_delete_asset_recordcodes(
            [asset_damaged.recordcode],
            operator_jobcode="U001",
            operator_name="操作人",
            user=full_scope_user,
        )
        asset_damaged.refresh_from_db()
        assert asset_damaged.asset_current_status == Asset.AssetStatus.BROKEN
        assert result["success_count"] == 1

    def test_cancel_nonexistent_raises(self, full_scope_user):
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.cancel_asset_recordcode("NONEXIST", user=full_scope_user)
        assert exc_info.value.error_code == "DAMAGED_ASSET_NOT_FOUND"

    def test_cancel_non_pending_status_raises(self, asset_damaged, full_scope_user):
        DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="approved",
        )
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.cancel_asset_recordcode(asset_damaged.recordcode, user=full_scope_user)
        assert exc_info.value.error_code == "INVALID_APPROVAL_STATUS"


@pytest.mark.django_db
class TestUpdateDamagedAsset:
    def test_update_success(self, asset_damaged, full_scope_user):
        """更新待报废记录应成功并产生含操作人的审计日志(BE-05P2)"""
        dmg = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            damaged_asset_description="原始描述",
        )
        result = DamagedAssetService.update_damaged_asset(
            recordcode=dmg.recordcode,
            update_data={"damaged_asset_description": "更新后描述"},
            operator_jobcode="U001",
            operator_name="测试操作人",
            user=full_scope_user,
        )
        result.refresh_from_db()
        assert result.damaged_asset_description == "更新后描述"
        log = AssetOperationLog.objects.filter(
            asset_code=asset_damaged.asset_code,
            operation_type="update",
        ).first()
        assert log is not None, "更新待报废记录应产生操作日志"
        assert log.operator_jobcode == "U001"

    def test_update_not_found_raises(self, full_scope_user):
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.update_damaged_asset(
                recordcode="NONEXIST",
                update_data={"damaged_asset_description": "x"},
                operator_jobcode="U001",
                user=full_scope_user,
            )
        assert exc_info.value.error_code == "DAMAGED_RECORD_NOT_FOUND"

    def test_update_invalid_fields_ignored(self, asset_damaged, full_scope_user):
        dmg = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
        )
        result = DamagedAssetService.update_damaged_asset(
            recordcode=dmg.recordcode,
            update_data={"invalid_field": "忽略", "damaged_asset_description": "有效"},
            operator_jobcode="U001",
            user=full_scope_user,
        )
        result.refresh_from_db()
        assert result.damaged_asset_description == "有效"


@pytest.mark.django_db
class TestDamagedSlotRelease:
    """PR-2 方案X: 软删(驳回/取消)释放唯一槽位,允许同一资产重新申请报废"""

    def test_reapply_after_cancel_succeeds(self, asset_recycled_pending, full_scope_user):
        DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        DamagedAssetService.cancel_asset_recordcode(
            asset_recycled_pending.recordcode,
            operator_jobcode="U001",
            operator_name="操作人",
            user=full_scope_user,
        )
        assert DamagedAssetSelector.exists_by_asset_code(asset_recycled_pending.asset_code) is False
        result = DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        assert result.approval_status == "pending"
        asset_recycled_pending.refresh_from_db()
        assert asset_recycled_pending.asset_current_status == Asset.AssetStatus.DAMAGED

    def test_reapply_after_reject_succeeds(self, asset_recycled_pending, user, full_scope_user):
        DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        reject_result = DamagedAssetService.reject_asset_recordcode(
            asset_recycled_pending.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        assert reject_result.approval_status == "rejected"
        assert DamagedAssetSelector.exists_by_asset_code(asset_recycled_pending.asset_code) is False
        result = DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        assert result.approval_status == "pending"
        asset_recycled_pending.refresh_from_db()
        assert asset_recycled_pending.asset_current_status == Asset.AssetStatus.DAMAGED

    def test_cancel_soft_deletes_releases_slot(self, asset_recycled_pending, full_scope_user):
        created = DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        DamagedAssetService.cancel_asset_recordcode(
            asset_recycled_pending.recordcode,
            operator_jobcode="U001",
            operator_name="操作人",
            user=full_scope_user,
        )
        assert DamagedAsset.all_objects.filter(recordcode=created.recordcode).exists() is True
        tombstone = DamagedAsset.all_objects.get(recordcode=created.recordcode)
        assert tombstone.is_deleted is True
        assert DamagedAsset.objects.filter(recordcode=created.recordcode).exists() is False
        assert DamagedAssetSelector.exists_by_asset_code(asset_recycled_pending.asset_code) is False

    def test_reject_soft_deletes_and_keeps_tombstone(self, asset_recycled_pending, user, full_scope_user):
        created = DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        result = DamagedAssetService.reject_asset_recordcode(
            asset_recycled_pending.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        assert result.is_deleted is True
        assert result.approval_status == "rejected"
        assert DamagedAsset.objects.filter(recordcode=created.recordcode).exists() is False
        assert DamagedAsset.all_objects.filter(recordcode=created.recordcode).exists() is True
        log = AssetOperationLog.objects.filter(asset_code=asset_recycled_pending.asset_code).first()
        assert log is not None, "驳回应产生资产级状态变更审计日志"
        assert "触发: reject" in log.description

    def test_tombstone_and_active_coexist(self, asset_recycled_pending, user, full_scope_user):
        DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        DamagedAssetService.reject_asset_recordcode(
            asset_recycled_pending.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        DamagedAssetService.create_damaged_asset(
            {"asset_recordcode": asset_recycled_pending, "damaged_asset_number": 1}, user=full_scope_user
        )
        assert DamagedAsset.objects.filter(asset_recordcode=asset_recycled_pending).count() == 1
        assert DamagedAsset.all_objects.filter(asset_recordcode=asset_recycled_pending).count() == 2
        assert DamagedAssetSelector.exists_by_asset_code(asset_recycled_pending.asset_code) is True

    def test_approved_record_still_blocks_reapply(self, asset_damaged, user, full_scope_user):
        """已批准记录保持 active,唯一槽位不释放: 同一资产不得重新申请"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="approved",
            original_status="broken",
        )
        assert DamagedAssetSelector.exists_by_asset_code(asset_damaged.asset_code) is True
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.create_damaged_asset(
                {"asset_recordcode": asset_damaged, "damaged_asset_number": 1}, user=full_scope_user
            )
        assert exc_info.value.error_code == "DUPLICATE_DAMAGED_RECORD"


@pytest.fixture
def cross_dept_data(db, storage, asset_type):
    """跨部门数据: A/B 两部门经理 + B 部门资产及其待报废记录(部门作用域写路径隔离测试)"""
    dept_a = Department.objects.create(department_code="X-DA", department_name="A部门")
    dept_b = Department.objects.create(department_code="X-DB", department_name="B部门")
    _ = Employee.objects.create(
        employee_jobcode="mgr_a",
        employee_name="A经理",
        employee_department=dept_a,
        role=EmployeeRole.DEPT_MANAGER,
        employee_phone="13800000001",
    )
    _ = Employee.objects.create(
        employee_jobcode="mgr_b",
        employee_name="B经理",
        employee_department=dept_b,
        role=EmployeeRole.DEPT_MANAGER,
        employee_phone="13800000002",
    )
    _ = Employee.objects.create(
        employee_jobcode="holder_b",
        employee_name="B保管",
        employee_department=dept_b,
        employee_phone="13800000003",
    )
    user_a = AuthUser.objects.create_user(auth_username="mgr_a", password=TEST_PASSWORD, auth_phone="13800000011")
    user_b = AuthUser.objects.create_user(auth_username="mgr_b", password=TEST_PASSWORD, auth_phone="13800000012")
    asset_b = Asset.objects.create(
        asset_code="A-DB-01",
        asset_name="B部门资产",
        asset_purchase_price=2000.00,
        asset_purchase_date="2024-02-01",
        asset_entry_date="2024-02-10",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_manager_recordcode=Employee.objects.get(employee_jobcode="holder_b"),
        asset_current_status=Asset.AssetStatus.RECYCLED_PENDING,
    )
    # 【B-47 后续·提交 3】create_damaged_asset 现 user 必填;本夹具建 B 部门资产记录,
    # 不能用部门经理 user(会触发作用域过滤),用全量 superuser 建记录(建记录非断言点)
    _full_user = SuperUserFactory.create(
        auth_username="xdept_fullscope", password=TEST_PASSWORD, auth_phone="13800000099"
    )
    record = DamagedAssetService.create_damaged_asset(
        {"asset_recordcode": asset_b, "damaged_asset_number": 1}, user=_full_user
    )
    asset_b.refresh_from_db()
    return {"asset_b": asset_b, "record": record, "user_a": user_a, "user_b": user_b}


@pytest.mark.django_db
class TestWritePathDeptScope:
    """A-29 例外项加固(2026-09-22): batch-delete 等写路径部门作用域收口"""

    def test_batch_delete_cross_dept_blocked(self, cross_dept_data):
        """A部门经理批量提交 B部门资产 recordcode → fail_item DAMAGED_ASSET_NOT_FOUND,记录与资产状态不动"""
        data = cross_dept_data
        result = DamagedAssetService.batch_delete_asset_recordcodes(
            [data["asset_b"].recordcode],
            operator_jobcode="mgr_a",
            operator_name="A经理",
            user=data["user_a"],
        )
        assert result["success_count"] == 0
        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "DAMAGED_ASSET_NOT_FOUND"
        assert DamagedAsset.objects.filter(asset_recordcode=data["asset_b"]).exists() is True
        data["asset_b"].refresh_from_db()
        assert data["asset_b"].asset_current_status == Asset.AssetStatus.DAMAGED

    def test_batch_delete_same_dept_success(self, cross_dept_data):
        """B部门经理批量提交本部门资产 → 正常取消,原状态回退"""
        data = cross_dept_data
        result = DamagedAssetService.batch_delete_asset_recordcodes(
            [data["asset_b"].recordcode],
            operator_jobcode="mgr_b",
            operator_name="B经理",
            user=data["user_b"],
        )
        assert result["success_count"] == 1
        assert result["fail_count"] == 0
        data["asset_b"].refresh_from_db()
        assert data["asset_b"].asset_current_status == Asset.AssetStatus.RECYCLED_PENDING

    def test_approve_scoped_dept_manager_no_locking_blocker(self, cross_dept_data):
        """部门经理同部门 approve(作用域 JOIN 路径 + select_for_update of=self)不抛 NotSupportedError"""
        data = cross_dept_data
        result = DamagedAssetService.approve_asset_recordcode(
            data["asset_b"].recordcode,
            approver_jobcode="mgr_b",
            operator_name="B经理",
            user=data["user_b"],
        )
        assert result["damaged_asset"].approval_status == DamagedAsset.ApprovalStatus.APPROVED

    def test_update_cross_dept_blocked(self, cross_dept_data):
        """A部门经理改 B部门资产待报废记录 → DAMAGED_RECORD_NOT_FOUND"""
        data = cross_dept_data
        with pytest.raises(AppValidationError) as exc_info:
            DamagedAssetService.update_damaged_asset(
                recordcode=data["record"].recordcode,
                update_data={"damaged_asset_description": "越权修改"},
                user=data["user_a"],
            )
        assert exc_info.value.error_code == "DAMAGED_RECORD_NOT_FOUND"

    def test_update_same_dept_success_with_user(self, cross_dept_data):
        """B部门经理改本部门待报废记录 → 成功"""
        data = cross_dept_data
        updated = DamagedAssetService.update_damaged_asset(
            recordcode=data["record"].recordcode,
            update_data={"damaged_asset_description": "本部门修改"},
            user=data["user_b"],
        )
        assert updated.damaged_asset_description == "本部门修改"


@pytest.mark.django_db
class TestRevertTargetSelfHeal:
    """M-03: reject/cancel 回退目标自愈(存量搁浅单)与合法路径屏障"""

    def _make_asset(self, storage, asset_type, code: str, status: str) -> Asset:
        return Asset.objects.create(
            asset_code=code,
            asset_name="M-03回退测试",
            asset_specification="M03规格",
            asset_purchase_price=2000,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-01",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status=status,
        )

    def _make_repair_record(self, asset, user, repair_status: str) -> RepairAsset:
        return RepairAsset.objects.create(
            asset_recordcode=asset,
            repair_date="2024-06-01",
            repair_reason="主板故障",
            repair_status=repair_status,
            operator_employee=user,
        )

    def _make_pending_sheet(self, asset, original_status: str) -> DamagedAsset:
        return DamagedAsset.objects.create(
            asset_recordcode=asset,
            damaged_asset_number=1,
            approval_status="pending",
            original_status=original_status,
        )

    def _assert_heal_log(
        self,
        asset_code: str,
        *,
        operator_jobcode: str,
        operator_name: str,
    ) -> None:
        log = AssetOperationLog.objects.filter(
            asset_code=asset_code,
            operation_type="state_change",
            description__contains="[M03-HEAL]",
        ).first()
        assert log is not None
        # 精确全文断言: sqlite LIKE 大小写不敏感, contains 断言杀不掉大小写/包裹变异
        assert log.description == (
            "[M03-HEAL] 历史待报废单回退目标自愈: original_status=repairing -> broken "
            "(无进行中维修记录, 回 repairing 将滞留)"
        )
        assert log.asset_name == "M-03回退测试"
        assert log.asset_specification == "M03规格"
        assert log.operator_jobcode == operator_jobcode
        assert log.operator_name == operator_name

    def test_reject_repairing_with_active_record_returns_repairing(
        self, db, storage, asset_type, user, full_scope_user
    ):
        """合法路径屏障: 维修中直接申请报废(IN_PROGRESS 记录仍在) → reject 回 repairing 且维修可继续完成"""
        asset = self._make_asset(storage, asset_type, "A_M03_LEG", Asset.AssetStatus.BROKEN)
        RepairAssetService.create_repair_asset(
            asset_code="A_M03_LEG",
            repair_reason="主板故障",
            repair_date="2024-06-01",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
            user=full_scope_user,
        )
        asset.refresh_from_db()
        asset.asset_current_status = Asset.AssetStatus.DAMAGED
        asset.save(update_fields=["asset_current_status", "updated_at"])
        self._make_pending_sheet(asset, "repairing")

        DamagedAssetService.reject_asset_recordcode(
            asset.recordcode, approver_jobcode=user.employee_jobcode, operator_name="审批人", user=full_scope_user
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "repairing"

        RepairAssetService.complete_repair(
            asset_code="A_M03_LEG",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "recycled_pending"

    def test_reject_repairing_legacy_without_record_self_heals(self, db, storage, asset_type, user, full_scope_user):
        """存量搁浅自愈: original_status=repairing 且无维修记录 → reject 回 broken + [M03-HEAL] 日志"""
        asset = self._make_asset(storage, asset_type, "A_M03_N", Asset.AssetStatus.DAMAGED)
        self._make_pending_sheet(asset, "repairing")

        DamagedAssetService.reject_asset_recordcode(
            asset.recordcode, approver_jobcode=user.employee_jobcode, operator_name="审批人", user=full_scope_user
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "broken"
        self._assert_heal_log("A_M03_N", operator_jobcode=user.employee_jobcode, operator_name="审批人")

    def test_reject_repairing_legacy_failed_record_self_heals(self, db, storage, asset_type, user, full_scope_user):
        """存量搁浅自愈: original_status=repairing 且维修记录已 FAILED → reject 回 broken + [M03-HEAL] 日志"""
        asset = self._make_asset(storage, asset_type, "A_M03_F", Asset.AssetStatus.DAMAGED)
        self._make_repair_record(asset, user, "failed")
        self._make_pending_sheet(asset, "repairing")

        DamagedAssetService.reject_asset_recordcode(
            asset.recordcode, approver_jobcode=user.employee_jobcode, operator_name="审批人", user=full_scope_user
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "broken"
        self._assert_heal_log("A_M03_F", operator_jobcode=user.employee_jobcode, operator_name="审批人")

    def test_cancel_repairing_legacy_self_heals(self, db, storage, asset_type, user, full_scope_user):
        """存量搁浅自愈: cancel 同构 → 回 broken + [M03-HEAL] 日志"""
        asset = self._make_asset(storage, asset_type, "A_M03_C", Asset.AssetStatus.DAMAGED)
        self._make_pending_sheet(asset, "repairing")

        DamagedAssetService.cancel_asset_recordcode(
            asset.recordcode, operator_jobcode=user.employee_jobcode, operator_name="用户", user=full_scope_user
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "broken"
        self._assert_heal_log("A_M03_C", operator_jobcode=user.employee_jobcode, operator_name="用户")

    def test_fail_repair_reject_full_chain_recovers(self, db, storage, asset_type, user, full_scope_user):
        """M-03 全链(reject): 送修 → 维修失败 → reject → broken → 重新送修 → 维修完成"""
        asset = self._make_asset(storage, asset_type, "A_M03_FR", Asset.AssetStatus.BROKEN)
        RepairAssetService.create_repair_asset(
            asset_code="A_M03_FR",
            repair_reason="主板故障",
            repair_date="2024-06-01",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
            user=full_scope_user,
        )
        RepairAssetService.fail_repair(
            asset_code="A_M03_FR",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
        )
        sheet = DamagedAsset.objects.get(asset_recordcode=asset)
        assert sheet.original_status == "broken"

        DamagedAssetService.reject_asset_recordcode(
            asset.recordcode, approver_jobcode=user.employee_jobcode, operator_name="审批人", user=full_scope_user
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "broken"

        RepairAssetService.create_repair_asset(
            asset_code="A_M03_FR",
            repair_reason="二次送修",
            repair_date="2024-06-05",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
            user=full_scope_user,
        )
        RepairAssetService.complete_repair(
            asset_code="A_M03_FR",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "recycled_pending"

    def test_fail_repair_cancel_full_chain_recovers(self, db, storage, asset_type, user, full_scope_user):
        """M-03 全链(cancel): 送修 → 维修失败 → cancel → broken → 重新送修 → 维修完成"""
        asset = self._make_asset(storage, asset_type, "A_M03_FC", Asset.AssetStatus.BROKEN)
        RepairAssetService.create_repair_asset(
            asset_code="A_M03_FC",
            repair_reason="主板故障",
            repair_date="2024-06-01",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
            user=full_scope_user,
        )
        RepairAssetService.fail_repair(
            asset_code="A_M03_FC",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
        )
        DamagedAssetService.cancel_asset_recordcode(
            asset.recordcode, operator_jobcode=user.employee_jobcode, operator_name="用户", user=full_scope_user
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "broken"

        RepairAssetService.create_repair_asset(
            asset_code="A_M03_FC",
            repair_reason="二次送修",
            repair_date="2024-06-05",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
            user=full_scope_user,
        )
        RepairAssetService.complete_repair(
            asset_code="A_M03_FC",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "recycled_pending"


@pytest.fixture
def stale_sheet(monkeypatch):
    """锁内实例携带仅内存、未持久化的陈旧值(模拟读后被无锁写入)"""
    original = DamagedAssetSelector.get_asset_recordcode_for_update

    def hook(*args, **kwargs):
        obj = original(*args, **kwargs)
        obj.damaged_asset_description = "陈旧值"  # 仅内存态,DB 未变
        return obj

    monkeypatch.setattr(DamagedAssetSelector, "get_asset_recordcode_for_update", hook)


@pytest.mark.django_db
class TestApprovalWriteScope:
    """BF-240: approve/reject 审批写集收窄为 update_fields 定向写,非审批字段不被全量回写覆盖"""

    def test_approve_preserves_non_approval_fields(self, asset_damaged, user, stale_sheet, full_scope_user):
        sheet = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="broken",
            damaged_asset_description="已持久化的报废原因",
        )
        DamagedAssetService.approve_asset_recordcode(
            asset_damaged.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        sheet.refresh_from_db()
        assert sheet.damaged_asset_description == "已持久化的报废原因"
        assert sheet.approval_status == DamagedAsset.ApprovalStatus.APPROVED
        assert sheet.approver_id == user.recordcode

    def test_approve_refreshes_updated_at(self, asset_damaged, user, full_scope_user):
        sheet = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="broken",
        )
        old_ts = timezone.now() - timedelta(days=1)
        DamagedAsset.objects.filter(pk=sheet.pk).update(updated_at=old_ts)  # 绕过 auto_now 造旧值
        DamagedAssetService.approve_asset_recordcode(
            asset_damaged.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        sheet.refresh_from_db()
        assert sheet.updated_at > old_ts

    def test_reject_preserves_non_approval_fields(self, asset_damaged, user, stale_sheet, full_scope_user):
        sheet = DamagedAsset.objects.create(
            asset_recordcode=asset_damaged,
            damaged_asset_number=1,
            approval_status="pending",
            original_status="broken",
            damaged_asset_description="已持久化的报废原因",
        )
        DamagedAssetService.reject_asset_recordcode(
            asset_damaged.recordcode,
            approver_jobcode=user.employee_jobcode,
            operator_name="审批人",
            user=full_scope_user,
        )
        tombstone = DamagedAsset.all_objects.get(pk=sheet.pk)  # reject 软删后查墓碑
        assert tombstone.damaged_asset_description == "已持久化的报废原因"
        assert tombstone.approval_status == DamagedAsset.ApprovalStatus.REJECTED
        assert tombstone.approver_id == user.recordcode

"""
AssetService 单元测试

覆盖 update_asset, delete_asset, batch_delete_asset,
change_asset_status, change_outasset_employee, get_asset_statistics,
generate_qr_code_image。
"""

from decimal import Decimal
from typing import Any

import pytest

from apps.assetmanagement.models import (
    Asset,
    AssetOperationLog,
    DamagedAsset,
)
from apps.assetmanagement.services.asset_service import AssetCodeGenerator, AssetService
from apps.usermanagement.models import Employee
from core.exceptions import AppValidationError, NotFoundError


@pytest.mark.django_db
class TestUpdateAsset:
    """update_asset 测试"""

    def test_update_asset_success(self, asset, admin_auth_user):
        result = AssetService.update_asset(
            asset_code="A001",
            update_data={"asset_name": "更新后名称", "version": asset.version},
            user=admin_auth_user,
        )
        result.refresh_from_db()
        assert result.asset_name == "更新后名称"

    def test_update_asset_not_found(self, admin_auth_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.update_asset(asset_code="NOT_EXIST", update_data={"asset_name": "x"}, user=admin_auth_user)
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"

    def test_update_asset_disallowed_field(self, asset, admin_auth_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.update_asset(
                asset_code="A001",
                update_data={"asset_code": "HACKED", "version": asset.version},
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "FIELD_NOT_ALLOWED"

    def test_update_asset_rejects_purchase_number_change(self, asset, admin_auth_user):
        """【W-3 回归】录入倍数仅创建时生效。

        若允许改写,单条记录的实物台数将与「录入倍数 ≡ 汇总条数 ≡ Σ实物数量」
        自洽关系脱钩:改 N 不改汇总条数,台账口径随即失真。
        """
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.update_asset(
                asset_code="A001",
                update_data={"asset_purchase_number": 3, "version": asset.version},
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "FIELD_NOT_ALLOWED"

    def test_update_asset_rejects_status_change(self, asset, admin_auth_user):
        """asset_current_status 变更所有权归 FSM,不可经通用更新接口直改(CT-3)"""
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.update_asset(
                asset_code="A001",
                update_data={"asset_current_status": "in_store", "version": asset.version},
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "FIELD_NOT_ALLOWED"

    def test_update_asset_fk_instance(self, asset, asset_type, admin_auth_user):
        """validated_data 中 FK 字段为模型实例,setattr 更新成功且审计快照归一化"""
        from apps.assetmanagement.models import AssetType

        new_type = AssetType.objects.create(
            type_code="AT-T-002",
            type_name="测试类型B",
            parent=None,
        )
        result = AssetService.update_asset(
            asset_code="A001",
            update_data={
                "asset_type_recordcode": new_type,
                "asset_purchase_price": Decimal("2000.00"),
                "version": asset.version,
            },
            user=admin_auth_user,
        )
        result.refresh_from_db()
        assert result.asset_type_recordcode == new_type
        assert result.asset_purchase_price == Decimal("2000.00")
        log = AssetOperationLog.objects.get(asset_code="A001", operation_type=AssetOperationLog.OperationType.UPDATE)
        # CT-4 归一化锚点: 快照归一委托 _to_json_safe 收口(幂等),FK 实例→recordcode 字符串、
        # Decimal→str,保证 JSONField 可序列化——与删除流内 _normalize 前行为逐字符一致
        assert log.before_data["asset_type_recordcode"] == str(asset_type.recordcode)
        assert log.before_data["asset_purchase_price"] == "1000.00"
        assert log.after_data["asset_type_recordcode"] == str(new_type.recordcode)
        assert log.after_data["asset_purchase_price"] == "2000.00"

    def test_update_asset_multiple_fields(self, asset, admin_auth_user):
        result = AssetService.update_asset(
            asset_code="A001",
            update_data={
                "asset_name": "名称B",
                "asset_brand": "品牌B",
                "asset_specification": "规格B",
                "version": asset.version,
            },
            user=admin_auth_user,
        )
        result.refresh_from_db()
        assert result.asset_name == "名称B"
        assert result.asset_brand == "品牌B"
        assert result.asset_specification == "规格B"


@pytest.mark.django_db
class TestDeleteAsset:
    """delete_asset 测试"""

    def test_delete_asset_success(self, asset, admin_auth_user):
        AssetService.delete_asset(asset_code="A001", user=admin_auth_user)
        assert Asset.all_objects.filter(asset_code="A001", is_deleted=True).exists()

    def test_delete_asset_not_found(self, admin_auth_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.delete_asset(asset_code="NOT_EXIST", user=admin_auth_user)
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"

    def test_delete_asset_not_in_store(self, asset, admin_auth_user):
        asset.asset_current_status = "in_use"
        asset.save()
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.delete_asset(asset_code="A001", user=admin_auth_user)
        assert exc_info.value.error_code == "ASSET_IN_USE"

    def test_delete_asset_has_outasset(self, asset, admin_auth_user):
        """有关联出库记录时不允许删除(outasset fixture 会改变状态,需手动创建)"""
        from apps.assetmanagement.models import OutAsset

        OutAsset.objects.create(asset_recordcode=asset, outasset_date="2024-01-01")
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.delete_asset(asset_code="A001", user=admin_auth_user)
        assert exc_info.value.error_code == "ASSET_HAS_OUTASSET"

    def test_delete_asset_has_damaged_record(self, asset, admin_auth_user):
        """有待报废记录时不允许删除"""
        DamagedAsset.objects.create(
            asset_recordcode=asset,
            damaged_asset_number=1,
        )
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.delete_asset(asset_code="A001", user=admin_auth_user)
        assert exc_info.value.error_code == "HAS_DAMAGED_RECORDS"


@pytest.mark.django_db
class TestBatchDeleteAsset:
    """batch_delete_asset 测试"""

    def test_batch_delete_success(self, asset, admin_auth_user):
        result = AssetService.batch_delete_asset(asset_codes=["A001"], user=admin_auth_user)
        assert result["success_count"] == 1
        assert result["fail_count"] == 0

    def test_batch_delete_exceeds_limit(self, admin_auth_user):
        codes = [f"CODE_{i}" for i in range(101)]
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.batch_delete_asset(asset_codes=codes, user=admin_auth_user)
        assert exc_info.value.error_code == "BATCH_SIZE_EXCEEDED"

    def test_batch_delete_mixed_results(self, asset, admin_auth_user):
        """部分成功部分失败"""
        result = AssetService.batch_delete_asset(asset_codes=["A001", "NOT_EXIST"], user=admin_auth_user)
        assert result["success_count"] == 1
        assert result["fail_count"] == 1
        assert "NOT_EXIST" in result["fail_items"][0]["id"]

    def test_batch_delete_not_in_store(self, asset, admin_auth_user):
        asset.asset_current_status = "in_use"
        asset.save()
        result = AssetService.batch_delete_asset(asset_codes=["A001"], user=admin_auth_user)
        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "ASSET_IN_USE"

    def test_batch_delete_has_outasset(self, asset, admin_auth_user):
        """有关联出库记录时批量删除失败,错误码与单条路径统一(CT-4 回归护栏)"""
        from apps.assetmanagement.models import OutAsset

        OutAsset.objects.create(asset_recordcode=asset, outasset_date="2024-01-01")
        result = AssetService.batch_delete_asset(asset_codes=["A001"], user=admin_auth_user)
        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "ASSET_HAS_OUTASSET"

    def test_batch_delete_mixed_success_and_outasset(self, asset, storage, asset_type, admin_auth_user):
        """逐条独立: A001 成功删除, A002 因出库记录失败, 互不影响"""
        from apps.assetmanagement.models import OutAsset

        other = Asset.objects.create(
            asset_code="A002",
            asset_name="其它资产",
            asset_purchase_price=1000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
        )
        OutAsset.objects.create(asset_recordcode=other, outasset_date="2024-01-01")
        result = AssetService.batch_delete_asset(asset_codes=["A001", "A002"], user=admin_auth_user)
        assert result["success_count"] == 1
        assert result["fail_count"] == 1
        assert "A001" in result["success_ids"]
        assert result["fail_items"][0]["id"] == "A002"
        assert result["fail_items"][0]["error_code"] == "ASSET_HAS_OUTASSET"

    def test_batch_delete_toctou_invisible_maps_to_not_found(self, asset, admin_auth_user, monkeypatch):
        """TOCTOU 锁内可见性失败统一归入 NOT_FOUND,不泄漏底层错误码且不误伤守卫(B12)"""
        from apps.assetmanagement.selectors import AssetSelector

        def _raise_invisible(asset_obj, user):
            raise AppValidationError(detail="资产不可见", error_code="ASSET_NOT_FOUND")

        monkeypatch.setattr(AssetSelector, "ensure_asset_visible", _raise_invisible)
        result = AssetService.batch_delete_asset(asset_codes=["A001"], user=admin_auth_user)
        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "NOT_FOUND"
        assert Asset.all_objects.filter(asset_code="A001", is_deleted=False).exists()

    def test_batch_delete_empty_list(self, admin_auth_user):
        result = AssetService.batch_delete_asset(asset_codes=[], user=admin_auth_user)
        assert result["total"] == 0
        assert result["success_count"] == 0


@pytest.mark.django_db
class TestChangeAssetStatus:
    """change_asset_status 测试"""

    def test_change_status_success(self, asset, admin_auth_user):
        result = AssetService.change_asset_status(
            asset_code="A001",
            new_status="in_use",
            user=admin_auth_user,
        )
        result.refresh_from_db()
        assert result.asset_current_status == "in_use"

    def test_change_status_invalid_transition(self, asset, admin_auth_user):
        """in_store -> scrapped 是非法转换,FSM 异常映射为业务校验异常(#38)"""
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.change_asset_status(
                asset_code="A001",
                new_status="scrapped",
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "INVALID_STATE_TRANSITION"

    def test_change_status_asset_not_found(self, admin_auth_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.change_asset_status(
                asset_code="NOT_EXIST",
                new_status="in_use",
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"

    def test_change_status_invalid_status_value(self, asset, admin_auth_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.change_asset_status(
                asset_code="A001",
                new_status="fake_status",
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "INVALID_ASSET_STATUS"

    @pytest.mark.parametrize(
        "target_status",
        ["scrapped", "broken", "lost", "in_use", "recycled_pending", "repairing"],
    )
    def test_change_status_blocked_when_pending_scrap_order(self, asset, admin_auth_user, target_status):
        """M-11: damaged + 待审批待报废单 → 拦截全部 6 条 FSM 出边(防孤儿单据)"""
        asset.asset_current_status = "damaged"
        asset.save(update_fields=["asset_current_status"])
        DamagedAsset.objects.create(asset_recordcode=asset, damaged_asset_number=1)
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.change_asset_status(asset_code="A001", new_status=target_status, user=admin_auth_user)
        assert exc_info.value.error_code == "ACTIVE_SCRAP_ORDER_EXISTS"
        asset.refresh_from_db()
        assert asset.asset_current_status == "damaged"

    @pytest.mark.parametrize(
        "closed_kwargs",
        [
            pytest.param({"approval_status": DamagedAsset.ApprovalStatus.REJECTED}, id="rejected"),
            pytest.param({"is_deleted": True}, id="soft-deleted"),
        ],
    )
    def test_change_status_allowed_when_order_closed(self, asset, admin_auth_user, closed_kwargs):
        """M-11 放行面: 单据已闭环(驳回/软删取消) → manual 出边维持既有语义"""
        asset.asset_current_status = "damaged"
        asset.save(update_fields=["asset_current_status"])
        DamagedAsset.objects.create(asset_recordcode=asset, damaged_asset_number=1, **closed_kwargs)
        result = AssetService.change_asset_status(asset_code="A001", new_status="in_use", user=admin_auth_user)
        result.refresh_from_db()
        assert result.asset_current_status == "in_use"

    def test_change_status_damaged_without_order_allowed(self, asset, admin_auth_user):
        """M-11 放行面: 无在途单据的 damaged 资产 manual 改态不受影响(守卫边界=仅活跃单在途)"""
        asset.asset_current_status = "damaged"
        asset.save(update_fields=["asset_current_status"])
        result = AssetService.change_asset_status(asset_code="A001", new_status="broken", user=admin_auth_user)
        result.refresh_from_db()
        assert result.asset_current_status == "broken"


@pytest.mark.django_db
class TestChangeOutassetEmployee:
    """change_outasset_employee 测试"""

    def test_change_employee_success(self, asset, user, admin_auth_user):
        manager = Employee.objects.create(
            employee_jobcode="U002",
            employee_name="保管人",
            employee_department=user.employee_department,
            employee_phone="13800133001",
        )
        # jobcode→recordcode 映射: 传 jobcode 字符串, Service 经 EmployeeSelector 解析为 Employee 实例
        result = AssetService.change_outasset_employee(
            asset_code="A001",
            applicant_jobcode=user.employee_jobcode,
            manager_jobcode=manager.employee_jobcode,
            operator_jobcode=admin_auth_user.auth_username,
            operator_name=admin_auth_user.auth_username,
            user=admin_auth_user,
        )
        result.refresh_from_db()
        assert result.asset_applicant_recordcode == user
        assert result.asset_manager_recordcode == manager
        log = AssetOperationLog.objects.get(asset_code="A001", operation_type=AssetOperationLog.OperationType.UPDATE)
        assert log.operator_jobcode == admin_auth_user.auth_username
        assert log.operator_name == admin_auth_user.auth_username

    def test_change_employee_jobcode_not_found(self, asset, admin_auth_user):
        with pytest.raises(NotFoundError):
            AssetService.change_outasset_employee(
                asset_code="A001",
                applicant_jobcode="U999",
                manager_jobcode="U002",
                user=admin_auth_user,
            )

    def test_change_employee_asset_not_found(self, admin_auth_user):
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.change_outasset_employee(
                asset_code="NOT_EXIST",
                applicant_jobcode="X",
                manager_jobcode="Y",
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"


@pytest.mark.django_db
class TestGetAssetStatistics:
    """get_asset_statistics 测试(补充已有 test_services.py 中的用例)"""

    def test_statistics_empty_db(self, full_scope_user):
        # [BF-237 口径①] 必填仅关键字——传 True 保持「真实总额路径」语义(空库下恒 0)
        # 【B-47 后续·提交 3】user 亦必填,full_scope_user(superuser)全量统计等价。
        stats = AssetService.get_asset_statistics(user=full_scope_user, can_view_purchase_price=True)
        assert stats["total_count"] == 0
        assert stats["total_value"] == 0

    def test_statistics_with_assets(self, asset, full_scope_user):
        stats = AssetService.get_asset_statistics(user=full_scope_user, can_view_purchase_price=True)
        assert stats["total_count"] >= 1
        assert "status_distribution" in stats
        assert "in_store" in stats["status_distribution"]


class TestGenerateQrCodeImage:
    """generate_qr_code_image 回归(F821 裸名 FRONTEND_BASE_URL 修复)"""

    def test_returns_png_bytes(self, asset: Any) -> None:
        data = AssetService.generate_qr_code_image(asset, "http://localhost:5173")
        assert data.startswith(b"\x89PNG")

    def test_url_uses_passed_base_url(self, asset: Any) -> None:
        data = AssetService.generate_qr_code_image(asset, "https://example.com")
        assert data.startswith(b"\x89PNG")


class TestCreateAssetIntegrityFallback:
    """【M-RC-06】create_asset 并发撞唯一约束映射与 RuntimeError 消除（正反用例）"""

    @staticmethod
    def _asset_data(asset_type: Any, storage: Any, user: Any) -> dict[str, Any]:
        return {
            "asset_name": "并发兜底测试资产",
            "asset_type_recordcode": asset_type,
            "asset_storage_recordcode": storage,
            "asset_purchase_price": 1000.00,
            "asset_purchase_date": "2024-01-01",
            "asset_entry_date": "2024-01-15",
            "asset_entry_person_recordcode": user,
        }

    def test_duplicate_code_maps_to_400_with_error_code(
        self, monkeypatch: Any, asset: Any, asset_type: Any, storage: Any, user: Any, full_scope_user: Any
    ) -> None:
        """撞 unique_asset_code_not_deleted → 400 + error_code=DUPLICATE_ASSET_CODE（Fact-1 订正：现状非 500）"""
        # 模拟 race 绕过 pre-check：generate_with_unique_check 返回已存在编码
        monkeypatch.setattr(AssetCodeGenerator, "generate_with_unique_check", lambda *a, **kw: ["A001"])
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.create_asset(
                self._asset_data(asset_type, storage, user),
                operator_jobcode="E001",
                operator_name="测试操作员",
                user=full_scope_user,
            )
        assert exc_info.value.error_code == "DUPLICATE_ASSET_CODE"

    def test_rollback_no_partial_rows(
        self, monkeypatch: Any, asset: Any, asset_type: Any, storage: Any, user: Any, full_scope_user: Any
    ) -> None:
        """撞约束后 savepoint 回滚 → 无残留半成品行（purchase_number>1 多行场景）"""
        monkeypatch.setattr(AssetCodeGenerator, "generate_with_unique_check", lambda *a, **kw: ["A001", "NEW01"])
        data = self._asset_data(asset_type, storage, user)
        data["asset_purchase_number"] = 2
        with pytest.raises(AppValidationError):
            AssetService.create_asset(data, operator_jobcode="E001", operator_name="测试操作员", user=full_scope_user)
        # fixture 占 1 条；A001 撞约束 → 整个 create_asset 事务回滚，无 "NEW01" 半成品
        assert Asset.objects.filter(asset_name="并发兜底测试资产").count() == 0

    def test_max_retry_exhausted_maps_to_400_not_500(
        self, monkeypatch: Any, asset: Any, asset_type: Any, storage: Any, user: Any, full_scope_user: Any
    ) -> None:
        """连续 MAX_RETRY 次冲突 → 400 + ASSET_CODE_GENERATION_FAILED（原 RuntimeError 真 500 路径消除）"""
        monkeypatch.setattr(AssetCodeGenerator, "generate", lambda *a, **kw: ["A001"])
        with pytest.raises(AppValidationError) as exc_info:
            AssetService.create_asset(
                self._asset_data(asset_type, storage, user),
                operator_jobcode="E001",
                operator_name="测试操作员",
                user=full_scope_user,
            )
        assert exc_info.value.error_code == "ASSET_CODE_GENERATION_FAILED"


@pytest.mark.django_db
class TestAssetEmployeeSnapshots:
    """[批次2/M2] 人员快照列 derive-all 派生（SET_NULL 删除员工的责任人追溯兜底）。

    锁定决策：快照在 Asset.save() 单点派生（derive-all：命中任一人员 FK 即派生入库人+
    保管人+申请人三组共 6 列）；快照列不入 ASSET_VERSIONED_FIELDS；version 单次追加。
    """

    def _make_employee(self, jobcode: str, name: str, department) -> Employee:
        return Employee.objects.create(
            employee_jobcode=jobcode,
            employee_name=name,
            employee_department=department,
            employee_phone=f"137{abs(hash(jobcode)) % 10**8:08d}",
        )

    def test_update_name_and_manager_derives_six_snapshots(self, asset, user, admin_auth_user, department):
        """同时改资产名+保管人 → 6 列落库、姓名/工号与当前 FK 一致、version 恰好 +1"""
        manager = self._make_employee("SN-MGR", "保管人甲", department)
        applicant = self._make_employee("SN-APL", "申请人乙", department)
        asset.asset_applicant_recordcode = applicant
        asset.save()  # 全量写 → 派生申请人侧快照
        before_version = asset.version

        AssetService.update_asset(
            asset.asset_code,
            {"asset_name": "改名资产", "asset_manager_recordcode": manager, "version": before_version},
            user=admin_auth_user,
        )
        asset.refresh_from_db()

        # 保管人侧快照 = 当前 FK
        assert asset.asset_manager_name_snapshot == "保管人甲"
        assert asset.asset_manager_jobcode_snapshot == "SN-MGR"
        # 申请人侧快照（derive-all：未显式改也随当前 FK 派生）
        assert asset.asset_applicant_name_snapshot == "申请人乙"
        assert asset.asset_applicant_jobcode_snapshot == "SN-APL"
        # 入库人侧快照（derive-all：asset fixture 挂 entry_person=user → 随当前 FK 派生）
        assert asset.asset_entry_person_name_snapshot == user.employee_name
        assert asset.asset_entry_person_jobcode_snapshot == user.employee_jobcode
        # version 恰好 +1（快照列不额外 bump）
        assert asset.version == before_version + 1

    def test_update_manager_only_applicant_snapshot_not_renamed(self, asset, admin_auth_user, department):
        """只改保管人：申请人侧员工不重命名 → 申请人快照值不变（仍为当前 FK 的姓名/工号）"""
        manager = self._make_employee("SN2-MGR", "保管人丙", department)
        applicant = self._make_employee("SN2-APL", "申请人丁", department)
        asset.asset_applicant_recordcode = applicant
        asset.save()
        applicant_snapshot_before = asset.asset_applicant_name_snapshot

        AssetService.update_asset(
            asset.asset_code,
            {"asset_manager_recordcode": manager, "version": asset.version},
            user=admin_auth_user,
        )
        asset.refresh_from_db()

        assert asset.asset_manager_name_snapshot == "保管人丙"
        # 申请人侧员工未改名 → 快照不变
        assert asset.asset_applicant_name_snapshot == applicant_snapshot_before
        assert asset.asset_applicant_name_snapshot == "申请人丁"

    def test_derive_both_refreshes_untouched_side_on_rename(self, asset, admin_auth_user, department):
        """derive-all（三组联动）显式锁定：申请人员工改名后再改保管人 → 申请人快照刷新为最新姓名"""
        manager = self._make_employee("SN3-MGR", "保管人戊", department)
        applicant = self._make_employee("SN3-APL", "申请人旧名", department)
        asset.asset_applicant_recordcode = applicant
        asset.save()

        # 申请人改名（员工侧，不触资产）
        applicant.employee_name = "申请人新名"
        applicant.save()

        AssetService.update_asset(
            asset.asset_code,
            {"asset_manager_recordcode": manager, "version": asset.version},
            user=admin_auth_user,
        )
        asset.refresh_from_db()

        # derive-all：改保管人触发三组派生 → 申请人侧刷新为最新姓名
        assert asset.asset_applicant_name_snapshot == "申请人新名"
        assert asset.asset_applicant_jobcode_snapshot == "SN3-APL"
        assert asset.asset_manager_name_snapshot == "保管人戊"

    def test_null_fk_snapshots_are_empty_string(self, asset, admin_auth_user, department):
        """FK=None → 6 列均为 ""（非 None）——快照空值写空串口径"""
        asset.asset_manager_recordcode = None
        asset.asset_applicant_recordcode = None
        asset.asset_entry_person_recordcode = None
        asset.save()  # 全量写 → 派生（FK 空 → 空串）
        asset.refresh_from_db()

        assert asset.asset_manager_name_snapshot == ""
        assert asset.asset_manager_jobcode_snapshot == ""
        assert asset.asset_applicant_name_snapshot == ""
        assert asset.asset_applicant_jobcode_snapshot == ""
        assert asset.asset_entry_person_name_snapshot == ""
        assert asset.asset_entry_person_jobcode_snapshot == ""

    def test_update_without_person_fk_does_not_derive(self, asset, admin_auth_user, department):
        """纯业务字段改（未命中人员 FK、非全量写）→ 快照列不派生、不追加 update_fields"""
        manager = self._make_employee("SN5-MGR", "保管人己", department)
        asset.asset_manager_recordcode = manager
        asset.save()  # 派生保管人侧快照
        asset.refresh_from_db()
        snapshot_before = asset.asset_manager_name_snapshot

        # 只改 asset_name（命中版本集但非人员 FK）→ 快照不重派生（值保持）
        AssetService.update_asset(
            asset.asset_code,
            {"asset_name": "仅改名", "version": asset.version},
            user=admin_auth_user,
        )
        asset.refresh_from_db()
        assert asset.asset_manager_name_snapshot == snapshot_before

    def test_change_outasset_employee_derives_snapshots(self, asset, user, admin_auth_user, department):
        """change_outasset_employee 人员 FK 写路径 → 6 列快照派生（save update_fields
        命中 asset_applicant/manager_recordcode → derive-all；对齐 :478 既有写字段集）"""
        manager = self._make_employee("SN6-MGR", "保管人庚", department)
        applicant = self._make_employee("SN6-APL", "申请人辛", department)

        AssetService.change_outasset_employee(
            asset_code=asset.asset_code,
            applicant_jobcode=applicant.employee_jobcode,
            manager_jobcode=manager.employee_jobcode,
            user=admin_auth_user,
        )
        asset.refresh_from_db()

        # 申请人侧快照 = change_outasset_employee 写入的 FK
        assert asset.asset_applicant_name_snapshot == "申请人辛"
        assert asset.asset_applicant_jobcode_snapshot == "SN6-APL"
        # 保管人侧快照（derive-all：两 FK 同次 save 命中 → 三组共 6 列派生）
        assert asset.asset_manager_name_snapshot == "保管人庚"
        assert asset.asset_manager_jobcode_snapshot == "SN6-MGR"
        # 归属变更命中版本集 → version 自增（:477 既有语义保持）
        assert asset.version == 2  # 初始 1 → change_outasset_employee +1

    def test_update_entry_person_recordcode_derives_six_snapshots(self, asset, department):
        """改入库人 FK（update_fields 定向命中 entry_person）→ derive-all 重派生三组共 6 列"""
        manager = self._make_employee("SN-EP-MGR", "保管人壬", department)
        applicant = self._make_employee("SN-EP-APL", "申请人癸", department)
        entry = self._make_employee("SN-EP", "入库人己", department)
        asset.asset_manager_recordcode = manager
        asset.asset_applicant_recordcode = applicant
        asset.save()  # 全量写建立三 FK + 基线派生
        asset.refresh_from_db()

        # 仅改入库人 FK（update_fields 定向命中 entry_person）→ derive-all 重派生全部三组
        asset.asset_entry_person_recordcode = entry
        asset.save(update_fields=["asset_entry_person_recordcode"])
        asset.refresh_from_db()

        # 入库人侧快照 = 新 FK
        assert asset.asset_entry_person_name_snapshot == "入库人己"
        assert asset.asset_entry_person_jobcode_snapshot == "SN-EP"
        # derive-all：保管人/申请人侧亦随当前 FK 派生（三组共 6 列）
        assert asset.asset_manager_name_snapshot == "保管人壬"
        assert asset.asset_manager_jobcode_snapshot == "SN-EP-MGR"
        assert asset.asset_applicant_name_snapshot == "申请人癸"
        assert asset.asset_applicant_jobcode_snapshot == "SN-EP-APL"

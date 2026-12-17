"""
未登记资产服务层测试

测试 UnregisteredAssetService 的:
- 创建未登记资产
- 更新未登记资产
- 审批处理(各种场景)
- 删除未登记资产
- 异常处理
"""

from datetime import date
from decimal import Decimal

import pytest
from django.test import TestCase as DjangoTestCase

from apps.assetmanagement.models import Asset, AssetOperationLog, DamagedAsset, OutAsset, RecycleAsset
from apps.unregisteredasset.models import UnregisteredAsset
from apps.unregisteredasset.services import UnregisteredAssetService
from core.exceptions import AppValidationError


@pytest.mark.django_db
class TestUnregisteredAssetService:
    """
    未登记资产服务层测试类
    """

    def test_create_s1_success(self, employee, storage, asset_type):
        """
        测试成功创建 S1 场景未登记资产
        """
        data = {
            "scenario_type": "s1_no_record",
            "discovery_date": date(2024, 6, 1),
            "discovery_location": "会议室A",
            "asset_name": "未登记笔记本",
            "asset_brand": "测试品牌",
            "asset_specification": "测试规格",
            "unregistered_asset_type": asset_type,
            "estimated_value": Decimal("5000.00"),
            "unregistered_asset_storage": storage,
        }

        asset = UnregisteredAssetService.create(data=data, operator_jobcode=employee.employee_jobcode)

        assert asset.scenario_type == "s1_no_record"
        assert asset.asset_name == "未登记笔记本"
        assert asset.approval_status == "pending"
        assert asset.unregistered_code.startswith("UNR-")

    def test_create_discovery_person_decoupled_from_operator(self, employee, admin_employee, storage, asset_type):
        """
        F-P1-6 语义5: discovery_person_jobcode 与 operator 解耦 —
        代录时发现人=目标工号, 审计 operator 仍为当前操作人。
        """
        data = {
            "scenario_type": "s1_no_record",
            "discovery_date": date(2024, 6, 1),
            "discovery_location": "会议室A",
            "asset_name": "代录资产",
            "unregistered_asset_type": asset_type,
            "unregistered_asset_storage": storage,
        }

        asset = UnregisteredAssetService.create(
            data=data,
            operator_jobcode=admin_employee.employee_jobcode,
            discovery_person_jobcode=employee.employee_jobcode,
        )

        assert asset.discovery_person == employee

    def test_create_unknown_discovery_person_fails(self, admin_employee, storage, asset_type):
        """F-P1-6: 代录目标工号不存在 → AppValidationError(400)"""
        data = {
            "scenario_type": "s1_no_record",
            "discovery_date": date(2024, 6, 1),
            "discovery_location": "会议室A",
            "asset_name": "非法代录",
            "unregistered_asset_storage": storage,
        }

        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.create(
                data=data,
                operator_jobcode=admin_employee.employee_jobcode,
                discovery_person_jobcode="NO-SUCH-JOBCODE",
            )

        assert "不存在" in str(exc_info.value.detail)
        # [BF-230/D2] 解析失败分支补 error_code（文案不变）——与锁内复检缺失同码
        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"

    def test_batch_create_success(self, employee):
        """
        【D-1 回归】批量创建成功路径: 条目级序列化校验通过后全量落库,
        返回 batch_execute 统一计数(契约结构含 fail_items, 无 row_number 键)。
        """
        items = [
            {
                "scenario_type": "s1_no_record",
                "discovery_date": "2024-06-01",
                "discovery_location": "会议室A",
                "asset_name": "未登记笔记本",
            },
            {
                "scenario_type": "s1_no_record",
                "discovery_date": "2024-06-02",
                "discovery_location": "会议室B",
                "asset_name": "未登记显示器",
            },
        ]

        result = UnregisteredAssetService.batch_create_unregistered(
            data_list=items,
            operator_jobcode=employee.employee_jobcode,
        )

        assert result["total"] == 2
        assert result["success_count"] == 2
        assert result["fail_count"] == 0
        assert len(result["success_items"]) == 2
        assert UnregisteredAsset.objects.filter(asset_name__in=["未登记笔记本", "未登记显示器"]).count() == 2

    def test_create_s2_without_related_asset_fails(self, employee, storage):
        """
        测试 S2 场景不关联资产应该失败
        """
        data = {
            "scenario_type": "s2_no_outasset",
            "discovery_date": date(2024, 6, 1),
            "discovery_location": "办公室B",
            "asset_name": "无出库记录资产",
            "unregistered_asset_storage": storage,
        }

        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.create(data=data, operator_jobcode=employee.employee_jobcode)

        assert "必须关联现有资产" in str(exc_info.value.detail)

    def test_create_s1_with_related_asset_fails(self, employee, storage, existing_asset):
        """
        测试 S1 场景关联资产应该失败
        """
        data = {
            "scenario_type": "s1_no_record",
            "discovery_date": date(2024, 6, 1),
            "discovery_location": "会议室A",
            "asset_name": "未登记资产",
            "related_asset": existing_asset,
            "unregistered_asset_storage": storage,
        }

        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.create(data=data, operator_jobcode=employee.employee_jobcode)

        assert "不应关联现有资产" in str(exc_info.value.detail)

    def test_update_success(self, unregistered_asset_s1, employee):
        """
        测试成功更新未登记资产
        """
        update_data = {
            "asset_name": "更新后的名称",
            "asset_brand": "更新后的品牌",
        }

        updated = UnregisteredAssetService.update(
            unregistered_code=unregistered_asset_s1.unregistered_code,
            update_data=update_data,
            operator_jobcode=employee.employee_jobcode,
        )

        assert updated.asset_name == "更新后的名称"
        assert updated.asset_brand == "更新后的品牌"

    def test_update_approved_fails(self, approved_unregistered_asset, employee):
        """
        测试更新已审批的资产应该失败
        """
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.update(
                unregistered_code=approved_unregistered_asset.unregistered_code,
                update_data={"asset_name": "新名称"},
                operator_jobcode=employee.employee_jobcode,
            )

        assert "不允许修改" in str(exc_info.value.detail)

    def test_update_nonexistent_fails(self, employee):
        """
        测试更新不存在的资产应该失败
        """
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.update(
                unregistered_code="UNR-NOTEXIST",
                update_data={"asset_name": "新名称"},
                operator_jobcode=employee.employee_jobcode,
            )

        assert "不存在" in str(exc_info.value.detail)

    def test_update_disallowed_field_fails(self, unregistered_asset_s1, employee):
        """
        测试更新不允许的字段应该失败
        """
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.update(
                unregistered_code=unregistered_asset_s1.unregistered_code,
                update_data={"scenario_type": "s2_no_outasset"},  # 不允许修改
                operator_jobcode=employee.employee_jobcode,
            )

        assert "不允许修改字段" in str(exc_info.value.detail)

    @pytest.mark.parametrize("field", ["related_asset", "discovery_date"])
    def test_update_disallowed_create_time_fields_fail(self, unregistered_asset_s1, employee, field):
        """【第4批·步骤6/DR-1】创建期字段 related_asset/discovery_date 不可更新
        (白名单收敛回归锚:constants 原 12 字段含此三项系误标创建字段表,收敛为 9 字段
        权威后与 UpdateSerializer/services 单源一致;scenario_type 由 :204 既有锚定)。"""
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.update(
                unregistered_code=unregistered_asset_s1.unregistered_code,
                update_data={field: "x"},
                operator_jobcode=employee.employee_jobcode,
            )
        assert "不允许修改字段" in str(exc_info.value.detail)

    def test_approve_s1_create_and_recycle(self, unregistered_asset_s1, admin_employee, storage):
        """
        测试 S1 场景审批通过并回收
        """
        result = UnregisteredAssetService.approve_and_handle(
            unregistered_code=unregistered_asset_s1.unregistered_code,
            handle_type="create_and_recycle",
            approver=admin_employee.employee_jobcode,
        )

        # 验证返回结果
        assert result["action"] == "create_and_recycle"
        assert "asset_code" in result
        assert "recycle_id" in result
        # 【AGENTS 规范 - 业务唯一编码】验证返回 recordcode
        assert "recordcode" in result
        assert result["recordcode"].startswith("RECYCLE-")

        # 验证资产创建
        asset = Asset.objects.get(asset_code=result["asset_code"])
        assert asset.asset_name == unregistered_asset_s1.asset_name
        assert asset.asset_current_status == "recycled_pending"

        # 验证回收记录创建
        recycle = RecycleAsset.objects.get(id=result["recycle_id"])
        assert recycle.asset_recordcode == asset
        # 【AGENTS 规范 - 业务唯一编码】验证回收记录编码格式和唯一性
        assert recycle.recordcode == result["recordcode"]
        assert len(recycle.recordcode) == 25  # RECYCLE-YYYYMMDD-XXXXXXXX

        # 验证未登记资产状态更新
        unregistered_asset_s1.refresh_from_db()
        assert unregistered_asset_s1.approval_status == "approved"
        assert unregistered_asset_s1.result_asset == asset

    def test_approve_audit_log_records_jobcode_not_name(self, unregistered_asset_s1, admin_employee, storage):
        """
        测试审批审计日志工号字段记录工号而非姓名(P2-01 回归: 传 Employee 实例会经 str() 把姓名写进工号字段)
        """
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            UnregisteredAssetService.approve_and_handle(
                unregistered_code=unregistered_asset_s1.unregistered_code,
                handle_type="create_and_recycle",
                approver=admin_employee.employee_jobcode,
            )

        log = AssetOperationLog.objects.filter(operation_type="approve").latest("id")
        assert log.operator_jobcode == admin_employee.employee_jobcode
        assert log.operator_jobcode != admin_employee.employee_name

    def test_approve_s1_create_and_damaged(self, unregistered_asset_s1, admin_employee):
        """
        测试 S1 场景审批通过并待报废
        """
        result = UnregisteredAssetService.approve_and_handle(
            unregistered_code=unregistered_asset_s1.unregistered_code,
            handle_type="create_and_damaged",
            approver=admin_employee.employee_jobcode,
        )

        assert result["action"] == "create_and_damaged"
        assert "asset_code" in result
        assert "damaged_id" in result

        # 验证资产状态
        asset = Asset.objects.get(asset_code=result["asset_code"])
        assert asset.asset_current_status == "damaged"

        # 验证待报废记录
        damaged = DamagedAsset.objects.get(id=result["damaged_id"])
        assert damaged.asset_recordcode == asset

    def test_approve_s2_supplement_and_recycle(self, unregistered_asset_s2, admin_employee, existing_asset):
        """
        测试 S2 场景补建出库并回收
        """
        result = UnregisteredAssetService.approve_and_handle(
            unregistered_code=unregistered_asset_s2.unregistered_code,
            handle_type="supplement_and_recycle",
            approver=admin_employee.employee_jobcode,
        )

        assert result["action"] == "supplement_and_recycle"
        assert "asset_code" in result
        assert "asset_recordcode" in result

        # 验证出库记录创建
        outasset = OutAsset.objects.get(recordcode=result["asset_recordcode"])
        assert outasset.asset_recordcode == existing_asset

        # 验证资产状态更新
        existing_asset.refresh_from_db()
        assert existing_asset.asset_current_status == "recycled_pending"

    def test_approve_s3_correct_and_recycle(self, unregistered_asset_s3, admin_employee, existing_asset):
        """
        测试 S3 场景修正状态并回收
        """
        old_status = existing_asset.asset_current_status

        result = UnregisteredAssetService.approve_and_handle(
            unregistered_code=unregistered_asset_s3.unregistered_code,
            handle_type="correct_and_recycle",
            approver=admin_employee.employee_jobcode,
        )

        assert result["action"] == "correct_and_recycle"
        assert result["old_status"] == old_status
        assert "recycle_id" in result

        # 验证资产状态更新
        existing_asset.refresh_from_db()
        assert existing_asset.asset_current_status == "recycled_pending"

    def test_approve_s2_scrapped_asset_raises_mapped_error(self, unregistered_asset_s2, admin_employee, existing_asset):
        """S2 关联资产已报废(scrapped 终态): INVALID_STATE_TRANSITION(400 而非 500, AUD-02)"""
        existing_asset.asset_current_status = "scrapped"
        existing_asset.save(update_fields=["asset_current_status"])

        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.approve_and_handle(
                unregistered_code=unregistered_asset_s2.unregistered_code,
                handle_type="supplement_and_recycle",
                approver=admin_employee.employee_jobcode,
            )

        assert exc_info.value.error_code == "INVALID_STATE_TRANSITION"

    def test_approve_reject(self, unregistered_asset_s1, admin_employee):
        """
        测试审批拒绝
        """
        result = UnregisteredAssetService.approve_and_handle(
            unregistered_code=unregistered_asset_s1.unregistered_code,
            handle_type="reject",
            approver=admin_employee.employee_jobcode,
            approval_remark="测试拒绝",
        )

        assert result["action"] == "reject"

        # 验证状态更新
        unregistered_asset_s1.refresh_from_db()
        assert unregistered_asset_s1.approval_status == "rejected"
        assert unregistered_asset_s1.approval_remark == "测试拒绝"

    def test_approve_non_pending_fails(self, approved_unregistered_asset, admin_employee):
        """
        测试审批非待审批状态的资产应该失败
        """
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.approve_and_handle(
                unregistered_code=approved_unregistered_asset.unregistered_code,
                handle_type="create_and_recycle",
                approver=admin_employee.employee_jobcode,
            )

        assert "不允许审批" in str(exc_info.value.detail)

    def test_approve_invalid_handle_type_fails(self, unregistered_asset_s1, admin_employee):
        """
        测试无效的处理方式应该失败
        """
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.approve_and_handle(
                unregistered_code=unregistered_asset_s1.unregistered_code,
                handle_type="supplement_and_recycle",  # S1 场景不支持
                approver=admin_employee.employee_jobcode,
            )

        assert "不支持处理方式" in str(exc_info.value.detail)

    def test_delete_success(self, unregistered_asset_s1, employee):
        """
        测试成功删除未登记资产
        """
        code = unregistered_asset_s1.unregistered_code

        UnregisteredAssetService.delete(unregistered_code=code, operator_jobcode=employee.employee_jobcode)

        # 验证软删除
        assert UnregisteredAsset.objects.filter(unregistered_code=code).count() == 0
        assert UnregisteredAsset.all_objects.filter(unregistered_code=code).count() == 1

    def test_delete_approved_fails(self, approved_unregistered_asset, employee):
        """
        测试删除已审批的资产应该失败
        """
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.delete(
                unregistered_code=approved_unregistered_asset.unregistered_code,
                operator_jobcode=employee.employee_jobcode,
            )

        assert "不允许删除" in str(exc_info.value.detail)

    def test_delete_nonexistent_fails(self, employee):
        """
        测试删除不存在的资产应该失败
        """
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.delete(
                unregistered_code="UNR-NOTEXIST", operator_jobcode=employee.employee_jobcode
            )

        assert "不存在" in str(exc_info.value.detail)

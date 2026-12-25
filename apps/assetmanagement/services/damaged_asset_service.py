"""
待报废资产管理服务

提供资产报废申请和审批的业务逻辑。
"""

from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.assetmanagement.audit import AuditLogger
from apps.assetmanagement.models import Asset, AssetOperationLog, DamagedAsset, WasteAsset
from apps.assetmanagement.selectors import (
    AssetSelector,
    DamagedAssetSelector,
    RepairAssetSelector,
)
from apps.assetmanagement.services.operation_log_service import OperationLogService
from apps.assetmanagement.state_machine import AssetFSM, InvalidTransitionError
from apps.notification.models import Notification
from apps.usermanagement.selectors import EmployeeSelector
from core.exceptions import AppValidationError, re_raise_or_map_integrity_error
from utils.update_whitelist import filter_whitelisted_fields


class DamagedAssetService:
    """
    待报废资产管理服务

    提供资产报废申请和审批的业务逻辑。
    """

    @staticmethod
    @transaction.atomic
    def create_damaged_asset(
        damaged_data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> DamagedAsset:
        asset = damaged_data.get("asset_recordcode")
        if not asset:
            raise AppValidationError(detail="缺少资产编码", error_code="MISSING_ASSET_CODE")

        # B12/TOCTOU 修复: 先锁资产行,再在锁内做 RBAC、查重与建记录,并发在资产行锁上串行化
        asset = Asset.objects.select_for_update().get(pk=asset.pk)

        # BEQ-02 行级隔离: 创建前校验目标资产在用户可见范围内(DR-1 失败关闭,
        # user 必填;None 经 ensure_asset_visible → ASSET_NOT_VISIBLE,不再静默跳过)
        AssetSelector.ensure_asset_visible(asset, user)

        if DamagedAssetSelector.exists_by_asset_code(asset.asset_code):
            raise AppValidationError(
                detail=f"资产 {asset.asset_code} 已存在待报废记录", error_code="DUPLICATE_DAMAGED_RECORD"
            )

        damaged_data["asset_recordcode"] = asset
        old_status = asset.asset_current_status
        # 记录申请前状态(审批拒绝时回退依据,业务约束 §三.5;服务端权威,不信任客户端传值)
        damaged_data["original_status"] = old_status

        # 兜底: 锁后仍可能出现的并发唯一冲突映射为业务错误,而非通用 400
        try:
            with transaction.atomic():
                damaged_asset = DamagedAsset.objects.create(**damaged_data)
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(
                exc,
                "asset_recordcode",
                "DUPLICATE_DAMAGED_RECORD",
                f"资产 {asset.asset_code} 已存在待报废记录",
            )

        # 触发 FSM 状态流转: (recycled_pending|broken|repairing|lost) → damaged
        try:
            AssetFSM.to_damaged(asset)
        except InvalidTransitionError as e:
            raise AppValidationError(detail=str(e), error_code="INVALID_STATE_TRANSITION")
        asset.save(update_fields=["asset_current_status", "updated_at"])

        AuditLogger.log_state_change(
            asset=asset,
            from_state=old_status,
            to_state=Asset.AssetStatus.DAMAGED,
            trigger="create_damaged",
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        return damaged_asset  # type: ignore[no-any-return]

    @staticmethod
    @transaction.atomic
    def update_damaged_asset(
        recordcode: str,
        update_data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> DamagedAsset:
        """
        更新待报废记录(select_for_update 防并发覆盖)

        Args:
            recordcode: 待报废记录编码
            update_data: 更新字段(白名单过滤)
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名

        Returns:
            更新后的 DamagedAsset
        """
        damaged_asset = DamagedAssetSelector.get_for_update(recordcode, user=user)
        if not damaged_asset:
            raise AppValidationError(detail="待报废记录不存在", error_code="DAMAGED_RECORD_NOT_FOUND")

        allowed_fields = {"damaged_asset_description", "damaged_date", "damaged_asset_number"}
        update_fields = []
        before_data: dict[str, Any] = {}
        after_data: dict[str, Any] = {}
        for field, value in filter_whitelisted_fields(update_data, allowed_fields, skip_none=True).items():
            before_data[field] = getattr(damaged_asset, field)
            setattr(damaged_asset, field, value)
            after_data[field] = value
            update_fields.append(field)

        if update_fields:
            damaged_asset.save(update_fields=update_fields)
            AuditLogger.log_asset_update(
                asset=damaged_asset.asset_recordcode,
                before_data=before_data,
                after_data=after_data,
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
            )
        return damaged_asset

    @staticmethod
    @transaction.atomic
    def approve_asset_recordcode(
        asset_recordcode_code: str, approver_jobcode: str, operator_name: str, *, user: Any
    ) -> dict[str, Any]:
        """
        审批通过待报废申请

        Returns:
            Dict: 包含damaged_asset和waste_asset的字典
        """
        try:
            damaged_asset = DamagedAssetSelector.get_asset_recordcode_for_update(asset_recordcode_code, user=user)
        except DamagedAsset.DoesNotExist:
            raise AppValidationError(
                detail=f"待报废记录 {asset_recordcode_code} 不存在", error_code="DAMAGED_ASSET_NOT_FOUND"
            ) from None

        if damaged_asset.approval_status != DamagedAsset.ApprovalStatus.PENDING:
            raise AppValidationError(
                detail=f"待报废记录状态为 {damaged_asset.approval_status},不允许审批",
                error_code="INVALID_APPROVAL_STATUS",
            )

        # 更新审批状态(BF-240: 定向写,非审批字段不被全量回写覆盖)
        damaged_asset.approval_status = DamagedAsset.ApprovalStatus.APPROVED
        damaged_asset.approver = EmployeeSelector.get_employee_by_jobcode(approver_jobcode)
        damaged_asset.save(update_fields=["approval_status", "approver", "updated_at"])

        # 创建报废记录
        waste_asset = WasteAsset.objects.create(
            asset_recordcode=damaged_asset.asset_recordcode,
            damaged_recordcode=damaged_asset,
            waste_asset_number=damaged_asset.damaged_asset_number,
            waste_asset_date=timezone.localdate(),  # 【MA-13】CST 日历日
        )

        # 更新资产状态
        asset = Asset.objects.select_for_update().get(pk=damaged_asset.asset_recordcode.pk)  # type: ignore[union-attr]
        try:
            AssetFSM.approve(asset)
        except InvalidTransitionError as e:
            raise AppValidationError(detail=str(e), error_code="INVALID_STATE_TRANSITION")
        asset.save(update_fields=["asset_current_status", "updated_at"])

        # 审计日志
        # 【M-19】报废审批属合规关键流转: 审计写失败必须整体回滚, 不得"批准了但无痕"
        # (方法为 @transaction.atomic, strict 抛出即整单回滚: 单据仍 pending、资产仍 damaged)
        AuditLogger.log_state_change(
            asset=asset,
            from_state=Asset.AssetStatus.DAMAGED,
            to_state=Asset.AssetStatus.SCRAPPED,
            trigger="approve",
            operator_jobcode=approver_jobcode,
            operator_name=operator_name,
            strict=True,
        )

        DamagedAssetService._notify_waste_approved(asset)

        return {
            "damaged_asset": damaged_asset,
            "waste_asset": waste_asset,
        }

    @staticmethod
    def _notify_waste_approved(asset: Asset) -> None:
        """P1-8 通知:审批通过 → 事务提交后发给资产所属部门所有 dept_manager(B6)"""
        from apps.notification.helpers import send_notification_on_commit

        send_notification_on_commit(
            asset=asset,
            notification_type=Notification.NotificationType.APPROVAL,
            title="待报废审批通过",
            message=f"资产 {asset.asset_code} 的报废申请已审批通过",
            priority=Notification.Priority.HIGH,
            related_url=f"/main/assetdetails/{asset.asset_code}",
        )

    @staticmethod
    def _resolve_revert_target(
        damaged_asset: DamagedAsset,
        asset: Asset,
        operator_jobcode: str | None,
        operator_name: str | None,
    ) -> str | None:
        """M-03: reject/cancel 回退目标解析。

        original_status=repairing 但无进行中维修记录的存量搁浅单(fail_repair 历史写点)
        自愈回 broken(可重新送修),并留 [M03-HEAL] 业务日志供上线后核销;
        有进行中维修记录的合法单据(维修中直接申请报废)保持 repairing。
        """
        original_status = damaged_asset.original_status
        if original_status != Asset.AssetStatus.REPAIRING:
            return original_status
        if RepairAssetSelector.has_in_progress_repair(asset):
            return original_status
        OperationLogService.log_operation(
            asset_code=asset.asset_code,
            operation_type=AssetOperationLog.OperationType.STATE_CHANGE,
            description=(
                "[M03-HEAL] 历史待报废单回退目标自愈: original_status=repairing -> broken "
                "(无进行中维修记录, 回 repairing 将滞留)"
            ),
            asset_name=asset.asset_name,
            asset_specification=asset.asset_specification,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return Asset.AssetStatus.BROKEN.value

    @staticmethod
    @transaction.atomic
    def reject_asset_recordcode(
        asset_recordcode_code: str, approver_jobcode: str, operator_name: str, *, user: Any
    ) -> DamagedAsset:
        """
        审批拒绝待报废申请

        Args:
            asset_recordcode_code: 资产recordcode
            approver_jobcode: 审批人工号
            operator_name: 审批人姓名

        Returns:
            DamagedAsset: 更新后的待报废记录
        """
        try:
            damaged_asset = DamagedAssetSelector.get_asset_recordcode_for_update(asset_recordcode_code, user=user)
        except DamagedAsset.DoesNotExist:
            raise AppValidationError(
                detail=f"待报废记录 {asset_recordcode_code} 不存在", error_code="DAMAGED_ASSET_NOT_FOUND"
            ) from None

        if damaged_asset.approval_status != DamagedAsset.ApprovalStatus.PENDING:
            raise AppValidationError(
                detail=f"待报废记录状态为 {damaged_asset.approval_status},不允许审批",
                error_code="INVALID_APPROVAL_STATUS",
            )

        # 更新审批状态(BF-240: 定向写,非审批字段不被全量回写覆盖)
        damaged_asset.approval_status = DamagedAsset.ApprovalStatus.REJECTED
        damaged_asset.approver = EmployeeSelector.get_employee_by_jobcode(approver_jobcode)
        damaged_asset.save(update_fields=["approval_status", "approver", "updated_at"])

        # 根据 original_status 回退状态(业务约束 §三.5: 审批拒绝回退申请前状态)
        asset = Asset.objects.select_for_update().get(pk=damaged_asset.asset_recordcode.pk)  # type: ignore[union-attr]
        old_status = asset.asset_current_status
        try:
            AssetFSM.reject_to_original(
                asset,
                DamagedAssetService._resolve_revert_target(damaged_asset, asset, approver_jobcode, operator_name),
            )
        except InvalidTransitionError as e:
            raise AppValidationError(detail=str(e), error_code="INVALID_STATE_TRANSITION")
        asset.save(update_fields=["asset_current_status", "updated_at"])

        # 审计日志
        AuditLogger.log_state_change(
            asset=asset,
            from_state=old_status,
            to_state=asset.asset_current_status,
            trigger="reject",
            operator_jobcode=approver_jobcode,
            operator_name=operator_name,
        )

        # P1-8 通知:审批拒绝 → 事务提交后发给资产所属部门所有 dept_manager(B6)
        from apps.notification.helpers import send_notification_on_commit

        send_notification_on_commit(
            asset=asset,
            notification_type=Notification.NotificationType.APPROVAL,
            title="待报废审批拒绝",
            message=f"资产 {asset.asset_code} 的报废申请已被拒绝",
            priority=Notification.Priority.MEDIUM,
            related_url=f"/main/assetdetails/{asset.asset_code}",
        )

        # [HALT] 软删除待报废记录: 释放唯一槽位便于重新申请(方案X;审批人/拒绝理由仍保留于 tombstone)
        damaged_asset.delete()

        return damaged_asset

    @staticmethod
    @transaction.atomic
    def cancel_asset_recordcode(
        asset_recordcode_code: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> None:
        """
        取消待报废申请

        【B-47 后续·提交 2】user 改 kw-only 必填(*, user: Any,置于 operator_name 之后,
        前置参数形态不变)——经 get_asset_recordcode_for_update(同为必填)传导部门行级隔离,
        忘传即 TypeError 当场暴露,杜绝 fail-open 静默放行。

        Args:
            asset_recordcode_code: 资产recordcode
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名
            user: 请求用户(必填 kw-only,启用部门行级隔离)
        """
        try:
            damaged_asset = DamagedAssetSelector.get_asset_recordcode_for_update(asset_recordcode_code, user=user)
        except DamagedAsset.DoesNotExist:
            raise AppValidationError(
                detail=f"待报废记录 {asset_recordcode_code} 不存在", error_code="DAMAGED_ASSET_NOT_FOUND"
            ) from None

        if damaged_asset.approval_status != DamagedAsset.ApprovalStatus.PENDING:
            raise AppValidationError(
                detail=f"待报废记录状态为 {damaged_asset.approval_status},不允许取消",
                error_code="INVALID_APPROVAL_STATUS",
            )

        # 软删除待报废记录
        damaged_asset.delete()

        # 恢复资产状态(按申请前状态回退,与 reject 一致)
        asset = Asset.objects.select_for_update().get(pk=damaged_asset.asset_recordcode.pk)  # type: ignore[union-attr]
        old_status = asset.asset_current_status
        try:
            AssetFSM.cancel_damaged(
                asset,
                original_status=DamagedAssetService._resolve_revert_target(
                    damaged_asset, asset, operator_jobcode, operator_name
                ),
            )
        except InvalidTransitionError as e:
            raise AppValidationError(detail=str(e), error_code="INVALID_STATE_TRANSITION")
        asset.save(update_fields=["asset_current_status", "updated_at"])

        # 审计日志
        AuditLogger.log_state_change(
            asset=asset,
            from_state=old_status,
            to_state=asset.asset_current_status,
            trigger="cancel",
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

    @staticmethod
    def batch_delete_asset_recordcodes(
        asset_recordcodes: list[str],
        operator_jobcode: str | None,
        operator_name: str | None,
        *,
        user: Any,
    ) -> dict[str, Any]:
        """
        批量取消待报废申请(DR-1 收敛: 循环框架复用 BatchOperationMixin)

        【契约变更说明】原 View 手写循环将 AppValidationError 写死为 VALIDATION_ERROR;
        迁移后透传 e.error_code(如 DAMAGED_ASSET_NOT_FOUND)。前端已确认无 error_code
        分支消费(见 project-audit-report/evidence/b5-frontend-error-code-search.md)。
        """
        from core.batch_mixins import BatchOperationMixin

        def _delete_one(asset_recordcode_code: str) -> None:
            DamagedAssetService.cancel_asset_recordcode(
                asset_recordcode_code,
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
                user=user,
            )

        return BatchOperationMixin.batch_delete_execute(asset_recordcodes, _delete_one)

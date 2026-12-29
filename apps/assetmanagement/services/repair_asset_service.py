"""
维修资产管理服务 - 提供资产维修的统一业务逻辑,防止通过不同入口创建重复维修记录。

维修状态流转的唯一实现,AssetViewSet 的 repair/repair-done/repair-failed
action 与 RepairAssetViewSet 的 create 均委托本服务,禁止绕过。

Class:
  - RepairAssetService: 维修资产管理服务
    - create_repair_asset: 创建维修记录(触发 broken→repairing 状态流转)
    - complete_repair: 完成维修(触发 repairing→recycled_pending 状态流转)
    - fail_repair: 维修失败(触发 repairing→damaged 状态流转)

调用链:
  View -> RepairAssetService -> AssetFSM/EmployeeSelector/RepairAsset
  本模块依赖 -> Asset, RepairAsset, DamagedAsset, AssetFSM, AuditLogger
"""

import logging
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.assetmanagement.audit import AuditLogger
from apps.assetmanagement.models import Asset, AssetOperationLog, DamagedAsset, RepairAsset
from apps.assetmanagement.selectors import AssetSelector, DamagedAssetSelector, RepairAssetSelector
from apps.assetmanagement.services.operation_log_service import OperationLogService
from apps.assetmanagement.state_machine import AssetFSM, InvalidTransitionError
from apps.notification.models import Notification
from apps.usermanagement.models import Employee
from apps.usermanagement.selectors import EmployeeSelector
from core.exceptions import AppValidationError, re_raise_or_map_integrity_error
from core.locks import lock_row_or_409
from core.pii import mask_login_identifier


logger = logging.getLogger(__name__)


class RepairAssetService:
    """
    维修资产管理服务

    统一封装维修记录的创建、完成、失败逻辑,
    防止通过不同入口创建重复的 in_progress 维修记录。
    """

    @staticmethod
    def _lock_asset_for_repair(
        asset_code: str,
        operator_jobcode: str,
        *,
        user: Any,
    ) -> tuple[Asset, Employee | None]:
        """锁定资产 + 行级隔离校验 + 幂等校验 + 获取操作人"""
        # AC-65: 捕获锁超时,返回 409 Conflict (DR-1 收敛至 core.locks.lock_row_or_409)
        asset = lock_row_or_409(Asset.objects.select_for_update(), asset_code=asset_code)

        # BEQ-02 行级隔离: 送修前校验目标资产在用户可见范围内(锁内校验, DR-1 失败关闭,
        # user 必填;None 经 ensure_asset_visible → ASSET_NOT_VISIBLE,不再静默跳过)
        AssetSelector.ensure_asset_visible(asset, user)

        # L1-3 防重复校验:检查是否已有 in_progress 维修记录
        # 【BF-260 6-3①】DR-1 收敛至 RepairAssetSelector.has_in_progress_repair 单源——
        # 经 SoftDeleteManager 核验两者语义等价（objects 隐式过滤 is_deleted=False，
        # Selector 显式条件冗余），零行为变更；IntegrityError :241-249 兜底保留为
        # 「软删 in_progress 占用唯一槽位」有意边界（uniq_active_repair_per_asset 条件不含 is_deleted）。
        if RepairAssetSelector.has_in_progress_repair(asset):
            logger.warning(f"重复送修被拒绝: asset={asset_code}, operator={mask_login_identifier(operator_jobcode)}")
            raise AppValidationError(
                detail=f"资产 {asset_code} 已有进行中的维修记录,不可重复送修",
                error_code="DUPLICATE_REPAIR_IN_PROGRESS",
            )

        operator = None
        if operator_jobcode:
            operator = EmployeeSelector.get_employee_by_jobcode(operator_jobcode)

        return asset, operator

    @staticmethod
    def _execute_repair_transition(
        asset: Asset,
        repair_reason: str,
        operator_jobcode: str,
    ) -> str:
        """FSM 状态转换 (broken → repairing) + 审计日志"""
        from_state = asset.asset_current_status
        try:
            AssetFSM.repair(asset)
        except InvalidTransitionError as e:
            raise AppValidationError(detail=str(e), error_code="INVALID_STATE_TRANSITION")
        asset.save(update_fields=["asset_current_status", "updated_at"])

        # AC-61: 记录状态变更日志

        AuditLogger.log_state_change(
            asset=asset,
            from_state=from_state,
            to_state=Asset.AssetStatus.REPAIRING,
            trigger="repair",
            operator_jobcode=operator_jobcode,
        )
        return from_state

    @staticmethod
    def _ensure_repairing(asset: Asset, target_state: Asset.AssetStatus) -> None:
        """完成/失败共同前置: 资产必须处于 repairing,否则 400(INVALID_STATE_TRANSITION)拦截

        仅靠 FSM 表校验不足: 部分源状态到目标态存在合法边(如 damaged→recycled_pending),
        会静默错转;前置断言拦下后 FSM 调用异常不可达。
        """
        if asset.asset_current_status != Asset.AssetStatus.REPAIRING:
            raise AppValidationError(
                detail=f"状态转换不合法: {asset.asset_current_status} → {target_state.value}",
                error_code="INVALID_STATE_TRANSITION",
            )

    @staticmethod
    def _ensure_no_active_damaged(asset: Asset) -> None:
        """【BF-252/2.3】建待报废单前查重: 与 create_damaged_asset 同构的预检(DR-3 同口径)。

        资产行锁内仍可能命中存量脏数据(绕过 Service 直建)或旁路并发, 预检拦截为
        业务错误 DUPLICATE_DAMAGED_RECORD, 而非建单时裸 IntegrityError/500。
        查重入口用 exists_by_asset_code(与 damaged_asset_service 同款通用入口;
        has_active_record 为删除守卫 DR-1 唯一入口, 不得复用)。
        """
        if DamagedAssetSelector.exists_by_asset_code(asset.asset_code):
            raise AppValidationError(
                detail=f"资产 {asset.asset_code} 已存在待报废记录", error_code="DUPLICATE_DAMAGED_RECORD"
            )

    @staticmethod
    def _create_damaged_record_on_failure(asset: Asset) -> None:
        """【BF-252/2.3】维修失败建待报废单(M-03: original_status 记送修前状态 broken)。

        内层 transaction.atomic() 保存点: 映射抛错后外层 fail_repair 事务可干净回滚,
        不产生半状态; 预检与插入之间的并发窗口由唯一约束 uq_damaged_asset_active_asset
        兜底, IntegrityError 映射为业务错误(与 damaged_asset_service 完全同构)。
        """
        try:
            with transaction.atomic():
                DamagedAsset.objects.create(
                    asset_recordcode=asset,
                    damaged_asset_number=1,
                    original_status=Asset.AssetStatus.BROKEN,
                )
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(
                exc,
                "asset_recordcode",
                "DUPLICATE_DAMAGED_RECORD",
                f"资产 {asset.asset_code} 已存在待报废记录",
            )

    @staticmethod
    def _log_repair_audit(
        asset: Asset,
        operator_jobcode: str,
        operator_name: str,
        repair_reason: str,
    ) -> None:
        """记录操作日志"""
        OperationLogService.log_operation(
            asset_code=asset.asset_code,
            operation_type=AssetOperationLog.OperationType.REPAIR,
            description=f"Asset sent for repair: {repair_reason}",
            asset_name=asset.asset_name,
            asset_specification=asset.asset_specification,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

    @staticmethod
    def _write_complete_log(
        asset: Asset,
        operator_jobcode: str,
        operator_name: str,
    ) -> None:
        """记录维修完成操作日志"""
        OperationLogService.log_operation(
            asset_code=asset.asset_code,
            operation_type=AssetOperationLog.OperationType.REPAIR_DONE,
            description="Repair completed, asset moved to recycled_pending",
            asset_name=asset.asset_name,
            asset_specification=asset.asset_specification,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

    @staticmethod
    def _send_complete_notification(asset: Asset) -> None:
        """维修完成通知(事务提交后执行)"""
        from apps.notification.helpers import send_notification_on_commit

        send_notification_on_commit(
            asset=asset,
            notification_type=Notification.NotificationType.STATUS_CHANGE,
            title="资产维修完成通知",
            message=f"资产 {asset.asset_code} 维修已完成,已转入待发放状态",
            priority=Notification.Priority.MEDIUM,
            related_url=f"/main/assetdetails/{asset.asset_code}",
        )

    @staticmethod
    @transaction.atomic
    def create_repair_asset(
        asset_code: str,
        repair_reason: str,
        repair_date: str,
        repair_description: str = "",
        operator_jobcode: str = "",
        operator_name: str = "",
        *,
        user: Any,
    ) -> RepairAsset:
        """
        创建维修记录(送修资产: broken → repairing)

        包含防重复校验:同一资产不允许存在多条 in_progress 维修记录。
        """
        asset, operator = RepairAssetService._lock_asset_for_repair(
            asset_code,
            operator_jobcode,
            user=user,
        )

        RepairAssetService._execute_repair_transition(
            asset,
            repair_reason,
            operator_jobcode,
        )

        try:
            with transaction.atomic():
                repair_record = RepairAsset.objects.create(
                    asset_recordcode=asset,
                    repair_date=repair_date,
                    repair_reason=repair_reason,
                    repair_description=repair_description or None,
                    operator_employee=operator,
                    physical_grade_before=asset.physical_grade,
                )
        except IntegrityError as exc:
            # M-RC-02 兜底:行锁串行化后的漏网并发(理论上不可达,防 500),
            # 唯一约束 uniq_active_repair_per_asset 冲突映射为业务 4xx
            re_raise_or_map_integrity_error(
                exc,
                "uniq_active_repair_per_asset",
                "DUPLICATE_REPAIR_IN_PROGRESS",
                f"资产 {asset_code} 已有进行中的维修记录,不可重复送修",
            )

        RepairAssetService._log_repair_audit(
            asset,
            operator_jobcode,
            operator_name,
            repair_reason,
        )

        return repair_record  # type: ignore[no-any-return]

    @staticmethod
    @transaction.atomic
    def complete_repair(
        asset_code: str,
        actual_return_date: str = "",
        physical_grade_after: str = "",
        operator_jobcode: str = "",
        operator_name: str = "",
    ) -> RepairAsset:
        """维修完成: repairing → recycled_pending"""
        # F-P2-8: 锁超时收敛至核心助手(行为增强: complete_repair 新增 409 ASSET_LOCKED)
        asset = lock_row_or_409(Asset.objects.select_for_update(), asset_code=asset_code)

        # 【BF-260 6-3 残余】谓词下沉 RepairAssetSelector.get_in_progress_repair 单源
        repair_record = RepairAssetSelector.get_in_progress_repair(asset)
        if not repair_record:
            raise AppValidationError(detail="该资产没有进行中的维修记录", error_code="NO_IN_PROGRESS_REPAIR")

        # [BF-095/M-6] 维修后成色枚举校验：Django save() 不强制 choices，必须在写库前拦截。
        # fail-fast 置于状态流转之前，非法值不触发 repairing→recycled_pending 迁移。
        if physical_grade_after and physical_grade_after not in Asset.PhysicalGrade.values:
            raise AppValidationError(
                detail=f"无效的物理成色: {physical_grade_after}，合法值: {', '.join(Asset.PhysicalGrade.values)}",
                error_code="INVALID_PHYSICAL_GRADE",
            )

        # 完成维修前置: 拦下非 repairing 资产,详见 _ensure_repairing
        RepairAssetService._ensure_repairing(asset, Asset.AssetStatus.RECYCLED_PENDING)

        from_state = asset.asset_current_status
        AssetFSM.repair_done(asset)
        if physical_grade_after:
            asset.physical_grade = physical_grade_after
        asset.save(update_fields=["asset_current_status", "physical_grade", "updated_at"])

        repair_record.repair_status = RepairAsset.RepairStatus.COMPLETED
        repair_record.actual_return_date = actual_return_date or timezone.localdate()  # 【MA-13】CST 日历日
        repair_record.physical_grade_after = physical_grade_after or None
        repair_record.save(update_fields=["repair_status", "actual_return_date", "physical_grade_after", "updated_at"])

        RepairAssetService._write_complete_log(asset, operator_jobcode, operator_name)

        # AC-61: 记录状态变更日志

        AuditLogger.log_state_change(
            asset=asset,
            from_state=from_state,
            to_state=Asset.AssetStatus.RECYCLED_PENDING,
            trigger="repair_done",
            operator_jobcode=operator_jobcode,
        )

        RepairAssetService._send_complete_notification(asset)

        return repair_record

    @staticmethod
    @transaction.atomic
    def fail_repair(
        asset_code: str,
        operator_jobcode: str = "",
        operator_name: str = "",
    ) -> RepairAsset:
        """维修失败: repairing → damaged"""
        # F-P2-8: 锁超时收敛至核心助手(行为增强: fail_repair 新增 409 ASSET_LOCKED)
        asset = lock_row_or_409(Asset.objects.select_for_update(), asset_code=asset_code)

        # 【BF-260 6-3 残余】谓词下沉 RepairAssetSelector.get_in_progress_repair 单源
        repair_record = RepairAssetSelector.get_in_progress_repair(asset)
        if not repair_record:
            raise AppValidationError(detail="该资产没有进行中的维修记录", error_code="NO_IN_PROGRESS_REPAIR")

        # 维修失败前置: 拦下非 repairing 资产,详见 _ensure_repairing
        RepairAssetService._ensure_repairing(asset, Asset.AssetStatus.DAMAGED)
        # 【BF-252/2.3】建单前查重(fail-fast, 无审计/通知副作用): 存量脏数据/旁路并发拦截
        RepairAssetService._ensure_no_active_damaged(asset)

        from_state = asset.asset_current_status
        AssetFSM.repair_failed(asset)
        asset.save(update_fields=["asset_current_status", "updated_at"])

        # AC-61: 记录状态变更日志

        AuditLogger.log_state_change(
            asset=asset,
            from_state=from_state,
            to_state=Asset.AssetStatus.DAMAGED,
            trigger="repair_failed",
            operator_jobcode=operator_jobcode,
        )

        repair_record.repair_status = RepairAsset.RepairStatus.FAILED
        repair_record.save(update_fields=["repair_status", "updated_at"])

        # M-03 建单口径与并发兜底收口至 helper(查重预检见 _ensure_no_active_damaged 调用点)
        RepairAssetService._create_damaged_record_on_failure(asset)

        OperationLogService.log_operation(
            asset_code=asset.asset_code,
            operation_type=AssetOperationLog.OperationType.REPAIR_FAILED,
            description="Repair failed, asset moved to damaged",
            asset_name=asset.asset_name,
            asset_specification=asset.asset_specification,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        # 维修失败通知(事务提交后执行)
        from apps.notification.helpers import send_notification_on_commit

        send_notification_on_commit(
            asset=asset,
            notification_type=Notification.NotificationType.STATUS_CHANGE,
            title="资产维修失败通知",
            message=f"资产 {asset.asset_code} 维修失败,已转入待报废状态",
            priority=Notification.Priority.HIGH,
            related_url=f"/main/assetdetails/{asset.asset_code}",
        )

        return repair_record

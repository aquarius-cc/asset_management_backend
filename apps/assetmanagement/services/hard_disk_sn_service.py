"""
硬盘序列号服务

提供硬盘序列号的创建、更新、删除、批量保存等业务逻辑。
"""

from typing import Any

from django.db import IntegrityError, transaction

from apps.assetmanagement.audit import AuditLogger
from apps.assetmanagement.models import Asset, HardDiskSN
from apps.assetmanagement.selectors import AssetSelector, HardDiskSNSelector
from core.batch_mixins import ensure_batch_size
from core.constants import MAX_BATCH_SIZE
from core.exceptions import AppValidationError, re_raise_or_map_integrity_error


class HardDiskSNService:
    """
    硬盘序列号业务服务

    采用"先验证后执行"策略,所有校验通过后才执行数据库操作。
    使用数据库事务确保批量操作的原子性。
    """

    @staticmethod
    @transaction.atomic
    def create(
        data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> HardDiskSN:
        """
        创建单条硬盘记录
        - 校验序列号唯一性
        - 校验关联资产存在
        - user 必填,校验目标资产行级可见性(B12/M-RC-04, 与 batch_save 同一实现;
          【B-47 后续·提交 3】原 `if user is not None and asset_recordcode` 双条件守卫
          收口为两段式:① 输入校验——asset_recordcode 缺失显式抛 MISSING_ASSET_RECORDCODE
          (FK 列 NOT NULL,防落 DB 完整性异常被按错误字段映射);② 用户守卫删除,无条件
          _resolve_asset 行级隔离(user=None 经提交 1 机制层失败关闭)
        """
        sn_code = data.get("harddisk_sn_code", "").strip()
        if not sn_code:
            raise AppValidationError(detail="硬盘序列号不能为空", error_code="MISSING_SN_CODE")

        # [批次4/G5] FK 反序列化产物可能是 Asset 对象, 归一化为 recordcode 字符串后再校验可见性（_normalize_asset_ref 单源）
        asset_recordcode = HardDiskSNService._normalize_asset_ref(data.get("asset_recordcode"))
        # 两段式①: 输入校验——asset_recordcode 缺失(FK 列 NOT NULL)显式业务错误,防落 DB 完整性异常
        if not asset_recordcode:
            raise AppValidationError(detail="关联资产不能为空", error_code="MISSING_ASSET_RECORDCODE")
        # 两段式②: 用户守卫删除,无条件行级隔离(失败关闭)
        HardDiskSNService._resolve_asset(asset_recordcode, user=user)

        if HardDiskSNSelector.exists_by_sn_code(sn_code):
            raise AppValidationError(
                detail=f"序列号 {sn_code} 已存在",
                error_code="DUPLICATE_SN_CODE",
            )

        try:
            with transaction.atomic():
                harddisk = HardDiskSN.objects.create(**data)
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(exc, "harddisk_sn_code", "DUPLICATE_SN_CODE", f"序列号 {sn_code} 已存在")

        AuditLogger.log_asset_update(
            asset=harddisk.asset_recordcode,
            before_data={},
            after_data=data,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        return harddisk  # type: ignore[no-any-return]

    @staticmethod
    @transaction.atomic
    def update(
        recordcode: str,
        update_data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> HardDiskSN:
        """
        更新硬盘记录
        - 若修改序列号,校验新唯一性
        - [批次2/M8] user 必填(B12): 跨资产改挂守卫(口径对齐 batch_save)
        """
        harddisk = HardDiskSNSelector.get_by_recordcode(recordcode)
        if not harddisk:
            raise AppValidationError(detail="硬盘记录不存在", error_code="HARD_DISK_NOT_FOUND")

        # [批次2/M8] 跨资产改挂守卫(B2 固定位置: get_by_recordcode 之后、SN 唯一性之前)
        HardDiskSNService._validate_asset_rebind(harddisk, update_data, user=user)

        new_sn = update_data.get("harddisk_sn_code")
        if new_sn and new_sn.strip() != harddisk.harddisk_sn_code:
            if HardDiskSNSelector.exists_by_sn_code(new_sn.strip()):
                raise AppValidationError(
                    detail=f"序列号 {new_sn} 已存在",
                    error_code="DUPLICATE_SN_CODE",
                )
            update_data["harddisk_sn_code"] = new_sn.strip()

        before_data = {key: getattr(harddisk, key) for key in update_data.keys()}

        for key, value in update_data.items():
            setattr(harddisk, key, value)
        try:
            with transaction.atomic():
                harddisk.save()
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(
                exc,
                "harddisk_sn_code",
                "DUPLICATE_SN_CODE",
                f"序列号 {new_sn or harddisk.harddisk_sn_code} 已存在",
            )

        AuditLogger.log_asset_update(
            asset=harddisk.asset_recordcode,
            before_data=before_data,
            after_data=update_data,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        return harddisk

    @staticmethod
    @transaction.atomic
    def delete(recordcode: str, operator_jobcode: str | None = None, operator_name: str | None = None) -> None:
        """软删除硬盘记录"""
        harddisk = HardDiskSNSelector.get_by_recordcode(recordcode)
        if not harddisk:
            raise AppValidationError(detail="硬盘记录不存在", error_code="HARD_DISK_NOT_FOUND")

        AuditLogger.log_asset_delete(
            asset_code=harddisk.asset_recordcode.asset_code if harddisk.asset_recordcode else None,  # type: ignore[arg-type]
            asset_name=harddisk.asset_recordcode.asset_name if harddisk.asset_recordcode else None,  # type: ignore[arg-type]
            asset=harddisk.asset_recordcode,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        harddisk.delete()

    @staticmethod
    @transaction.atomic
    def batch_save(asset_recordcode: str, disks: list[dict[str, Any]], *, user: Any) -> dict[str, Any]:
        """
        批量保存硬盘(资产入库时调用)
        - 有 recordcode → 更新(仅应用显式提供的字段,禁止跨资产改挂)
        - 无 recordcode → 创建(序列号必填)
        - 校验资产存在、目标硬盘存在且归属一致、序列号唯一性
        - user 必填(B12): 行级隔离,目标资产不可见时报 ASSET_NOT_FOUND
        """
        HardDiskSNService._validate_payload(disks)
        asset = HardDiskSNService._resolve_asset(asset_recordcode, user=user)
        rcs = [rc for rc in (disk.get("recordcode") for disk in disks) if rc]
        targets = HardDiskSNService._resolve_targets(asset, rcs)
        HardDiskSNService._validate_sn_presence(disks)
        HardDiskSNService._check_duplicates(disks, targets)
        try:
            with transaction.atomic():
                created, updated = HardDiskSNService._apply_disks(asset, targets, disks)
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(
                exc, "harddisk_sn_code", "DUPLICATE_SN_CODE", "序列号重复,可能已被并发写入,请刷新后重试"
            )

        return {
            "created": created,
            "updated": updated,
            "total": len(disks),
            "asset_recordcode": asset_recordcode,
        }

    @staticmethod
    def _validate_payload(disks: list[dict[str, Any]]) -> None:
        """校验批次规模与空列表"""
        ensure_batch_size(len(disks), MAX_BATCH_SIZE, "批量保存")
        if not disks:
            raise AppValidationError(detail="硬盘列表不能为空", error_code="EMPTY_DISKS")

    @staticmethod
    def _resolve_asset(asset_recordcode: str, *, user: Any) -> Asset:
        """解析资产,不存在/不可见时抛错(B12 行级隔离)"""
        asset = AssetSelector.get_asset_by_recordcode(asset_recordcode, user=user)
        if asset is None:
            raise AppValidationError(
                detail=f"资产 recordcode '{asset_recordcode}' 不存在",
                error_code="ASSET_NOT_FOUND",
            )
        return asset

    @staticmethod
    def _normalize_asset_ref(ref: Any) -> str | None:
        """FK 引用归一（DR-1 单源，对齐 M5 _resolve_parent_asset_type 先例）。

        None → None；Asset 实例 → getattr(recordcode, None)（recordcode 可空，
        空实例无法被跨资产解析，调用方按不可见目标语义走 ASSET_NOT_FOUND）；
        其余（字符串等）→ str(ref)。
        """
        if ref is None:
            return None
        if isinstance(ref, Asset):
            return getattr(ref, "recordcode", None)
        return str(ref)

    @staticmethod
    def _reject_foreign_asset(bound_rc: str | None, target_rc: str | None, *, detail: str) -> None:
        """禁止跨资产改挂守卫单源（DR-1，PATCH 与 batch_save 共用）。

        bound_rc == target_rc → 立即 return（同资产放行，不校验可见性）；
        否则抛 ASSET_MISMATCH，detail 由调用方传入（保留两种既有文案，
        前端只消费 error_code，契约不受影响）。
        """
        if bound_rc == target_rc:
            return
        raise AppValidationError(detail=detail, error_code="ASSET_MISMATCH")

    @staticmethod
    def _validate_asset_rebind(harddisk: HardDiskSN, update_data: dict[str, Any], *, user: Any) -> None:
        """[批次2/M8] 单条 PATCH 禁跨资产改挂(B2 固定五步)。

        1. 未提供 asset_recordcode → 放行(不改挂,同资产改其他字段零回归);
        2. ref is None → 拒清空(禁止硬盘脱离资产,ASSET_MISMATCH);
        3. 归一 new_rc(_normalize_asset_ref:实例→recordcode/字符串原样);
        4. 同资产(new_rc==old_rc) → 放行、不校验可见性(保持现行为);
        5. 跨资产 → _resolve_asset(new) 先行(不可见/不存在 ASSET_NOT_FOUND,B12)
           再拒 ASSET_MISMATCH(_reject_foreign_asset 单源,与 _resolve_targets 共用)。
        """
        old_rc = harddisk.asset_recordcode_id
        if "asset_recordcode" not in update_data:
            return  # 步骤 1: 未提供 FK = 不改挂 → 放行
        ref = update_data["asset_recordcode"]
        if ref is None:
            raise AppValidationError(detail="禁止清空硬盘所属资产", error_code="ASSET_MISMATCH")  # 步骤 2
        # [批次4/G5] recordcode 归一走 _normalize_asset_ref 单源（Asset.recordcode 可空 →
        # getattr 模式 + 空值守卫；空 recordcode 实例无法被跨资产解析，按不可见目标语义走 ASSET_NOT_FOUND）
        new_rc = HardDiskSNService._normalize_asset_ref(ref)
        if not new_rc:
            raise AppValidationError(detail="目标资产 recordcode 不存在", error_code="ASSET_NOT_FOUND")
        if new_rc == old_rc:
            return  # 步骤 4: 同资产 → 放行、不校验可见性
        # 步骤 5: 跨资产 → 目标可见性先行(不可见 ASSET_NOT_FOUND)→ 拒跨资产(ASSET_MISMATCH 单源)
        HardDiskSNService._resolve_asset(new_rc, user=user)
        HardDiskSNService._reject_foreign_asset(old_rc, new_rc, detail="禁止跨资产改挂硬盘")

    @staticmethod
    def _resolve_targets(asset: Asset, rcs: list[str]) -> dict[str, HardDiskSN]:
        """批量解析目标硬盘,校验存在性与资产归属"""
        targets = HardDiskSNSelector.get_by_recordcodes(rcs)
        missing = [rc for rc in rcs if rc not in targets]
        if missing:
            raise AppValidationError(
                detail=f"硬盘记录不存在: {', '.join(missing)}",
                error_code="HARD_DISK_NOT_FOUND",
            )
        for target in targets.values():
            HardDiskSNService._reject_foreign_asset(
                target.asset_recordcode_id,
                asset.recordcode,
                detail=f"硬盘 {target.harddisk_sn_code} 属于其他资产,禁止批量跨资产修改",
            )
        return targets

    @staticmethod
    def _validate_sn_presence(disks: list[dict[str, Any]]) -> None:
        """创建盘必须提供非空序列号"""
        for disk in disks:
            if not disk.get("recordcode") and not disk.get("harddisk_sn_code", "").strip():
                raise AppValidationError(detail="硬盘序列号不能为空", error_code="MISSING_SN_CODE")

    @staticmethod
    def _check_duplicates(disks: list[dict[str, Any]], targets: dict[str, HardDiskSN]) -> None:
        """序列号唯一性预检,更新盘回传自身 SN 时豁免"""
        sn_codes = [
            disk.get("harddisk_sn_code", "").strip() for disk in disks if disk.get("harddisk_sn_code", "").strip()
        ]
        existing = HardDiskSNSelector.get_existing_sn_codes(sn_codes)
        duplicates = []
        for disk in disks:
            sn = disk.get("harddisk_sn_code", "").strip()
            if not sn:
                continue
            rc = disk.get("recordcode")
            target = targets.get(rc) if rc else None
            if target is not None and sn == target.harddisk_sn_code:
                continue
            if sn in existing:
                duplicates.append(sn)
        if duplicates:
            raise AppValidationError(
                detail=f"序列号重复: {', '.join(duplicates)}",
                error_code="DUPLICATE_SN_CODE",
            )

    @staticmethod
    def _apply_disks(asset: Asset, targets: dict[str, HardDiskSN], disks: list[dict[str, Any]]) -> tuple[int, int]:
        """执行磁盘写入,返回 (created, updated)"""
        created_count = 0
        updated_count = 0
        for disk in disks:
            disk_data = dict(disk)
            rc = disk_data.pop("recordcode", None)
            if rc:
                obj = targets[rc]
                if "harddisk_sn_code" in disk_data:
                    disk_data["harddisk_sn_code"] = disk_data["harddisk_sn_code"].strip()
                for key, value in disk_data.items():
                    setattr(obj, key, value)
                obj.save()
                updated_count += 1
            else:
                disk_data["harddisk_sn_code"] = disk_data["harddisk_sn_code"].strip()
                disk_data["asset_recordcode"] = asset
                HardDiskSN.objects.create(**disk_data)
                created_count += 1
        return created_count, updated_count

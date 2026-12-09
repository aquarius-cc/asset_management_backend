"""
资产类型管理服务

提供资产类型管理的业务逻辑。

树形关联设计(方案 D):
- 使用 parent FK 存储父子关系
- 使用 path 字段存储物化路径,加速子孙查询
"""

import copy
from typing import Any

from django.db import IntegrityError, transaction

from apps.assetmanagement.constants import ASSET_TYPE_UPDATE_ALLOWED_FIELDS
from apps.assetmanagement.models import MAX_ASSET_TYPE_LEVEL, AssetType  # type: ignore[attr-defined]
from apps.assetmanagement.selectors import AssetSelector, AssetTypeSelector
from core.audit_service import GenericAuditService
from core.batch_mixins import BatchOperationMixin, ensure_batch_size
from core.constants import MAX_BATCH_SIZE
from core.exceptions import AppValidationError, match_integrity_error_rules, re_raise_or_map_integrity_error


def _resolve_parent_asset_type(asset_type_data: dict[str, Any]) -> AssetType | None:
    """解析父类型: 支持 parent_type_code(业务编码)、parent(recordcode 字符串)或 parent(实例)

    [批次2/M5] DRF to_field 外键 → SlugRelatedField，validated_data["parent"] 是 AssetType
    实例（非 recordcode 字符串）；旧实现 filter(recordcode=实例) 字符串化后匹配不到 →
    创建子级必然失败（PARENT_ASSET_TYPE_NOT_FOUND）。实例分支：活跃实例直接采用、
    软删实例拒为父；recordcode 字符串分支保持既有语义（批量创建走 parent_type_code）。
    """
    parent = None
    parent_type_code = asset_type_data.pop("parent_type_code", None)
    parent_rc = asset_type_data.pop("parent", None)

    if parent_type_code:
        parent = AssetTypeSelector.get_asset_type_by_code(parent_type_code)
        if not parent:
            raise AppValidationError(
                detail=f"父级类型 {parent_type_code} 不存在", error_code="PARENT_ASSET_TYPE_NOT_FOUND"
            )
    elif parent_rc is not None:
        if isinstance(parent_rc, AssetType):
            # [批次2/M5] SlugRelatedField 回传实例：软删实例拒为父（is_deleted 守卫）
            parent = None if getattr(parent_rc, "is_deleted", False) else parent_rc
        else:
            parent_rc_value = getattr(parent_rc, "recordcode", parent_rc)
            parent = AssetType.objects.filter(recordcode=parent_rc_value).first()
        if not parent:
            raise AppValidationError(detail="父级类型不存在", error_code="PARENT_ASSET_TYPE_NOT_FOUND")
    return parent


def _compute_level_path(asset_type_data: dict[str, Any], parent: AssetType | None) -> None:
    """计算层级与物化路径, 并校验层级上限"""
    if parent:
        asset_type_data["parent"] = parent
        asset_type_data["level"] = parent.level + 1
        asset_type_data["path"] = AssetTypeService._generate_path(parent.path, asset_type_data["type_code"])
    else:
        asset_type_data["parent"] = None
        asset_type_data["level"] = 0
        asset_type_data["path"] = f"/{asset_type_data['type_code']}"

    if asset_type_data["level"] > MAX_ASSET_TYPE_LEVEL:
        raise AppValidationError(
            detail=f"资产类型层级不能超过 {MAX_ASSET_TYPE_LEVEL} 层", error_code="ASSET_TYPE_LEVEL_EXCEEDED"
        )


class AssetTypeService:
    """
    资产类型管理服务

    提供资产类型管理的业务逻辑。
    """

    @staticmethod
    def _generate_path(parent_path: str, type_code: str) -> str:
        """生成资产类型的物化路径"""
        return f"{parent_path}/{type_code}"

    @staticmethod
    @transaction.atomic
    def create_asset_type(
        asset_type_data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> AssetType:
        """
        创建单个资产类型

        Args:
            asset_type_data: 资产类型数据,支持 parent_type_code(业务编码)或 parent(recordcode)
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名

        Returns:
            AssetType: 创建成功的资产类型实例

        Raises:
            AppValidationError: 资产类型编码已存在或层级超限
        """
        type_code = asset_type_data.get("type_code")

        if AssetTypeSelector.exists_by_code(type_code):  # type: ignore[arg-type]
            raise AppValidationError(detail=f"资产类型编码 {type_code} 已存在", error_code="DUPLICATE_ASSET_TYPE_CODE")

        # 解析父类型 + 计算层级/路径(委托模块级 helper)
        parent = _resolve_parent_asset_type(asset_type_data)
        _compute_level_path(asset_type_data, parent)

        # 清理已废弃字段
        asset_type_data.pop("parent_code", None)

        # 【BF-139 / M-26】并发重复建号兜底: type_code + type_name 双唯一约束,
        # 内层 atomic(savepoint) + 多规则映射(预检仅覆盖 code, name 由 DB 约束兜底)
        try:
            with transaction.atomic():
                asset_type = AssetType.objects.create(**asset_type_data)
        except IntegrityError as exc:
            match_integrity_error_rules(
                exc,
                [
                    ("type_code", "DUPLICATE_ASSET_TYPE_CODE", f"资产类型编码 {type_code} 已存在"),
                    (
                        "type_name",
                        "DUPLICATE_ASSET_TYPE_NAME",
                        f"资产类型名称 {asset_type_data.get('type_name', '')} 已存在",
                    ),
                ],
            )

        GenericAuditService.log_create(
            record_code=asset_type.recordcode,
            app_label="asset_type",
            description=f"创建资产类型: {asset_type.type_name}",
            after_data={
                "type_code": asset_type.type_code,
                "type_name": asset_type.type_name,
                "level": asset_type.level,
            },
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        return asset_type  # type: ignore[no-any-return]

    @staticmethod
    @transaction.atomic
    def update_asset_type(
        type_code: str,
        update_data: dict[str, Any],
        *,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> AssetType:
        """更新资产类型基础信息(M6 下沉 Service,与 delete_asset_type 同构)。

        【M6】仅白名单字段可写(AssetTypeUpdateSerializer 补集同源,DR-1):
        type_name/type_description/sort_order/is_active;type_code/parent/path/
        level/recordcode 一律只读——树形变更必须走受控路径(层级/物化路径/审计
        统一在服务层)。

        流程: 白名单交集 → 空 PATCH 无锁早退 → 行锁内重取(ASSET_TYPE_NOT_FOUND)
        → before 快照 → 内层 atomic save(update_fields+updated_at)
        → 重名 IntegrityError 映射 → update 审计(on_commit robust 语义,
        失败仅计数不回滚主事务,同 create/delete 口径)。

        Args:
            type_code: 资产类型编码(业务标识)
            update_data: 序列化器白名单过滤后的更新数据
            operator_jobcode: 操作人工号(审计透传,可 None)
            operator_name: 操作人姓名(审计透传,可 None)

        Returns:
            AssetType: 更新后的资产类型实例

        Raises:
            AppValidationError: 资产类型不存在/已删除(ASSET_TYPE_NOT_FOUND)
                或名称重复(DUPLICATE_ASSET_TYPE_NAME)
        """
        # 白名单交集(与 Serializer 只读补集共用同一常量,DR-1)
        present = [field for field in update_data if field in ASSET_TYPE_UPDATE_ALLOWED_FIELDS]

        # 空 PATCH 早退: 无字段可写则不加锁不落审计(避免无意义行锁)
        if not present:
            locked = AssetTypeSelector.get_asset_type_by_code(type_code)
            if not locked:
                raise AppValidationError(
                    detail=f"资产类型 {type_code} 不存在或已删除",
                    error_code="ASSET_TYPE_NOT_FOUND",
                )
            return locked

        # 行锁内重取(防并发丢更新,M-27 裸锁口径无超时映射)
        locked = AssetTypeSelector.lock_row_for_update(type_code)
        if not locked:
            raise AppValidationError(
                detail=f"资产类型 {type_code} 不存在或已删除",
                error_code="ASSET_TYPE_NOT_FOUND",
            )

        before_data = {field: getattr(locked, field) for field in present}

        for field in present:
            setattr(locked, field, update_data[field])

        try:
            with transaction.atomic():
                # updated_at 为 auto_now,显式 update_fields 时必须列入(core/models.py)
                locked.save(update_fields=[*present, "updated_at"])
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(
                exc,
                "type_name",
                "DUPLICATE_ASSET_TYPE_NAME",
                f"资产类型名称 {update_data.get('type_name', '')} 已存在",
            )

        after_data = {field: getattr(locked, field) for field in present}
        GenericAuditService.log_update(
            record_code=locked.recordcode,  # type: ignore[arg-type]
            app_label="asset_type",
            description=f"更新资产类型: {locked.type_name}",
            before_data=before_data,
            after_data=after_data,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return locked

    @staticmethod
    @transaction.atomic
    def delete_asset_type(
        type_code: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> None:
        """
        删除资产类型(软删除)

        Args:
            type_code: 资产类型编码
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名

        Raises:
            AppValidationError: 资产类型不存在或存在关联资产时抛出
        """
        asset_type = AssetTypeSelector.get_asset_type_by_code(type_code)
        if not asset_type or asset_type.is_deleted:
            raise AppValidationError(detail=f"资产类型 {type_code} 不存在或已删除", error_code="ASSET_TYPE_NOT_FOUND")

        if AssetSelector.exists_by_asset_type(asset_type):
            raise AppValidationError(detail="资产类型下存在关联资产,不允许删除", error_code="HAS_RELATED_ASSETS")

        GenericAuditService.log_delete(
            record_code=asset_type.recordcode,  # type: ignore[arg-type]
            app_label="asset_type",
            description=f"删除资产类型: {asset_type.type_name}",
            before_data={
                "type_code": asset_type.type_code,
                "type_name": asset_type.type_name,
            },
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        asset_type.delete()

    @staticmethod
    def batch_create_asset_type(
        asset_type_data_list: list[dict[str, Any]],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> dict[str, Any]:
        """
        批量创建资产类型(逐条独立执行,返回详细结果)

        复用 AssetTypeService.create_asset_type() 单条创建逻辑。
        """
        ensure_batch_size(len(asset_type_data_list), MAX_BATCH_SIZE, "批量创建")

        def _create_item(idx: int, asset_type_data: Any) -> AssetType:
            return AssetTypeService.create_asset_type(
                copy.deepcopy(asset_type_data),
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
            )

        return BatchOperationMixin.batch_execute(
            items=asset_type_data_list,
            process_fn=_create_item,
        )

    @staticmethod
    def batch_delete_asset_type(
        asset_type_codes: list[str],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> dict[str, Any]:
        """
        批量删除资产类型(软删除,逐条独立执行)
        """

        def _delete_item(asset_type_code: str) -> None:
            AssetTypeService.delete_asset_type(
                asset_type_code,
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
            )

        return BatchOperationMixin.batch_delete_execute(
            ids=asset_type_codes,
            process_fn=_delete_item,
        )

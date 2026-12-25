"""生命周期记录关联资产可见性校验(B-47 后续·提交 2 单源 helper)

B-47 留存的 5 处生命周期删除/更新路径原为 `if user is not None [and
obj.asset_recordcode is not None]: ensure_asset_visible(...)` 双条件守卫,
存在两处缺口:
1. fail-open——user 为 None 时守卫静默跳过,退化为「无用户上下文就不校验」;
2. 可空 FK 跳过校验后空指针——RepairAsset/BrokenAsset/LostAsset 的
   asset_recordcode 为可空 OneToOneField,为 NULL 时跳过校验,随后审计日志
   `obj.asset_recordcode.asset_code` 触发 AttributeError 500。

本模块将其收口为单一实现(DR-1):失败关闭(user=None 经 ensure_asset_visible
→ ASSET_NOT_VISIBLE,提交 1 机制层已保证)+ 孤儿 FK 受控业务错误(ASSET_NOT_FOUND,
不再 500)+ 可见性失败不落审计(helper 在 delete/save 之前调用)。

FoundAsset.asset_recordcode 非可空,None 分支对它恒不触发(语义统一,无特判)。
"""

from typing import Any, cast

from apps.assetmanagement.models import Asset
from apps.assetmanagement.selectors.asset_selector import AssetSelector
from core.exceptions import AppValidationError


def _visible_asset_of(obj: Any, user: Any) -> Asset:
    """生命周期记录关联资产的可见性校验(失败关闭, DR-1 唯一实现)。

    Args:
        obj: 生命周期记录实例(RepairAsset/BrokenAsset/LostAsset/FoundAsset)
        user: 请求用户(必填,无默认值——签名纪律由 G-12 护栏锁定)

    Returns:
        Asset: 关联资产实例(已通过可见性校验,调用方可安全取 asset_code 等字段)

    Raises:
        AppValidationError: 关联资产不存在(ASSET_NOT_FOUND,孤儿 FK 受控错误)
                          或不在用户可见范围(ASSET_NOT_VISIBLE,失败关闭)
    """
    asset = obj.asset_recordcode
    if asset is None:
        raise AppValidationError(
            detail=f"记录 {obj.recordcode} 关联资产不存在",
            error_code="ASSET_NOT_FOUND",
        )
    AssetSelector.ensure_asset_visible(asset, user)
    return cast(Asset, asset)

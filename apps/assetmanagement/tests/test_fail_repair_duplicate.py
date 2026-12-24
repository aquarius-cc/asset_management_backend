"""BF-252/2.3 fail_repair 查重护栏（第 2 类发现 2，与 create_damaged_asset 同构）。

覆盖三例（CT-4 先红后绿）:
1. 存量脏数据（绕过 Service 直建待报废单）→ fail_repair 预检拦截 DUPLICATE_DAMAGED_RECORD，
   资产仍 repairing、维修记录仍 in_progress、无状态变更审计/通知（补丁前必红：现状 IntegrityError/500）。
2. 预检与插入之间的并发窗口：mock 预检 False + create 抛带 asset_recordcode 的
   IntegrityError → 保存点内映射为 DUPLICATE_DAMAGED_RECORD；非匹配 IntegrityError 原样重抛（防映射过宽）。
3. 正常路径回归：fail_repair 成功建 1 条 original_status=broken 的待报废单（M-03 口径不变）。
"""

from unittest.mock import patch

import pytest
from django.db import IntegrityError

from apps.assetmanagement.models import Asset, AssetOperationLog, DamagedAsset, RepairAsset
from apps.assetmanagement.services import RepairAssetService
from apps.assetmanagement.tests.factories import AssetFactory
from core.exceptions import AppValidationError


def _make_repairing_asset(code: str) -> Asset:
    """构造 repairing 资产 + in_progress 维修记录（fail_repair 双前置的最小数据集）。

    造数走 AssetFactory（DR-1：asset_type_recordcode 必填由 SubFactory 兜底）；
    维修记录显式给 repair_reason（模型必填）与 in_progress（唯一约束 uniq_active_repair_per_asset 口径）。
    """
    asset = AssetFactory(asset_code=code, asset_current_status=Asset.AssetStatus.REPAIRING)
    RepairAsset.objects.create(
        asset_recordcode=asset,
        repair_status=RepairAsset.RepairStatus.IN_PROGRESS,
        repair_reason="BF-252 查重测试",
        repair_date="2024-12-01",
    )
    return asset


def _fail_repair(asset: Asset) -> None:
    """与生产调用形态一致：fail_repair 自带 @transaction.atomic，测试不叠加外层事务
    （pytest-django 默认 TestCase 包装即事务，保存点语义由生产代码内层 atomic 承担）。"""
    RepairAssetService.fail_repair(asset_code=asset.asset_code, operator_jobcode="OP-BF252")


@pytest.mark.django_db
class TestFailRepairDuplicatePrecheck:
    """例 1：存量脏数据预检拦截，零状态变更副作用。"""

    def test_existing_damaged_record_blocked(self):
        asset = _make_repairing_asset("BF252-FR-DUP")
        DamagedAsset.objects.create(
            asset_recordcode=asset,
            damaged_asset_number=1,
            original_status=Asset.AssetStatus.BROKEN,
        )

        with pytest.raises(AppValidationError) as ei:
            _fail_repair(asset)
        assert ei.value.error_code == "DUPLICATE_DAMAGED_RECORD"
        assert asset.asset_code in str(ei.value.detail)

        asset.refresh_from_db()
        assert asset.asset_current_status == Asset.AssetStatus.REPAIRING
        repair = RepairAsset.objects.get(asset_recordcode=asset)
        assert repair.repair_status == RepairAsset.RepairStatus.IN_PROGRESS
        assert not AssetOperationLog.objects.filter(asset_code=asset.asset_code).exists()


@pytest.mark.django_db
class TestFailRepairIntegrityErrorMapping:
    """例 2：并发窗口保存点映射 + 非匹配 IntegrityError 原样重抛。"""

    def test_concurrent_integrity_error_mapped_to_duplicate(self):
        asset = _make_repairing_asset("BF252-FR-RACE")
        # 真实 PG 唯一冲突文本形态: DETAIL 行含 Key (asset_recordcode)=(...) ——
        # match_integrity_error_rules 判据为 column_token ∈ str(exc)（core/exceptions.py:165-168）
        constraint_violation = (
            'duplicate key value violates unique constraint "uq_damaged_asset_active_asset"\n'
            "DETAIL:  Key (asset_recordcode)=(ASSET-001) already exists."
        )
        with (
            patch(
                "apps.assetmanagement.services.repair_asset_service.DamagedAssetSelector.exists_by_asset_code",
                return_value=False,
            ),
            patch(
                "apps.assetmanagement.services.repair_asset_service.DamagedAsset.objects.create",
                side_effect=IntegrityError(constraint_violation),
            ),
        ):
            with pytest.raises(AppValidationError) as ei:
                _fail_repair(asset)
        assert ei.value.error_code == "DUPLICATE_DAMAGED_RECORD"

    def test_non_matching_integrity_error_reraised(self):
        asset = _make_repairing_asset("BF252-FR-OTHER")
        with (
            patch(
                "apps.assetmanagement.services.repair_asset_service.DamagedAssetSelector.exists_by_asset_code",
                return_value=False,
            ),
            patch(
                "apps.assetmanagement.services.repair_asset_service.DamagedAsset.objects.create",
                side_effect=IntegrityError('null value in column "operator_jobcode" violates not-null constraint'),
            ),
        ):
            with pytest.raises(IntegrityError):
                _fail_repair(asset)


@pytest.mark.django_db
class TestFailRepairNormalPath:
    """例 3：正常路径回归——original_status=broken 待报废单照建（M-03）。"""

    def test_fail_repair_creates_damaged_record_with_broken_origin(self):
        asset = _make_repairing_asset("BF252-FR-OK")

        _fail_repair(asset)

        asset.refresh_from_db()
        assert asset.asset_current_status == Asset.AssetStatus.DAMAGED
        repair = RepairAsset.objects.get(asset_recordcode=asset)
        assert repair.repair_status == RepairAsset.RepairStatus.FAILED
        damaged = DamagedAsset.objects.get(asset_recordcode=asset)
        assert damaged.original_status == Asset.AssetStatus.BROKEN
        assert damaged.damaged_asset_number == 1
        assert AssetOperationLog.objects.filter(asset_code=asset.asset_code).exists()

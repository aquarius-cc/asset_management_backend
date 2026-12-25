"""硬盘序列号服务测试"""

from typing import Any

import pytest

from apps.assetmanagement.models import Asset, HardDiskSN
from apps.assetmanagement.services.hard_disk_sn_service import HardDiskSNService
from apps.authusermanagement.models import AuthUser
from core.exceptions import AppValidationError
from core.tests import TEST_PASSWORD


@pytest.fixture
def disk_data(asset):
    return {
        "asset_recordcode": asset,
        "harddisk_sn_code": "SN001",
        "harddisk_type": "SSD",
        "harddisk_capacity": "500GB",
    }


@pytest.mark.django_db
class TestHardDiskSNCreate:
    def test_create_success(self, disk_data, admin_auth_user):
        result = HardDiskSNService.create(disk_data, user=admin_auth_user)
        assert result.harddisk_sn_code == "SN001"
        assert result.asset_recordcode is not None

    def test_create_empty_sn_raises(self, disk_data, admin_auth_user):
        disk_data["harddisk_sn_code"] = ""
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.create(disk_data, user=admin_auth_user)
        assert exc_info.value.error_code == "MISSING_SN_CODE"

    def test_create_whitespace_sn_raises(self, disk_data, admin_auth_user):
        disk_data["harddisk_sn_code"] = "   "
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.create(disk_data, user=admin_auth_user)
        assert exc_info.value.error_code == "MISSING_SN_CODE"

    def test_create_duplicate_sn_raises(self, disk_data, admin_auth_user):
        HardDiskSNService.create(disk_data, user=admin_auth_user)
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.create(disk_data.copy(), user=admin_auth_user)
        assert exc_info.value.error_code == "DUPLICATE_SN_CODE"

    def test_create_missing_asset_recordcode_raises(self, admin_auth_user):
        """【B-47 后续·提交 3】asset_recordcode 缺失(FK 列 NOT NULL)显式 MISSING_ASSET_RECORDCODE,
        不再落 DB 完整性异常被按 harddisk_sn_code 错误字段映射"""
        data = {"harddisk_sn_code": "SN-NO-ASSET", "harddisk_type": "SSD"}  # 无 asset_recordcode
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.create(data, user=admin_auth_user)
        assert exc_info.value.error_code == "MISSING_ASSET_RECORDCODE"
        assert exc_info.value.detail == "关联资产不能为空"
        assert HardDiskSN.objects.filter(harddisk_sn_code="SN-NO-ASSET").exists() is False

    def test_create_asset_recordcode_none_raises(self, admin_auth_user):
        """asset_recordcode 显式 None 同触发 MISSING_ASSET_RECORDCODE(_normalize_asset_ref 归一为 None)"""
        data = {"harddisk_sn_code": "SN-NULL-ASSET", "harddisk_type": "SSD", "asset_recordcode": None}
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.create(data, user=admin_auth_user)
        assert exc_info.value.error_code == "MISSING_ASSET_RECORDCODE"
        assert HardDiskSN.objects.filter(harddisk_sn_code="SN-NULL-ASSET").exists() is False


@pytest.mark.django_db
class TestHardDiskSNUpdate:
    def test_update_success(self, disk_data, admin_auth_user):
        hd = HardDiskSNService.create(disk_data, user=admin_auth_user)
        result = HardDiskSNService.update(
            hd.recordcode,
            {"harddisk_type": "NVMe"},
            user=admin_auth_user,
        )
        assert result.harddisk_type == "NVMe"

    def test_update_nonexistent_raises(self, admin_auth_user):
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.update("NONEXIST", {"harddisk_type": "SSD"}, user=admin_auth_user)
        assert exc_info.value.error_code == "HARD_DISK_NOT_FOUND"

    def test_update_sn_duplicate_raises(self, disk_data, admin_auth_user):
        _ = HardDiskSNService.create(disk_data, user=admin_auth_user)
        disk_data2 = disk_data.copy()
        disk_data2["harddisk_sn_code"] = "SN002"
        hd2 = HardDiskSNService.create(disk_data2, user=admin_auth_user)
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.update(hd2.recordcode, {"harddisk_sn_code": "SN001"}, user=admin_auth_user)
        assert exc_info.value.error_code == "DUPLICATE_SN_CODE"

    def test_update_same_sn_no_error(self, disk_data, admin_auth_user):
        hd = HardDiskSNService.create(disk_data, user=admin_auth_user)
        result = HardDiskSNService.update(hd.recordcode, {"harddisk_sn_code": "SN001"}, user=admin_auth_user)
        assert result.harddisk_sn_code == "SN001"

    def test_update_sn_strips_whitespace(self, disk_data, admin_auth_user):
        hd = HardDiskSNService.create(disk_data, user=admin_auth_user)
        result = HardDiskSNService.update(hd.recordcode, {"harddisk_sn_code": "  SN_TRIM  "}, user=admin_auth_user)
        assert result.harddisk_sn_code == "SN_TRIM"


@pytest.mark.django_db
class TestHardDiskSNUpdateRebind:
    """[批次2/M8] 单条 PATCH 禁跨资产改挂（口径对齐 batch_save，B12 写入侧缺口收口）。

    旧行为：update 不校验新挂载资产，可跨部门改挂；与 batch_save 禁止跨资产改挂矛盾。
    B2 固定五步：未提供 FK→放行 / ref None→拒清空 / 同资产→放行零校验 /
    跨资产→_resolve_asset(new)(不可见 ASSET_NOT_FOUND)+拒(ASSET_MISMATCH)。
    """

    def test_update_cross_asset_raises_asset_mismatch(self, asset, storage, asset_type, admin_auth_user):
        """跨资产改挂被拒 ASSET_MISMATCH（对齐 batch_save :203-204 口径）"""
        hd = HardDiskSNService.create(
            {"asset_recordcode": asset, "harddisk_sn_code": "SN-RB-1", "harddisk_type": "SSD"},
            user=admin_auth_user,
        )
        other = Asset.objects.create(
            asset_code="SN-RB-OTHER",
            asset_name="他资产",
            asset_purchase_price=1000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
        )
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.update(hd.recordcode, {"asset_recordcode": other}, user=admin_auth_user)
        assert exc_info.value.error_code == "ASSET_MISMATCH"
        # 守卫拦截后硬盘归属未变
        hd.refresh_from_db()
        assert hd.asset_recordcode_id == asset.recordcode

    def test_update_clear_asset_raises_asset_mismatch(self, disk_data, admin_auth_user):
        """清空资产引用被拒 ASSET_MISMATCH（禁止硬盘脱离资产）"""
        hd = HardDiskSNService.create(disk_data, user=admin_auth_user)
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.update(hd.recordcode, {"asset_recordcode": None}, user=admin_auth_user)
        assert exc_info.value.error_code == "ASSET_MISMATCH"

    def test_update_same_asset_allowed_without_visibility_check(self, disk_data, admin_auth_user):
        """同资产改其他字段（不提供 asset_recordcode）→ 放行、零可见性校验（B2 第 1/4 步）"""
        hd = HardDiskSNService.create(disk_data, user=admin_auth_user)
        result = HardDiskSNService.update(hd.recordcode, {"harddisk_type": "NVMe"}, user=admin_auth_user)
        assert result.harddisk_type == "NVMe"
        assert result.asset_recordcode_id == hd.asset_recordcode_id

    def test_update_invisible_target_raises_asset_not_found(self, asset, storage, asset_type, admin_auth_user):
        """跨资产改挂到不可见目标 → ASSET_NOT_FOUND（_resolve_asset(new) 先行，B12 行级隔离）"""
        # 构造他部门 AuthUser（对 asset 所在部门资产不可见；get_asset_by_recordcode 按 user 部门判可见性）
        invisible_user = AuthUser.objects.create_user(
            auth_username="rb-inv-user", password=TEST_PASSWORD, auth_phone="13899990002"
        )
        hd = HardDiskSNService.create(
            {"asset_recordcode": asset, "harddisk_sn_code": "SN-RB-INV", "harddisk_type": "SSD"},
            user=admin_auth_user,
        )
        other = Asset.objects.create(
            asset_code="SN-RB-INV-OTHER",
            asset_name="他部门资产",
            asset_purchase_price=1000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
        )
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.update(hd.recordcode, {"asset_recordcode": other}, user=invisible_user)
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"

    def test_reject_foreign_asset_helper_is_single_source(self):
        """[批次4/G5] 单源守卫 helper 直调（重构前 AttributeError → 红）：
        等值放行不抛、跨资产抛 ASSET_MISMATCH 且 detail 逐字来自调用方入参"""
        # 等值 → 立即 return，不抛
        assert HardDiskSNService._reject_foreign_asset("RC1", "RC1", detail="不应到达") is None
        # 跨资产 → ASSET_MISMATCH + detail 原文
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService._reject_foreign_asset("RC-old", "RC-new", detail="禁止跨资产改挂硬盘")
        assert exc_info.value.error_code == "ASSET_MISMATCH"
        assert exc_info.value.detail == "禁止跨资产改挂硬盘"

    def test_cross_asset_guard_consistent_between_patch_and_batch_save(
        self, asset, storage, asset_type, admin_auth_user
    ):
        """[批次4/G5] 口径回归锁：PATCH 与 batch_save 各自触发跨资产，
        error_code 均为 ASSET_MISMATCH（重构前后皆绿，锁 DR-1 单源语义）"""
        hd = HardDiskSNService.create(
            {"asset_recordcode": asset, "harddisk_sn_code": "SN-Guard", "harddisk_type": "SSD"},
            user=admin_auth_user,
        )
        other = Asset.objects.create(
            asset_code="SN-Guard-OTHER",
            asset_name="守卫他资产",
            asset_purchase_price=1000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
        )
        # PATCH 路径
        with pytest.raises(AppValidationError) as patch_exc:
            HardDiskSNService.update(hd.recordcode, {"asset_recordcode": other}, user=admin_auth_user)
        assert patch_exc.value.error_code == "ASSET_MISMATCH"
        # batch_save 路径（以 other 身份更新 hd）
        with pytest.raises(AppValidationError) as batch_exc:
            HardDiskSNService.batch_save(
                other.recordcode,
                [{"recordcode": hd.recordcode, "harddisk_type": "NVMe"}],
                user=admin_auth_user,
            )
        assert batch_exc.value.error_code == "ASSET_MISMATCH"
        # 两路径守卫后硬盘归属未变
        hd.refresh_from_db()
        assert hd.asset_recordcode_id == asset.recordcode


@pytest.mark.django_db
class TestHardDiskSNDelete:
    def test_delete_success(self, disk_data, admin_auth_user):
        hd = HardDiskSNService.create(disk_data, user=admin_auth_user)
        HardDiskSNService.delete(hd.recordcode)
        assert not HardDiskSN.objects.filter(recordcode=hd.recordcode, is_deleted=False).exists()

    def test_delete_nonexistent_raises(self):
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.delete("NONEXIST")
        assert exc_info.value.error_code == "HARD_DISK_NOT_FOUND"


@pytest.mark.django_db
class TestHardDiskSNBatchSave:
    def test_batch_save_exceeds_limit_raises(self, asset: Any, admin_auth_user) -> None:
        disks = [{"harddisk_sn_code": f"SN{i}", "harddisk_type": "SSD"} for i in range(101)]
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.batch_save(asset.recordcode, disks, user=admin_auth_user)
        assert exc_info.value.error_code == "BATCH_SIZE_EXCEEDED"

    def test_batch_save_empty_disks_raises(self, asset: Any, admin_auth_user) -> None:
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.batch_save(asset.recordcode, [], user=admin_auth_user)
        assert exc_info.value.error_code == "EMPTY_DISKS"

    def test_batch_save_asset_not_found_raises(self, admin_auth_user) -> None:
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.batch_save(
                "NONEXIST", [{"harddisk_sn_code": "BSN_NA", "harddisk_type": "SSD"}], user=admin_auth_user
            )
        assert exc_info.value.error_code == "ASSET_NOT_FOUND"

    def test_batch_save_missing_sn_raises(self, asset: Any, admin_auth_user) -> None:
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.batch_save(asset.recordcode, [{"harddisk_type": "SSD"}], user=admin_auth_user)
        assert exc_info.value.error_code == "MISSING_SN_CODE"

    def test_batch_save_create_success(self, db: Any, asset: Any, admin_auth_user) -> None:
        """批量保存创建路径(asset_recordcode 传字符串,由 Service 解析为实例)"""
        result = HardDiskSNService.batch_save(
            asset.recordcode,
            [{"harddisk_sn_code": "BSN_OK", "harddisk_type": "SSD"}],
            user=admin_auth_user,
        )
        assert result["created"] == 1
        assert result["updated"] == 0
        assert result["total"] == 1
        assert result["asset_recordcode"] == asset.recordcode
        saved = HardDiskSN.objects.get(harddisk_sn_code="BSN_OK")
        assert saved.asset_recordcode.recordcode == asset.recordcode

    def test_batch_save_create_applies_model_defaults(self, db: Any, asset: Any, admin_auth_user) -> None:
        result = HardDiskSNService.batch_save(asset.recordcode, [{"harddisk_sn_code": "BSN_DEF"}], user=admin_auth_user)
        assert result["created"] == 1
        saved = HardDiskSN.objects.get(harddisk_sn_code="BSN_DEF")
        assert saved.harddisk_type == "HDD"
        assert saved.harddisk_status == "active"
        assert saved.harddisk_capacity == ""

    def test_batch_save_update_with_own_sn_keeps_it(self, db: Any, asset: Any, admin_auth_user) -> None:
        """编辑模式回传自身 SN 不触发重复(锚定前端编辑功能修复)"""
        hd = HardDiskSNService.create(
            {
                "asset_recordcode": asset,
                "harddisk_sn_code": "BSN_UPD",
                "harddisk_type": "SSD",
            },
            user=admin_auth_user,
        )
        result = HardDiskSNService.batch_save(
            asset.recordcode,
            [{"recordcode": hd.recordcode, "harddisk_sn_code": "BSN_UPD", "harddisk_type": "NVMe"}],
            user=admin_auth_user,
        )
        assert result["created"] == 0
        assert result["updated"] == 1
        hd.refresh_from_db()
        assert hd.harddisk_sn_code == "BSN_UPD"
        assert hd.harddisk_type == "NVMe"

    def test_batch_save_update_without_sn_preserves_sn(self, db: Any, asset: Any, admin_auth_user) -> None:
        hd = HardDiskSNService.create(
            {
                "asset_recordcode": asset,
                "harddisk_sn_code": "BSN_UPD2",
                "harddisk_type": "SSD",
            },
            user=admin_auth_user,
        )
        result = HardDiskSNService.batch_save(
            asset.recordcode, [{"recordcode": hd.recordcode, "harddisk_type": "NVMe"}], user=admin_auth_user
        )
        assert result["updated"] == 1
        hd.refresh_from_db()
        assert hd.harddisk_sn_code == "BSN_UPD2"
        assert hd.harddisk_type == "NVMe"

    def test_batch_save_update_without_capacity_preserves_capacity(self, db: Any, asset: Any, admin_auth_user) -> None:
        """更新载荷不含 capacity 时保留原值(锚定容量擦除修复)"""
        hd = HardDiskSNService.create(
            {
                "asset_recordcode": asset,
                "harddisk_sn_code": "BSN_CAP",
                "harddisk_type": "SSD",
                "harddisk_capacity": "1TB",
            },
            user=admin_auth_user,
        )
        result = HardDiskSNService.batch_save(
            asset.recordcode, [{"recordcode": hd.recordcode, "harddisk_status": "repair"}], user=admin_auth_user
        )
        assert result["updated"] == 1
        hd.refresh_from_db()
        assert hd.harddisk_capacity == "1TB"
        assert hd.harddisk_status == "repair"

    def test_batch_save_update_capacity(self, db: Any, asset: Any, admin_auth_user) -> None:
        hd = HardDiskSNService.create(
            {
                "asset_recordcode": asset,
                "harddisk_sn_code": "BSN_CAP2",
                "harddisk_capacity": "500GB",
            },
            user=admin_auth_user,
        )
        result = HardDiskSNService.batch_save(
            asset.recordcode, [{"recordcode": hd.recordcode, "harddisk_capacity": "2TB"}], user=admin_auth_user
        )
        assert result["updated"] == 1
        hd.refresh_from_db()
        assert hd.harddisk_capacity == "2TB"

    def test_batch_save_cross_collision_raises(self, db: Any, asset: Any, admin_auth_user) -> None:
        """更新改为他人 SN 仍须报重复(锚定精确豁免逻辑)"""
        HardDiskSNService.create(
            {
                "asset_recordcode": asset,
                "harddisk_sn_code": "BSN_X",
                "harddisk_type": "SSD",
            },
            user=admin_auth_user,
        )
        hd = HardDiskSNService.create(
            {
                "asset_recordcode": asset,
                "harddisk_sn_code": "BSN_X2",
                "harddisk_type": "SSD",
            },
            user=admin_auth_user,
        )
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.batch_save(
                asset.recordcode,
                [{"recordcode": hd.recordcode, "harddisk_sn_code": "BSN_X", "harddisk_type": "NVMe"}],
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "DUPLICATE_SN_CODE"

    def test_batch_save_reparent_raises(
        self, db: Any, asset: Any, storage: Any, asset_type: Any, admin_auth_user
    ) -> None:
        """以其他资产调用更新他人硬盘须报错(锚定跨资产改挂禁止)"""
        hd = HardDiskSNService.create(
            {
                "asset_recordcode": asset,
                "harddisk_sn_code": "BSN_RE",
                "harddisk_type": "SSD",
            },
            user=admin_auth_user,
        )
        other = Asset.objects.create(
            asset_code="A002",
            asset_name="其他资产",
            asset_purchase_price=2000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
        )
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.batch_save(
                other.recordcode,
                [{"recordcode": hd.recordcode, "harddisk_type": "NVMe"}],
                user=admin_auth_user,
            )
        assert exc_info.value.error_code == "ASSET_MISMATCH"

    def test_batch_save_duplicate_sn_raises(self, asset: Any, admin_auth_user) -> None:
        """已存在的 SN 应被拒绝"""
        HardDiskSN.objects.create(
            asset_recordcode=asset,
            harddisk_sn_code="EXISTING_SN",
            harddisk_type="SSD",
        )
        disks = [{"harddisk_sn_code": "EXISTING_SN", "harddisk_type": "HDD"}]
        with pytest.raises(AppValidationError) as exc_info:
            HardDiskSNService.batch_save(asset.recordcode, disks, user=admin_auth_user)
        assert exc_info.value.error_code == "DUPLICATE_SN_CODE"

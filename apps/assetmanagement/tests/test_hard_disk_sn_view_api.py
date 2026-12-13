"""
硬盘批量保存端点 API 回归测试

锚定 batch-save 全链路修复:
- 序列化器不再调用不存在的 AssetSelector.get_asset_by_recordcode
- 视图以字符串 recordcode 传参,Service 解析为 Asset 实例
- 编辑模式回传自身 SN 不再触发 DUPLICATE_SN_CODE
"""

from typing import Any, cast

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.assetmanagement.models import Asset, HardDiskSN
from apps.assetmanagement.services import HardDiskSNService
from apps.authusermanagement.models import AuthUser
from apps.usermanagement.models import Department, Employee
from core.tests import TEST_PASSWORD


@pytest.fixture
def admin_user(db: Any) -> AuthUser:
    return cast(AuthUser, AuthUser.objects.create_superuser(auth_username="ADMIN01", password=TEST_PASSWORD))


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.mark.django_db
class TestHardDiskSNBatchSaveAPI:
    def test_batch_save_create_success(self, api_client: APIClient, admin_user: AuthUser, asset: Any) -> None:
        api_client.force_authenticate(user=admin_user)
        url = reverse("harddisk-sn-batch-save")
        response = api_client.post(
            url,
            {
                "asset_recordcode": asset.recordcode,
                "disks": [{"harddisk_sn_code": "API_SN_1", "harddisk_type": "SSD"}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert response.data["data"]["created"] == 1
        assert response.data["data"]["updated"] == 0
        assert response.data["data"]["total"] == 1

    def test_batch_save_update_with_own_sn(self, api_client: APIClient, admin_user: AuthUser, asset: Any) -> None:
        """编辑模式:回传自身 SN 应成功且保留(锚定前端编辑功能修复)"""
        hd = HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="API_SN_3", harddisk_type="SSD")
        api_client.force_authenticate(user=admin_user)
        url = reverse("harddisk-sn-batch-save")
        response = api_client.post(
            url,
            {
                "asset_recordcode": asset.recordcode,
                "disks": [{"recordcode": hd.recordcode, "harddisk_sn_code": "API_SN_3", "harddisk_type": "NVMe"}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["data"]["updated"] == 1
        hd.refresh_from_db()
        assert hd.harddisk_sn_code == "API_SN_3"
        assert hd.harddisk_type == "NVMe"

    def test_batch_save_nonexistent_asset_returns_400(self, api_client: APIClient, admin_user: AuthUser) -> None:
        api_client.force_authenticate(user=admin_user)
        url = reverse("harddisk-sn-batch-save")
        response = api_client.post(
            url,
            {"asset_recordcode": "ASSET-NOT-EXIST", "disks": [{"harddisk_sn_code": "API_SN_2"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
class TestHardDiskSNPatchAPI:
    """[批次4/G6] harddisk-sn-detail PATCH/PUT 视图级用例。

    锚定: update 信封落库 / user 透传 / RBAC 403 / 行级隔离 404 /
    跨资产 400+ASSET_MISMATCH / 清空资产序列化器层 400 / 不可见目标 ASSET_NOT_FOUND /
    PUT 同路由接线。
    分层契约: 序列化器管 null/格式(FK 无 null=True → allow_null=False),
    Service 管跨资产语义; error_code 经 exception_handler 并入 data 载荷。
    """

    def test_patch_success_200_envelope_and_db(self, api_client: APIClient, admin_user: AuthUser, asset: Any) -> None:
        """admin PATCH harddisk_type → 200 + code==0 + 落库"""
        hd = HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="API_P1", harddisk_type="SSD")
        api_client.force_authenticate(user=admin_user)
        response = api_client.patch(
            reverse("harddisk-sn-detail", kwargs={"recordcode": hd.recordcode}),
            {"harddisk_type": "NVMe"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert response.data["data"]["harddisk_type"] == "NVMe"
        hd.refresh_from_db()
        assert hd.harddisk_type == "NVMe"

    def test_patch_forwards_user_to_service(
        self, api_client: APIClient, admin_user: AuthUser, asset: Any, monkeypatch: Any
    ) -> None:
        """PATCH 把 request.user 透传给 HardDiskSNService.update(B12 行级隔离接线锚)"""
        hd = HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="API_P2", harddisk_type="SSD")
        api_client.force_authenticate(user=admin_user)
        calls: list[dict[str, Any]] = []
        original = HardDiskSNService.update

        def spy(recordcode: str, update_data: dict[str, Any], **kwargs: Any):
            calls.append(kwargs)
            return original(recordcode, update_data, **kwargs)

        monkeypatch.setattr(HardDiskSNService, "update", spy)
        response = api_client.patch(
            reverse("harddisk-sn-detail", kwargs={"recordcode": hd.recordcode}),
            {"harddisk_type": "HDD"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert len(calls) == 1
        assert calls[0]["user"] is admin_user

    def test_patch_regular_user_403(self, api_client: APIClient, auth_user: AuthUser, asset: Any) -> None:
        """非管理员(无 admin_actions 角色) PATCH → 403(IsSystemAdmin 门禁)"""
        hd = HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="API_P3", harddisk_type="SSD")
        api_client.force_authenticate(user=auth_user)
        response = api_client.patch(
            reverse("harddisk-sn-detail", kwargs={"recordcode": hd.recordcode}),
            {"harddisk_type": "NVMe"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_patch_nonexistent_recordcode_404(self, api_client: APIClient, admin_user: AuthUser) -> None:
        """不存在的 recordcode → 404"""
        api_client.force_authenticate(user=admin_user)
        response = api_client.patch(
            reverse("harddisk-sn-detail", kwargs={"recordcode": "NOPE-NOPE"}),
            {"harddisk_type": "NVMe"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_patch_cross_department_disk_hits_write_gate_403(
        self, api_client: APIClient, auth_user: AuthUser, storage: Any, asset_type: Any
    ) -> None:
        """[G6 边界留痕] 他部门硬盘 + 无写权限用户 → 403(写门禁先于行级 404)。

        PATCH 属 admin_actions(partial_update) → IsSystemAdmin 权限检查先于 get_object()
        行级过滤;非 system_admin 恒 403,到不了 404。行级 404 语义由读端点守护
        (test_hard_disk_sn_view_rbac.py 的 search_by_serial_number / by-asset 已覆盖)。
        """
        dept_b = Department.objects.create(department_code="D-PATCH-B", department_name="B部门")
        emp_b = Employee.objects.create(
            employee_jobcode="EMP-PATCH-B",
            employee_name="乙",
            employee_department=dept_b,
            employee_phone="13899990101",
        )
        asset_b = Asset.objects.create(
            asset_code="A-PATCH-B",
            asset_name="B资产",
            asset_purchase_price=1000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_entry_person_recordcode=emp_b,
            asset_current_status="in_store",
        )
        hd = HardDiskSN.objects.create(asset_recordcode=asset_b, harddisk_sn_code="API_P4", harddisk_type="SSD")
        # conftest auth_user 为 D001 regular_user(无写权限): 写门禁 403 先于行级 404 触发
        api_client.force_authenticate(user=auth_user)
        response = api_client.patch(
            reverse("harddisk-sn-detail", kwargs={"recordcode": hd.recordcode}),
            {"harddisk_type": "NVMe"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_patch_cross_asset_rebind_400(
        self, api_client: APIClient, admin_user: AuthUser, asset: Any, storage: Any, asset_type: Any
    ) -> None:
        """跨资产改挂 → 400 + data.error_code==ASSET_MISMATCH + DB 归属未变"""
        hd = HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="API_P5", harddisk_type="SSD")
        other = Asset.objects.create(
            asset_code="A-PATCH-OTHER",
            asset_name="他资产",
            asset_purchase_price=1000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
        )
        api_client.force_authenticate(user=admin_user)
        response = api_client.patch(
            reverse("harddisk-sn-detail", kwargs={"recordcode": hd.recordcode}),
            {"asset_recordcode": other.recordcode},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["code"] == 400
        assert response.data["data"]["error_code"] == "ASSET_MISMATCH"
        hd.refresh_from_db()
        assert hd.asset_recordcode_id == asset.recordcode

    def test_patch_clear_asset_400(self, api_client: APIClient, admin_user: AuthUser, asset: Any) -> None:
        """清空资产(None) → 序列化器层 400(FK 无 null=True → allow_null=False, 字段错误, 无 error_code)"""
        hd = HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="API_P6", harddisk_type="SSD")
        api_client.force_authenticate(user=admin_user)
        response = api_client.patch(
            reverse("harddisk-sn-detail", kwargs={"recordcode": hd.recordcode}),
            {"asset_recordcode": None},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["code"] == 400
        # 序列化器层字段错误: data 含 asset_recordcode 字段错误, 无业务 error_code
        assert "asset_recordcode" in response.data["data"]
        assert "error_code" not in response.data["data"]
        hd.refresh_from_db()
        assert hd.asset_recordcode_id == asset.recordcode

    def test_patch_visible_target_rebind_rejected_asset_mismatch(
        self, api_client: APIClient, asset: Any, storage: Any, asset_type: Any
    ) -> None:
        """[G6 边界留痕] 过写门禁角色(system_admin)改挂他部门资产 → 可见性先行放行 → 拒跨资产 ASSET_MISMATCH。

        ASSET_NOT_FOUND 在 PATCH 端点结构性不可构造:唯一过 IsSystemAdmin 的非超管角色是
        system_admin,其行级范围恒无限制(get_department_codes_for_user 对 SYSTEM_ADMIN 返回
        None)→ 他部门资产恒可见 → 走跨资产分支。ASSET_NOT_FOUND 语义由 Service 层守护
        (test_hard_disk_sn_service.py 的 test_update_invisible_target_raises_asset_not_found 已覆盖)。
        本用例锁定 HTTP 层真实可达行为:可见性先行 + 拒跨资产 + DB 归属未变。
        """
        hd = HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="API_P7", harddisk_type="SSD")
        dept_b = Department.objects.create(department_code="D-PATCH-INV", department_name="B部门2")
        emp_b = Employee.objects.create(
            employee_jobcode="EMP-PATCH-INV",
            employee_name="丙",
            employee_department=dept_b,
            employee_phone="13899990103",
        )
        other = Asset.objects.create(
            asset_code="A-PATCH-INV-OTHER",
            asset_name="他部门资产",
            asset_purchase_price=1000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_entry_person_recordcode=emp_b,
            asset_current_status="in_store",
        )
        # superuser(过写门禁 + 行级无限制): 改挂他部门资产 → 可见性放行 → 拒跨资产
        superuser = AuthUser.objects.create_superuser(
            auth_username="PATCH-SU", password=TEST_PASSWORD, auth_phone="13899990104"
        )
        api_client.force_authenticate(user=superuser)
        response = api_client.patch(
            reverse("harddisk-sn-detail", kwargs={"recordcode": hd.recordcode}),
            {"asset_recordcode": other.recordcode},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["data"]["error_code"] == "ASSET_MISMATCH"
        hd.refresh_from_db()
        assert hd.asset_recordcode_id == asset.recordcode

    def test_put_shares_patch_path(self, api_client: APIClient, admin_user: AuthUser, asset: Any) -> None:
        """PUT 同样路由到 update(partial_update → update 接线), 全量字段更新"""
        hd = HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="API_P8", harddisk_type="SSD")
        api_client.force_authenticate(user=admin_user)
        response = api_client.put(
            reverse("harddisk-sn-detail", kwargs={"recordcode": hd.recordcode}),
            {"asset_recordcode": asset.recordcode, "harddisk_sn_code": "API_P8", "harddisk_type": "HDD"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        hd.refresh_from_db()
        assert hd.harddisk_type == "HDD"

"""[M6] 资产类型 PUT/PATCH 下沉 Service 收口测试（CT-4 回归锚）。

范围（第 4 批 · 同型收口与健壮性，定稿步骤 2）：
- S0 补集推导红绿锚：AssetTypeUpdateSerializer 只读补集对 PUT 传
  parent/path/level/type_code 四值不变（DRF 忽略 read-only 字段双保险，
  同 test_department_update_api S0 先例）
- S1 Service 层：白名单生效 / 空 PATCH 无锁早退 / 锁取 None→ASSET_TYPE_NOT_FOUND /
  重名 400+DUPLICATE_ASSET_TYPE_NAME+旧值不变+无审计 / 改名+审计 /
  非白名单键交集丢弃
- S2 API 层：PUT/PATCH 受保护字段忽略、改名生效、重名 400+error_code、
  非管理员 403（AdminWritePermissionMixin 门禁不回归）

断言纪律：重名回滚断言用新查询（Django 实例 setattr 不受 DB 回滚影响，
内存实例断言会假阴）。审计断言套 captureOnCommitCallbacks(execute=True)
（M-13 on_commit 延迟语义，先例 test_asset_type_service.py:188）。
"""

from unittest.mock import patch

import pytest
from django.test import TestCase as DjangoTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.assetmanagement.models import AssetType
from apps.assetmanagement.services.asset_type_service import AssetTypeService
from apps.assetmanagement.tests.factories import AssetTypeFactory
from apps.authusermanagement.models import AuthUser
from apps.authusermanagement.tests.factories import SuperUserFactory
from core.exceptions import AppValidationError
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD


@pytest.fixture
def m6_type(db):
    """M6 测试资产类型（顶级，白名单字段齐备）。"""
    return AssetTypeFactory(type_code="M6_TYPE", type_name="M6类型")


@pytest.fixture
def m6_other(db):
    """M6 重名冲突用第二资产类型。"""
    return AssetTypeFactory(type_code="M6_OTHER", type_name="M6另一类型")


@pytest.fixture
def m6_admin(db):
    """system_admin:(client, user)（superuser 过 IsSystemAdmin，同 admin_auth_user 范式）。"""
    admin = SuperUserFactory.create(auth_username="m6_admin", password=TEST_PASSWORD, auth_phone="13800002901")
    client = APIClient()
    client.force_authenticate(user=admin)
    return client, admin


# ==================== S0 补集推导红绿锚 ====================


@pytest.mark.django_db
class TestAssetTypeUpdateSerializerReadOnlyDerivation:
    """S0: 只读补集推导——受保护字段经序列化器后被忽略（DRF 行为双保险）。"""

    def test_protected_fields_not_in_writable_set(self, m6_type):
        """Meta.read_only_fields 补集含全部受保护字段，白名单四字段可写。"""
        from apps.assetmanagement.serializers.base_model_serializers import AssetTypeUpdateSerializer

        serializer = AssetTypeUpdateSerializer(instance=m6_type)
        writable = {name for name, field in serializer.fields.items() if not field.read_only}
        assert writable == {"type_name", "type_description", "sort_order", "is_active"}
        # 受保护字段必须显式只读（补集推导正确性）；recordcode 为模型 PK 自动只读另计
        protected = {"type_code", "parent", "parent_type_code", "path", "level"}
        assert protected <= {name for name, field in serializer.fields.items() if field.read_only}

    def test_put_with_protected_fields_values_unchanged(self, m6_admin, m6_type, m6_other):
        """PUT 携带 parent/path/level/type_code → 四值不变（红绿锚核心用例）。"""
        client, _admin = m6_admin
        original = (m6_type.parent_id, m6_type.path, m6_type.level, m6_type.type_code)
        resp = client.put(
            reverse("asset-types-detail", kwargs={"recordcode": m6_type.recordcode}),
            {
                "type_name": "M6改名",
                "type_description": "M6新描述",
                "sort_order": 9,
                "is_active": False,
                # 以下受保护字段应被 DRF 忽略（read-only），不得改写
                "parent": m6_other.recordcode,
                "path": "/HACKED",
                "level": 99,
                "type_code": "M6_HACKED",
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        m6_type.refresh_from_db()
        assert (m6_type.parent_id, m6_type.path, m6_type.level, m6_type.type_code) == original
        # 白名单字段生效
        assert m6_type.type_name == "M6改名"
        assert m6_type.type_description == "M6新描述"
        assert m6_type.sort_order == 9
        assert m6_type.is_active is False


# ==================== S1 Service 层 ====================


@pytest.mark.django_db
class TestUpdateAssetTypeService:
    """S1: update_asset_type 白名单/早退/NOT_FOUND/重名映射/审计。"""

    def test_rename_success_writes_audit(self, m6_type):
        """改名生效 + update 审计一条（before/after 含 type_name，operator 透传）。"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            result = AssetTypeService.update_asset_type(
                m6_type.type_code,
                {"type_name": "M6新名称"},
                operator_jobcode="M6_OP",
                operator_name="M6操作员",
            )
        assert result.type_name == "M6新名称"
        fresh = AssetType.objects.get(type_code="M6_TYPE")
        assert fresh.type_name == "M6新名称"
        log = (
            AuditLog.objects.filter(record_code=m6_type.recordcode, app_label="asset_type", operation_type="update")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.operator_jobcode == "M6_OP"
        assert log.operator_name == "M6操作员"
        assert log.before_data == {"type_name": "M6类型"}
        assert log.after_data == {"type_name": "M6新名称"}

    def test_empty_patch_early_return_no_lock_no_audit(self, m6_type):
        """空 PATCH（无白名单字段）→ 无锁早退返回实例，不落审计。"""
        from apps.assetmanagement.selectors import AssetTypeSelector

        with patch.object(AssetTypeSelector, "lock_row_for_update") as mock_lock:
            result = AssetTypeService.update_asset_type(m6_type.type_code, {})
        assert result.type_code == "M6_TYPE"
        mock_lock.assert_not_called()
        assert not AuditLog.objects.filter(app_label="asset_type", operation_type="update").exists()

    def test_empty_patch_not_found_raises(self):
        """空 PATCH 且资产类型不存在 → ASSET_TYPE_NOT_FOUND（与锁路径同文案/错误码）。"""
        with pytest.raises(AppValidationError) as exc_info:
            AssetTypeService.update_asset_type("M6_NO_SUCH", {})
        assert exc_info.value.error_code == "ASSET_TYPE_NOT_FOUND"
        assert "不存在或已删除" in str(exc_info.value.detail)

    def test_lock_path_not_found_raises(self, m6_type):
        """锁路径资产类型不存在（已软删）→ ASSET_TYPE_NOT_FOUND。"""
        AssetType.objects.filter(type_code="M6_TYPE").update(is_deleted=True)
        with pytest.raises(AppValidationError) as exc_info:
            AssetTypeService.update_asset_type("M6_TYPE", {"type_name": "X"})
        assert exc_info.value.error_code == "ASSET_TYPE_NOT_FOUND"

    def test_duplicate_name_maps_400_and_rolls_back(self, m6_type, m6_other):
        """重名 → DUPLICATE_ASSET_TYPE_NAME + 库中旧值未变（新查询断言）+ 无 update 审计。"""
        with pytest.raises(AppValidationError) as exc_info:
            AssetTypeService.update_asset_type(
                m6_type.type_code,
                {"type_name": "M6另一类型"},  # 与 m6_other 重名
                operator_jobcode="M6_OP2",
            )
        assert exc_info.value.error_code == "DUPLICATE_ASSET_TYPE_NAME"
        # 回滚断言：新查询取库中值（内存实例可能被 setattr 污染，不可作断言基）
        fresh = AssetType.objects.get(type_code="M6_TYPE")
        assert fresh.type_name == "M6类型"
        assert not AuditLog.objects.filter(app_label="asset_type", operation_type="update").exists()

    def test_non_whitelist_keys_in_update_data_ignored(self, m6_type):
        """Service 层二次防御：update_data 混入非白名单键（如 path）→ 被交集丢弃不写入。"""
        AssetTypeService.update_asset_type(
            m6_type.type_code,
            {"type_name": "M6交集防御", "path": "/HACKED", "level": 99},
        )
        fresh = AssetType.objects.get(type_code="M6_TYPE")
        assert fresh.type_name == "M6交集防御"
        assert fresh.level == 0

    def test_is_active_toggle_writes_audit(self, m6_type):
        """is_active 属白名单：停用生效 + 审计 after_data 含 is_active。"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            AssetTypeService.update_asset_type(m6_type.type_code, {"is_active": False})
        assert AssetType.objects.get(type_code="M6_TYPE").is_active is False
        log = (
            AuditLog.objects.filter(record_code=m6_type.recordcode, app_label="asset_type", operation_type="update")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.after_data == {"is_active": False}


# ==================== S2 API 层 ====================


@pytest.mark.django_db
class TestAssetTypeUpdateApi:
    """S2: PUT/PATCH 白名单收口的 API 契约。"""

    def test_api_put_duplicate_name_400_error_code(self, m6_admin, m6_type, m6_other):
        """PUT 重名 → 400 + data.error_code=DUPLICATE_ASSET_TYPE_NAME + 旧值未变。"""
        client, _admin = m6_admin
        resp = client.put(
            reverse("asset-types-detail", kwargs={"recordcode": m6_type.recordcode}),
            {"type_name": "M6另一类型"},
            format="json",
        )
        assert resp.status_code == 400, resp.data
        body = resp.json()
        assert body["code"] == 400
        assert body["data"]["error_code"] == "DUPLICATE_ASSET_TYPE_NAME"
        assert AssetType.objects.get(type_code="M6_TYPE").type_name == "M6类型"

    def test_api_patch_partial_rename_success(self, m6_admin, m6_type):
        """PATCH 仅传 type_name → 200 + 改名生效。"""
        client, _admin = m6_admin
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.patch(
                reverse("asset-types-detail", kwargs={"recordcode": m6_type.recordcode}),
                {"type_name": "M6局部改名"},
                format="json",
            )
        assert resp.status_code == 200, resp.data
        assert AssetType.objects.get(type_code="M6_TYPE").type_name == "M6局部改名"

    def test_api_update_regular_user_403(self, db, m6_type):
        """普通用户 PUT → 403（AdminWritePermissionMixin 门禁不回归）。"""
        regular = AuthUser.objects.create_user(auth_username="m6_reg", password=TEST_PASSWORD, auth_phone="13800002902")
        client = APIClient()
        client.force_authenticate(user=regular)
        resp = client.put(
            reverse("asset-types-detail", kwargs={"recordcode": m6_type.recordcode}),
            {"type_name": "X"},
            format="json",
        )
        assert resp.status_code == 403

"""
资产类型 HTTP 端到端测试([批次4/G7])

覆盖 AssetTypeViewSet 8 端点(list/create/retrieve/PUT/PATCH/DELETE/batch-create/
batch-delete)的 HTTP 层契约:
- 响应信封(code==0 / 201 / 400+error_code / 403 / 404 / 401)
- 树字段(parent_type_code/path/level)可见性与 create 派生(level=0、path="/CODE")
- 白名单字段(type_description/sort_order/is_active)PUT/PATCH 生效
- 批量响应键:batch-create 走 BatchResponseHelper.create_response(success_items
  对象列表),batch-delete 走 delete_response(success_ids)——两者键集不同(G7 订正)
- 权限:写操作 IsSystemAdmin(admin_actions),读操作 IsAuthenticated;匿名 401

护栏(已核实豁免名单):
- batch-delete 的 ids 是 type_code 非 recordcode(AssetTypeBatchDeleteSerializer
  help_text"资产类型编码列表" + batch_delete_asset_type(asset_type_codes));
  造数按 type_code 提交
- batch_delete_asset_type 在 scripts/check_duplicate_invariants.py G6_G7_EXEMPT
  豁免(全局字典资源无行级隔离)——不断言 operator 透传,断言软删与 fail_items
- create 锁 201(views/asset_type_view.py:96-98)
- 混合成败仅取逐条失败项(重码/父级缺失/层级超限走 fail_items);批量超限属
  整请求 400(BATCH_SIZE_EXCEEDED 前置抛),不进 fail_items
- 空 ids noop:ensure_batch_size 仅判上限,validate_ids 仅判上限与重复 → 200/total=0

错误码真源:services/asset_type_service.py(DUPLICATE_ASSET_TYPE_CODE/NAME、
PARENT_ASSET_TYPE_NOT_FOUND、ASSET_TYPE_LEVEL_EXCEEDED、ASSET_TYPE_NOT_FOUND、
HAS_RELATED_ASSETS)。
"""

import pytest
from django.test import TestCase as DjangoTestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.assetmanagement.models import AssetType
from apps.assetmanagement.tests.factories import AssetTypeFactory
from apps.authusermanagement.models import AuthUser
from apps.authusermanagement.tests.factories import SuperUserFactory
from apps.usermanagement.models import Employee
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD


@pytest.fixture
def admin_client(db) -> tuple[APIClient, AuthUser]:
    """system_admin 客户端(superuser 过 IsSystemAdmin,同 admin_auth_user 范式)"""
    admin = SuperUserFactory.create(auth_username="g7_admin", password=TEST_PASSWORD, auth_phone="13800007001")
    client = APIClient()
    client.force_authenticate(user=admin)
    return client, admin


@pytest.fixture
def regular_client(db, department) -> tuple[APIClient, AuthUser]:
    """regular_user 客户端(写操作 403,读操作 200)"""
    AuthUser.objects.create_user(auth_username="g7_regular", password=TEST_PASSWORD, auth_phone="13800007002")
    Employee.objects.create(
        employee_jobcode="g7_regular",
        employee_name="G7常规用户",
        employee_department=department,
        role="regular_user",
        employee_phone="13800007003",
    )
    user = AuthUser.objects.get(auth_username="g7_regular")
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


def _list_url() -> str:
    return reverse("asset-types-list")


def _detail_url(recordcode: str) -> str:
    return reverse("asset-types-detail", kwargs={"recordcode": recordcode})


@pytest.mark.django_db
class TestAssetTypeViewSetAPI:
    """[G7] AssetTypeViewSet 8 端点 HTTP 端到端契约"""

    # ==================== GET list ====================

    def test_list_success_envelope_and_tree_fields(self, admin_client) -> None:
        """list → 200 + code==0 + results/count + 树字段(parent_type_code/path/level)可见"""
        client, _admin = admin_client
        parent = AssetTypeFactory(type_code="G7_TLP", type_name="G7树父")
        child = AssetType.objects.create(
            type_code="G7_TLC",
            type_name="G7树子",
            parent=parent,
            level=1,
            path=f"/{parent.type_code}/G7_TLC",
        )
        resp = client.get(_list_url())
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["code"] == 0
        data = resp.data["data"]
        assert "results" in data and "count" in data
        row = next(r for r in data["results"] if r["recordcode"] == child.recordcode)
        assert row["type_code"] == "G7_TLC"
        assert row["level"] == 1
        assert row["path"] == f"/{parent.type_code}/G7_TLC"
        assert row["parent_type_code"] == "G7_TLP"

    def test_list_pagination_and_filters(self, admin_client) -> None:
        """page/page_size 生效 + type_code/type_name/level 过滤 + search + ordering"""
        client, _admin = admin_client
        AssetTypeFactory(type_code="G7_F1", type_name="G7筛选一")
        AssetTypeFactory(type_code="G7_F2", type_name="G7筛选二", parent=None)
        # type_code 过滤
        resp = client.get(_list_url(), {"type_code": "G7_F1"})
        codes = [r["type_code"] for r in resp.data["data"]["results"]]
        assert codes == ["G7_F1"]
        # level 过滤(顶级 level=0)
        resp = client.get(_list_url(), {"level": 0})
        assert all(r["level"] == 0 for r in resp.data["data"]["results"])
        # search(type_code/type_name)
        resp = client.get(_list_url(), {"search": "G7筛选"})
        assert all("G7筛选" in r["type_name"] or "G7筛选" in r["type_code"] for r in resp.data["data"]["results"])
        # ordering
        resp = client.get(_list_url(), {"ordering": "type_code"})
        ordered = [r["type_code"] for r in resp.data["data"]["results"]]
        assert ordered == sorted(ordered)
        # page_size
        resp = client.get(_list_url(), {"page_size": 1})
        assert len(resp.data["data"]["results"]) <= 1

    def test_list_regular_user_200(self, regular_client, asset_type) -> None:
        """登录普通用户读面 200(全局字典资源,§4.2.1 豁免)"""
        client, _user = regular_client
        resp = client.get(_list_url())
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["code"] == 0

    def test_list_anonymous_401(self, api_client) -> None:
        """匿名 list → 401"""
        resp = api_client.get(_list_url())
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    # ==================== POST create ====================

    def test_create_success_201_and_derived_fields(self, admin_client) -> None:
        """create → 201 + code==0 + DB(level=0、path="/CODE"、recordcode)+ 审计"""
        client, _admin = admin_client
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.post(
                _list_url(),
                {"type_code": "G7_NEW", "type_name": "G7新建类型"},
                format="json",
            )
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        assert resp.data["code"] == 0
        created = AssetType.objects.get(type_code="G7_NEW")
        assert created.level == 0
        assert created.path == "/G7_NEW"
        assert created.recordcode
        log = AuditLog.objects.filter(app_label="asset_type", operation_type="create").order_by("-id").first()
        assert log is not None

    def test_create_duplicate_code_400(self, admin_client, asset_type) -> None:
        """重码 → 400 + DUPLICATE_ASSET_TYPE_CODE"""
        client, _admin = admin_client
        resp = client.post(
            _list_url(),
            {"type_code": asset_type.type_code, "type_name": "G7重码"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data["data"]["error_code"] == "DUPLICATE_ASSET_TYPE_CODE"

    def test_create_duplicate_name_400(self, admin_client, asset_type) -> None:
        """重名 → 400 + DUPLICATE_ASSET_TYPE_NAME(DB 约束兜底)"""
        client, _admin = admin_client
        AssetTypeFactory(type_code="G7_NAMEX", type_name="G7唯一名")
        resp = client.post(
            _list_url(),
            {"type_code": "G7_NAMEY", "type_name": "G7唯一名"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data["data"]["error_code"] == "DUPLICATE_ASSET_TYPE_NAME"

    def test_create_parent_by_recordcode_derives_level_path(self, admin_client) -> None:
        """create 经 parent(recordcode) 挂父 → level=1 + path 派生(父级语义的 HTTP 可达路径)。

        注: parent_type_code 在 AssetTypeSerializer 是只读(source="parent.type_code"),
        create 的 validated_data 不含该键 → Service 收 None 走顶级分支。
        PARENT_ASSET_TYPE_NOT_FOUND / ASSET_TYPE_LEVEL_EXCEEDED 在 HTTP 层不可构造,
        由 Service 层守护(test_asset_type_service.py 的
        test_create_with_nonexistent_parent_type_code_raises / test_create_exceeds_max_level_raises)。
        """
        client, _admin = admin_client
        parent = AssetType.objects.create(type_code="G7_PAR", type_name="G7父级", level=0, path="/G7_PAR")
        resp = client.post(
            _list_url(),
            {"type_code": "G7_CHD", "type_name": "G7子级", "parent": parent.recordcode},
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        child = AssetType.objects.get(type_code="G7_CHD")
        assert child.level == 1
        assert child.parent_id == parent.recordcode
        assert child.path == "/G7_PAR/G7_CHD"

    def test_create_anonymous_401(self, api_client) -> None:
        """匿名 create → 401"""
        resp = api_client.post(_list_url(), {"type_code": "G7_ANON", "type_name": "匿名"}, format="json")
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    # ==================== GET retrieve ====================

    def test_retrieve_success_all_fields(self, admin_client, asset_type) -> None:
        """retrieve → 200 + 全字段"""
        client, _admin = admin_client
        resp = client.get(_detail_url(asset_type.recordcode))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["code"] == 0
        data = resp.data["data"]
        for key in ("recordcode", "type_code", "type_name", "parent_type_code", "path", "level", "is_active"):
            assert key in data

    def test_retrieve_nonexistent_404(self, admin_client) -> None:
        """不存在 recordcode → 404"""
        client, _admin = admin_client
        resp = client.get(_detail_url("NO-SUCH-RC"))
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_numeric_pk_variant(self, admin_client, asset_type) -> None:
        """数字 pk 路径变体(RecordcodeLookupMixin digit 分支)→ 200"""
        client, _admin = admin_client
        resp = client.get(_detail_url(str(asset_type.pk)))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["data"]["recordcode"] == asset_type.recordcode

    def test_retrieve_anonymous_401(self, api_client, asset_type) -> None:
        """匿名 retrieve → 401"""
        resp = api_client.get(_detail_url(asset_type.recordcode))
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    # ==================== PUT / PATCH ====================

    def test_put_whitelist_fields_effective(self, admin_client, asset_type) -> None:
        """PUT 白名单字段(type_description/sort_order/is_active)生效"""
        client, _admin = admin_client
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.put(
                _detail_url(asset_type.recordcode),
                {"type_name": "G7改名称", "type_description": "G7新描述", "sort_order": 7, "is_active": False},
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        asset_type.refresh_from_db()
        assert asset_type.type_name == "G7改名称"
        assert asset_type.type_description == "G7新描述"
        assert asset_type.sort_order == 7
        assert asset_type.is_active is False

    def test_patch_duplicate_name_400(self, admin_client, asset_type) -> None:
        """PATCH 重名 → 400 + DUPLICATE_ASSET_TYPE_NAME"""
        client, _admin = admin_client
        AssetTypeFactory(type_code="G7_PN_X", type_name="G7改名冲突名")
        resp = client.patch(_detail_url(asset_type.recordcode), {"type_name": "G7改名冲突名"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data["data"]["error_code"] == "DUPLICATE_ASSET_TYPE_NAME"

    def test_patch_nonexistent_404(self, admin_client) -> None:
        """PATCH 不存在 → 404"""
        client, _admin = admin_client
        resp = client.patch(_detail_url("NO-SUCH-RC"), {"type_name": "X"}, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_patch_anonymous_401(self, api_client, asset_type) -> None:
        """匿名 PATCH → 401"""
        resp = api_client.patch(_detail_url(asset_type.recordcode), {"type_name": "X"}, format="json")
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    # ==================== DELETE ====================

    def test_delete_success_soft_delete_and_audit(self, admin_client) -> None:
        """DELETE → 200 + 软删(all_objects.is_deleted)+ 审计 delete"""
        client, _admin = admin_client
        target = AssetTypeFactory(type_code="G7_DEL", type_name="G7待删")
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.delete(_detail_url(target.recordcode))
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert AssetType.objects.filter(type_code="G7_DEL").count() == 0
        assert AssetType.all_objects.get(type_code="G7_DEL").is_deleted is True
        log = AuditLog.objects.filter(app_label="asset_type", operation_type="delete").order_by("-id").first()
        assert log is not None

    def test_delete_with_related_assets_400(self, admin_client, asset, asset_type) -> None:
        """关联资产存在 → 400 + HAS_RELATED_ASSETS"""
        client, _admin = admin_client
        # asset fixture 已挂 asset_type
        resp = client.delete(_detail_url(asset_type.recordcode))
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data["data"]["error_code"] == "HAS_RELATED_ASSETS"

    def test_delete_nonexistent_404(self, admin_client) -> None:
        """DELETE 不存在 → 404"""
        client, _admin = admin_client
        resp = client.delete(_detail_url("NO-SUCH-RC"))
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_already_deleted_400(self, admin_client) -> None:
        """已软删 → 400 + ASSET_TYPE_NOT_FOUND(get_object 经软删过滤 404,Service 兜底)"""
        client, _admin = admin_client
        target = AssetTypeFactory(type_code="G7_DEL2", type_name="G7已删")
        AssetType.objects.filter(type_code="G7_DEL2").update(is_deleted=True)
        # 软删后 get_object 过滤 → 404(视图层),非 Service 的 ASSET_TYPE_NOT_FOUND
        resp = client.delete(_detail_url(target.recordcode))
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_regular_user_403(self, regular_client, asset_type) -> None:
        """普通用户 DELETE → 403(写门禁)"""
        client, _user = regular_client
        resp = client.delete(_detail_url(asset_type.recordcode))
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_delete_anonymous_401(self, api_client, asset_type) -> None:
        """匿名 DELETE → 401"""
        resp = api_client.delete(_detail_url(asset_type.recordcode))
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    # ==================== POST batch-create ====================

    def test_batch_create_success_keys(self, admin_client) -> None:
        """batch-create → 200 + total/success_count/fail_count/success_items/fail_items"""
        client, _admin = admin_client
        resp = client.post(
            reverse("asset-types-batch-create"),
            {
                "items": [
                    {"type_code": "G7_BC1", "type_name": "G7批建一"},
                    {"type_code": "G7_BC2", "type_name": "G7批建二"},
                ]
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["code"] == 0
        data = resp.data["data"]
        assert set(data.keys()) == {"total", "success_count", "fail_count", "success_items", "fail_items"}
        assert data["total"] == 2
        assert data["success_count"] == 2
        assert data["fail_count"] == 0
        assert len(data["success_items"]) == 2
        assert AssetType.objects.filter(type_code__in=["G7_BC1", "G7_BC2"]).count() == 2

    def test_batch_create_mixed_success_fail(self, admin_client, asset_type) -> None:
        """混合成败:重码/父级缺失走 fail_items(逐条失败,键为 index + B-8 input_data 回写)。

        fail_items 键 = item_key 默认 'index'(batch_execute 默认),非 type_code;
        错误码经 B-8 防御层以 input_data 回写用户原始提交。
        """
        client, _admin = admin_client
        AssetTypeFactory(type_code="G7_MIX_DUP", type_name="G7混合重码")
        resp = client.post(
            reverse("asset-types-batch-create"),
            {
                "items": [
                    {"type_code": "G7_MIX_OK", "type_name": "G7混合成功"},
                    {"type_code": "G7_MIX_DUP", "type_name": "G7混合重码"},
                    {"type_code": "G7_MIX_ORPHAN", "type_name": "G7混合孤儿", "parent_type_code": "NO_SUCH"},
                ]
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        data = resp.data["data"]
        assert data["total"] == 3
        assert data["success_count"] == 1
        assert data["fail_count"] == 2
        # fail_items 按 index 对齐提交顺序(0=成功不入,1=重码,2=孤儿)
        fail_by_index = {item["index"]: item for item in data["fail_items"]}
        assert fail_by_index[1]["error_code"] == "DUPLICATE_ASSET_TYPE_CODE"
        assert fail_by_index[2]["error_code"] == "PARENT_ASSET_TYPE_NOT_FOUND"
        # B-8: input_data 以用户原始提交回写(无损还原业务编码)
        assert fail_by_index[1]["input_data"]["type_code"] == "G7_MIX_DUP"
        assert fail_by_index[2]["input_data"]["type_code"] == "G7_MIX_ORPHAN"
        assert AssetType.objects.filter(type_code="G7_MIX_OK").count() == 1

    def test_batch_create_over_limit_400(self, admin_client) -> None:
        """超 100 条 → 整请求 400(序列化器 validate_items 前置拦,不进 fail_items)"""
        client, _admin = admin_client
        items = [{"type_code": f"G7_BIG{i:04d}", "type_name": f"G7大批{i:04d}"} for i in range(101)]
        resp = client.post(reverse("asset-types-batch-create"), {"items": items}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_batch_create_regular_user_403(self, regular_client) -> None:
        """普通用户 batch-create → 403"""
        client, _user = regular_client
        resp = client.post(reverse("asset-types-batch-create"), {"items": []}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_batch_create_malformed_items_400(self, admin_client) -> None:
        """items 畸形(缺 type_code)→ 400"""
        client, _admin = admin_client
        resp = client.post(reverse("asset-types-batch-create"), {"items": [{"type_name": "无码"}]}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    # ==================== POST batch-delete ====================

    def test_batch_delete_success_ids_key(self, admin_client) -> None:
        """batch-delete → 200 + success_ids 键集(与 batch-create 的 success_items 不同);ids=type_code"""
        client, _admin = admin_client
        target = AssetTypeFactory(type_code="G7_BD1", type_name="G7批删一")
        resp = client.post(reverse("asset-types-batch-delete"), {"ids": [target.type_code]}, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        data = resp.data["data"]
        assert set(data.keys()) == {"total", "success_count", "fail_count", "success_ids", "fail_items"}
        assert data["success_ids"] == [target.type_code]
        assert data["fail_count"] == 0
        assert AssetType.all_objects.get(type_code="G7_BD1").is_deleted is True

    def test_batch_delete_empty_ids_noop(self, admin_client) -> None:
        """空 ids → 200 + total=0(ensure_batch_size 仅判上限,validate_ids 仅判上限与重复)"""
        client, _admin = admin_client
        resp = client.post(reverse("asset-types-batch-delete"), {"ids": []}, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        data = resp.data["data"]
        assert data["total"] == 0
        assert data["success_count"] == 0
        assert data["fail_count"] == 0

    def test_batch_delete_partial_fail_fail_items(self, admin_client) -> None:
        """部分失败:不存在的 type_code 走 fail_items(不断言 operator 透传,豁免名单)"""
        client, _admin = admin_client
        target = AssetTypeFactory(type_code="G7_BD2", type_name="G7批删二")
        resp = client.post(
            reverse("asset-types-batch-delete"), {"ids": [target.type_code, "NO_SUCH_CODE"]}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        data = resp.data["data"]
        assert data["total"] == 2
        assert data["success_count"] == 1
        assert data["fail_count"] == 1
        assert data["fail_items"][0]["id"] == "NO_SUCH_CODE"
        assert AssetType.all_objects.get(type_code="G7_BD2").is_deleted is True

    def test_batch_delete_regular_user_403(self, regular_client, asset_type) -> None:
        """普通用户 batch-delete → 403"""
        client, _user = regular_client
        resp = client.post(reverse("asset-types-batch-delete"), {"ids": [asset_type.type_code]}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_batch_delete_anonymous_401(self, api_client) -> None:
        """匿名 batch-delete → 401"""
        resp = api_client.post(reverse("asset-types-batch-delete"), {"ids": ["X"]}, format="json")
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

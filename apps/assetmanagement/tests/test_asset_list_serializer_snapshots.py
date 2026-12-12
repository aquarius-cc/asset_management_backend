"""
资产列表序列化器人员姓名快照 fallback 测试（BF-223/3-3）

覆盖 AssetListSerializer 三 name 字段（entry_person_name / applicant_name /
manager_name）的快照兜底：
- 活数据优先：嵌套员工在场 → 取 employee_name
- 快照兜底：嵌套员工为空（硬删 SET_NULL）→ 取 0026/0027 快照列
- 两侧皆空 → None（对齐 CharField allow_null 输出，保 schema 零 diff）

造数说明：快照列由 Asset.save() 的 _derive_employee_snapshots 派生，FK=None 时
快照被覆盖为 ""。真实「硬删后快照保留」场景须绕过 save() 覆盖，用 queryset.update()
直写快照列（对齐 0026/0027 backfill 的 bulk_update 形态）。

N+1 锚说明：for_list() 的 defer("asset_description") 与 Meta.fields 冲突致 DRF
逐行补查（既有形态，非 3-3 引入，见活账本留痕）。本锚只钉 3-3 真实承诺——三 name
来自已 select_related 的 employee 表，其查询数不随行数线性增长。
"""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.assetmanagement.models import Asset
from apps.assetmanagement.serializers.asset_crud_serializers import (
    AssetListSerializer,
    _person_name_with_snapshot,
)
from apps.assetmanagement.tests.factories import AssetFactory


class _Emp:
    """最小嵌套员工替身：仅提供 employee_name 属性供 helper getattr。"""

    def __init__(self, name: str | None):
        self.employee_name = name


# 三组人员列：(FK 属性前缀, 快照列, 序列化字段名)
_PERSON_FIELDS = [
    ("asset_entry_person", "asset_entry_person_name_snapshot", "entry_person_name"),
    ("asset_applicant", "asset_applicant_name_snapshot", "applicant_name"),
    ("asset_manager", "asset_manager_name_snapshot", "manager_name"),
]


def _make_asset_with_snapshot(db, storage, asset_type, fk_prefix, snap_col, snap_value):
    """造「嵌套员工已硬删 + 快照保留」资产：工厂建（FK=None）→ update() 直写快照列绕过 save() 覆盖。"""
    asset = AssetFactory(
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        **{f"{fk_prefix}_recordcode": None},
    )
    # 绕过 _derive_employee_snapshots（save() 会把 FK=None 的快照覆盖为 ""）
    Asset.objects.filter(pk=asset.pk).update(**{snap_col: snap_value})
    asset.refresh_from_db()
    return asset


@pytest.mark.django_db
class TestPersonNameWithSnapshotHelper:
    """helper 三态单测（纯函数，不走 DB）"""

    def test_live_takes_priority(self):
        assert _person_name_with_snapshot(_Emp("活人"), "快照名") == "活人"

    def test_fallback_to_snapshot_when_nested_none(self):
        assert _person_name_with_snapshot(None, "快照名") == "快照名"

    def test_fallback_to_snapshot_when_name_empty(self):
        assert _person_name_with_snapshot(_Emp(""), "快照名") == "快照名"

    def test_both_empty_returns_none(self):
        assert _person_name_with_snapshot(None, None) is None
        assert _person_name_with_snapshot(_Emp(""), "") is None

    @pytest.mark.parametrize(("fk_prefix", "snap_col", "name_field"), _PERSON_FIELDS)
    def test_three_groups_snapshot_fallback(self, db, storage, asset_type, fk_prefix, snap_col, name_field):
        """三组人员列同构：嵌套空+快照有值 → 快照名（走真实 serializer）"""
        asset = _make_asset_with_snapshot(db, storage, asset_type, fk_prefix, snap_col, "快照姓名")
        data = AssetListSerializer(asset).data
        assert data[name_field] == "快照姓名"


@pytest.mark.django_db
class TestAssetListSerializerPersonNameFallback:
    """list 端点三 name 字段快照兜底 + N+1 回归锚"""

    def test_live_employee_shows_employee_name(self, db, storage, asset_type, employee):
        """嵌套员工在场 → 取活姓名（employee_name），快照不参与"""
        asset = AssetFactory(
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_entry_person_recordcode=employee,
            asset_applicant_recordcode=employee,
            asset_manager_recordcode=employee,
        )
        data = AssetListSerializer(asset).data
        assert data["entry_person_name"] == employee.employee_name
        assert data["applicant_name"] == employee.employee_name
        assert data["manager_name"] == employee.employee_name

    def test_three_fields_null_when_both_empty(self, db, storage, asset_type):
        """三组 FK 全空且快照为空串 → 三 name 均 None"""
        asset = AssetFactory(asset_storage_recordcode=storage, asset_type_recordcode=asset_type)
        data = AssetListSerializer(asset).data
        assert data["entry_person_name"] is None
        assert data["applicant_name"] is None
        assert data["manager_name"] is None

    def test_hard_deleted_employee_shows_snapshot_via_endpoint(
        self, api_client, admin_auth_user, db, storage, asset_type
    ):
        """硬删员工后 list 端点显示快照姓名（端到端 CT-4 锚）"""
        api_client.force_authenticate(user=admin_auth_user)
        asset = _make_asset_with_snapshot(
            db, storage, asset_type, "asset_entry_person", "asset_entry_person_name_snapshot", "已删入库人"
        )
        url = reverse("assets-list")
        response = api_client.get(url)
        assert response.status_code == 200
        rows = [r for r in response.data["data"]["results"] if r["recordcode"] == asset.recordcode]
        assert rows, "目标资产未出现在列表"
        assert rows[0]["entry_person_name"] == "已删入库人"

    def test_person_name_fields_do_not_add_queries(
        self, api_client, admin_auth_user, db, storage, asset_type, employee
    ):
        """N+1 锚：三 name 来自已 select_related 的 employee 表，查询数不随行数线性增长

        既有形态：for_list() 的 defer("asset_description") 与 Meta.fields 冲突致 DRF
        逐行补查（am_asset 单行查询随 N 增长）。本锚不修既有 N+1（活账本留痕），只钉
        3-3 承诺——employee 表相关查询不随行数增长（三 name 无额外 employee 查询）。
        """
        api_client.force_authenticate(user=admin_auth_user)
        for i in range(50):
            AssetFactory(
                asset_code=f"P1{i:04d}",
                asset_storage_recordcode=storage,
                asset_type_recordcode=asset_type,
                asset_entry_person_recordcode=employee,
                asset_applicant_recordcode=employee,
                asset_manager_recordcode=employee,
            )
        url = reverse("assets-list")
        with CaptureQueriesContext(connection) as ctx:
            response = api_client.get(url, {"page_size": 50})
        assert response.status_code == 200
        # employee 表相关查询：仅主 SELECT 的 3 个 LEFT JOIN（select_related 三人员 FK），
        # 不随 50 行增长。deferred 补查只涉 am_asset，不涉 am_employee。
        employee_queries = [q for q in ctx.captured_queries if "am_employee" in q["sql"]]
        assert len(employee_queries) <= 1, (
            f"三 name 触发额外 employee 查询: {len(employee_queries)} 条（预期 ≤1：仅主 SELECT 的 JOIN）"
        )

"""BF-231 详情序列化器三字段 FK 悬空防御测试（替身直调 + .data 白盒 + HTTP 详情）。

范围（对照 BF-231 冻结执行规格）：
- 第一层（主证据，CT-4）：@pytest.mark.parametrize 参数化 (method_name, fk_attr) 三组；
  用 __getattr__ 仅在访问目标 FK 时抛 ObjectDoesNotExist 的替身对象，直接调用
  UnregisteredAssetDetailSerializer().get_*，断言返回 None 且不抛异常；同时加入正常路径
  对照（用真实 db 夹具构造 FK，断言三个 dict 形状逐键不变，防「过度修复」）。
- 第二层：.data 白盒——造一条同时挂 approver/related_asset/result_asset 的记录；
  row.refresh_from_db() 清 fields_cache；同时 patch Employee._base_manager.get_queryset
  与 Asset._base_manager.get_queryset 抛各自 DoesNotExist；断言三字段为 None、其余字段正常；
  并补「未 patch 时三字段为正常 dict」的对照。
- 第三层：HTTP 详情端点——用 unregisteredasset:unregisteredasset-detail（kwargs unregistered_code）
  + 已登录夹具，同样 patch 后断言 200 且三字段 null。

CT-4 先红后绿：三 get_* 方法在 BF-231 修复前必红（if obj.<fk>: 直取冒泡 500），
修复后转绿——红态证据见活账本 BF-231 登记段。

ID-2 陷阱注记：BF-230 既有用例（test_discovery_person_integrity.py:344）可能因
objects.create 留 fields_cache 而假绿（描述符走 _base_manager 非 objects）——本批新测试
以「替身直调 + 强制 refresh_from_db()」为主证据，规避同类假绿。
"""

from datetime import date
from unittest import mock

import pytest

from apps.assetmanagement.models import Asset
from apps.unregisteredasset.models import UnregisteredAsset
from apps.unregisteredasset.serializers import UnregisteredAssetDetailSerializer
from apps.usermanagement.models import Employee


# ==================== 第一层：替身直调三 get_*（主证据，CT-4）====================


class _DanglingFKProxy:
    """替身对象：仅在访问指定 FK 属性时抛 ObjectDoesNotExist。"""

    def __init__(self, target_attr: str):
        self._target_attr = target_attr

    def __getattr__(self, name: str):
        if name == self._target_attr:
            from django.core.exceptions import ObjectDoesNotExist

            raise ObjectDoesNotExist(f"mock: {name} 悬空")
        # 其他属性返回 None（模拟 obj 上其他字段存在但本测试不关心）
        return None


@pytest.mark.parametrize(
    "method_name,fk_attr",
    [
        ("get_approver", "approver"),
        ("get_related_asset", "related_asset"),
        ("get_result_asset", "result_asset"),
    ],
)
def test_dangling_fk_returns_none_without_exception(method_name: str, fk_attr: str):
    """第一层主证据：替身直调三 get_* → 修复前 if obj.<fk>: 必外泄异常（3 failed）；
    修复后 try/except ObjectDoesNotExist 回退 None（全绿）。不依赖数据库、不依赖 patch 命中。"""
    serializer = UnregisteredAssetDetailSerializer()
    proxy = _DanglingFKProxy(fk_attr)

    # 修复前：proxy.approver / proxy.related_asset / proxy.result_asset 抛 ObjectDoesNotExist
    # 直接冒泡，pytest 捕获为 FAILED（红态证据）
    # 修复后：try/except 捕获，返回 None（转绿）
    result = getattr(serializer, method_name)(proxy)
    assert result is None, f"{method_name} 应返回 None 而非外泄异常"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method_name,fk_attr,expected_keys",
    [
        ("get_approver", "approver", {"jobcode", "name"}),
        ("get_related_asset", "related_asset", {"code", "name"}),
        ("get_result_asset", "result_asset", {"code", "name", "status"}),
    ],
)
def test_normal_path_returns_dict_shape(
    method_name: str,
    fk_attr: str,
    expected_keys: set[str],
    employee: Employee,
    existing_asset: Asset,
    storage,
    asset_type,
):
    """正常路径对照：FK 存在时三 get_* 仍返回原 dict 形状，防「过度修复」吞有效数据。"""
    row = UnregisteredAsset.objects.create(
        scenario_type="s1_no_record",
        discovery_date=date(2024, 6, 1),
        discovery_location="会议室A",
        discovery_person=employee,
        asset_name="正常路径对照资产",
        unregistered_asset_type=asset_type,
        unregistered_asset_storage=storage,
        approver=employee,
        related_asset=existing_asset,
        result_asset=existing_asset,
    )

    serializer = UnregisteredAssetDetailSerializer()
    result = getattr(serializer, method_name)(row)

    assert isinstance(result, dict), f"{method_name} 正常路径应返回 dict"
    assert set(result.keys()) == expected_keys, f"{method_name} 键集合不匹配"


# ==================== 第二层：.data 白盒（refresh_from_db + patch _base_manager）====================


@pytest.mark.django_db
def test_data_whitebox_dangling_all_three_fields_none(
    employee: Employee,
    existing_asset: Asset,
    storage,
    asset_type,
):
    """第二层：.data 白盒——造数挂三 FK → refresh_from_db 清 fields_cache → patch
    Employee._base_manager.get_queryset 与 Asset._base_manager.get_queryset 抛 DoesNotExist →
    断言三字段为 None、其余字段正常。"""
    row = UnregisteredAsset.objects.create(
        scenario_type="s1_no_record",
        discovery_date=date(2024, 6, 1),
        discovery_location="会议室A",
        discovery_person=employee,
        asset_name="白盒三字段悬空资产",
        unregistered_asset_type=asset_type,
        unregistered_asset_storage=storage,
        approver=employee,
        related_asset=existing_asset,
        result_asset=existing_asset,
    )
    row.refresh_from_db()  # 清 fields_cache（防 ID-2 陷阱：objects.create 可能留缓存）

    def _raise_employee(*_args, **_kwargs):
        raise Employee.DoesNotExist("mock: approver 悬空")

    def _raise_asset(*_args, **_kwargs):
        raise Asset.DoesNotExist("mock: related_asset/result_asset 悬空")

    with mock.patch.object(Employee._base_manager, "get_queryset", _raise_employee):
        with mock.patch.object(Asset._base_manager, "get_queryset", _raise_asset):
            data = UnregisteredAssetDetailSerializer(row).data

    # 三字段悬空 → 回退 None（BF-231 修复后）
    assert data["approver"] is None
    assert data["related_asset"] is None
    assert data["result_asset"] is None

    # 其余字段正常（未悬空）
    assert data["unregistered_code"] == row.unregistered_code
    assert data["asset_name"] == "白盒三字段悬空资产"
    assert data["discovery_person"] is not None  # discovery_person 未悬空


@pytest.mark.django_db
def test_data_whitebox_normal_path_three_fields_dict(
    employee: Employee,
    existing_asset: Asset,
    storage,
    asset_type,
):
    """第二层对照：未 patch 时三字段为正常 dict（防「过度修复」）。"""
    row = UnregisteredAsset.objects.create(
        scenario_type="s1_no_record",
        discovery_date=date(2024, 6, 1),
        discovery_location="会议室A",
        discovery_person=employee,
        asset_name="白盒正常路径资产",
        unregistered_asset_type=asset_type,
        unregistered_asset_storage=storage,
        approver=employee,
        related_asset=existing_asset,
        result_asset=existing_asset,
    )

    data = UnregisteredAssetDetailSerializer(row).data

    # 三字段正常 → 返回 dict
    assert isinstance(data["approver"], dict)
    assert set(data["approver"].keys()) == {"jobcode", "name"}

    assert isinstance(data["related_asset"], dict)
    assert set(data["related_asset"].keys()) == {"code", "name"}

    assert isinstance(data["result_asset"], dict)
    assert set(data["result_asset"].keys()) == {"code", "name", "status"}


# ==================== 第三层：HTTP 详情端点（200 + 三字段 null）====================


@pytest.mark.django_db
def test_http_detail_endpoint_dangling_returns_200_with_null_fields(
    admin_auth_user,
    employee: Employee,
    existing_asset: Asset,
    storage,
    asset_type,
):
    """第三层：HTTP 详情端点——patch 后断言 200 且三字段 null（证明 500 在 API 层消失）。

    使用 admin_auth_user（系统管理员）绕过行级隔离（employee 夹具无部门角色会 403）。
    """
    from django.urls import reverse
    from rest_framework.test import APIClient

    row = UnregisteredAsset.objects.create(
        scenario_type="s1_no_record",
        discovery_date=date(2024, 6, 1),
        discovery_location="会议室A",
        discovery_person=employee,
        asset_name="HTTP详情悬空资产",
        unregistered_asset_type=asset_type,
        unregistered_asset_storage=storage,
        approver=employee,
        related_asset=existing_asset,
        result_asset=existing_asset,
    )
    row.refresh_from_db()  # 清 fields_cache

    client = APIClient()
    client.force_authenticate(user=admin_auth_user)
    url = reverse("unregisteredasset:unregisteredasset-detail", kwargs={"unregistered_code": row.unregistered_code})

    def _raise_employee(*_args, **_kwargs):
        raise Employee.DoesNotExist("mock: approver 悬空")

    def _raise_asset(*_args, **_kwargs):
        raise Asset.DoesNotExist("mock: related_asset/result_asset 悬空")

    with mock.patch.object(Employee._base_manager, "get_queryset", _raise_employee):
        with mock.patch.object(Asset._base_manager, "get_queryset", _raise_asset):
            response = client.get(url)

    # 修复前：if obj.<fk>: 直取冒泡 500 → response.status_code == 500（红态）
    # 修复后：try/except 回退 None → response.status_code == 200 且三字段 null（转绿）
    assert response.status_code == 200, f"HTTP 详情应 200 而非 500，实际 {response.status_code}"

    # 响应为信封结构 {"code": 0, "data": {...}}（test_api.py:88-89 范式）
    envelope = response.json()
    assert envelope["code"] == 0
    data = envelope["data"]
    assert data["approver"] is None
    assert data["related_asset"] is None
    assert data["result_asset"] is None

    # 其余字段正常
    assert data["unregistered_code"] == row.unregistered_code
    assert data["asset_name"] == "HTTP详情悬空资产"

"""【6-2 收口】StorageViewSet statistics 与 list 同口径回归。

背景（审查发现 6-2）：statistics 原用 _base_queryset() 直接聚合，与 get_queryset()
分叉——带 ?keyword= 时 list 是筛选子集而 statistics 仍统计全量。收口后 statistics
改调 get_queryset()，两端点分母一致。

【边界（刻意不覆盖）】?storage_type= 等声明式筛选参数仅经 filter_queryset() 作用于
list（ResponseWrapperMixin.list 调 filter_queryset(get_queryset())），statistics
action 不过 filter_queryset——该分叉登记在案、不在本批范围（叠加断言必误红）。
本文件只断言：无参与 ?keyword= 两场景下两口径一致，且软删除行恒不计入。

路由前提已实证：GET /api/v1/assets/storages/statistics/ 解析到 statistics action
（未被 {recordcode} 详情路由遮蔽）；list 响应计数落点为 data.count（分页器与
ResponseWrapperMixin 双路同形）。
"""

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.assetmanagement.models import Storage
from apps.assetmanagement.tests.factories import StorageFactory
from apps.authusermanagement.tests.factories import AuthUserFactory
from core.tests import TEST_PASSWORD


@pytest.fixture
def storage_api_client(db):
    """storage 读面仅需 IsAuthenticated（AdminWritePermissionMixin 只管写 action）。"""
    user = AuthUserFactory.create(auth_username="stat_reader", password=TEST_PASSWORD, auth_phone="13800000003")
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _total_storages(resp):
    assert resp.status_code == status.HTTP_200_OK
    return resp.data["data"]["total_storages"]


def _list_count(resp):
    assert resp.status_code == status.HTTP_200_OK
    return resp.data["data"]["count"]


@pytest.mark.django_db
def test_soft_deleted_storage_excluded_from_statistics(storage_api_client, storage):
    """软删除仓库不计入 total_storages（口径基础，收口前后均须成立）。"""
    storage.delete()  # BaseModel.delete() → is_deleted=True
    resp = storage_api_client.get(reverse("storages-statistics"))
    assert _total_storages(resp) == 0


@pytest.mark.django_db
def test_statistics_matches_list_without_params(storage_api_client, storage):
    """无参数：statistics 分母 == list 总数（同一 _base_queryset 口径）。"""
    StorageFactory(storage_code="ST-STAT-2", storage_name="口径仓二", storage_address="测试地点")
    list_resp = storage_api_client.get(reverse("storages-list"))
    stats_resp = storage_api_client.get(reverse("storages-statistics"))
    assert _total_storages(stats_resp) == _list_count(list_resp) == 2


@pytest.mark.django_db
def test_statistics_follows_keyword_same_as_list(storage_api_client, storage):
    """带 ?keyword=：两口径同为筛选子集（收口前 statistics 仍统计全量 → 此处先红）。"""
    StorageFactory(storage_code="ST-OTHER-9", storage_name="无关仓库", storage_address="别处")
    keyword = "S001"  # 命中 storage 夹具（storage_code="S001"），不命中 ST-OTHER-9
    list_resp = storage_api_client.get(reverse("storages-list"), {"keyword": keyword})
    stats_resp = storage_api_client.get(reverse("storages-statistics"), {"keyword": keyword})
    assert _list_count(list_resp) == 1
    assert _total_storages(stats_resp) == 1
    # 反证：无 keyword 时两口径仍为全量（keyword 只收窄子集，不影响无参口径）
    assert _total_storages(storage_api_client.get(reverse("storages-statistics"))) == 2


@pytest.mark.django_db
def test_statistics_queryset_entry_is_get_queryset(storage_api_client, storage):
    """结构断言：statistics 的取行入口是 get_queryset()（防回退到 _base_queryset 直连）。"""
    # 取行语句为 get_queryset() 且不再调用 _base_queryset（剥离注释后断言，
    # 防回退到 _base_queryset 直连；注释中的留痕文字不参与判定）
    import inspect
    import re

    from apps.assetmanagement.views.storage_view import StorageViewSet

    source = inspect.getsource(StorageViewSet.statistics)
    code_only = "\n".join(line for line in source.splitlines() if not line.strip().startswith("#"))
    assert re.search(r"queryset\s*=\s*self\.get_queryset\(\)", code_only)
    assert "_base_queryset" not in code_only
    # 数据面：get_queryset 的 keyword 分支与 _base_queryset 同含软删过滤
    assert Storage.objects.filter(is_deleted=False).count() == 1

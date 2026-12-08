"""[批次1/S3] /auth/users/ search 门面参数启用回归（search 由声明变运行时消费）。

定性订正（Fact-1）：此前 AuthUserViewSet.list() 直接调 AuthUserSelector.list_all_users()，
从不经过 filter_queryset，且全 app 无 search_fields——baseline 声明的 search
（api-schema-baseline.json:11439-11446）是 spectacular 按全局 DEFAULT_FILTER_BACKENDS
（config/settings/base.py:192-196）自动追加的门面参数，运行时从未消费（前端 S4 审计
所述「清空后仍按旧词过滤」实为列表恒未过滤）。本批按 DR-3 收敛至 Selector 层：
list_all_users(search) + strip 归一，字段集 auth_username/email/auth_phone（对齐
admin.py:26 检索面），icontains 跨字段 OR。

CT-1/CT-4：Selector 语义锚定 + 视图层 search 透传集成（含空白/缺失不过滤、
无参零回归护栏）。
"""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.authusermanagement.selectors import AuthUserSelector
from apps.authusermanagement.tests.factories import AuthUserFactory, SuperUserFactory


LIST_URL = "/api/v1/auth/users/"


@pytest.fixture
def admin_client(db):
    """system_admin 客户端（list 需 IsSystemAdmin；superuser 经 get_user_role 映射）"""
    admin = SuperUserFactory(auth_username="sysadmin_search")
    client = APIClient()
    client.force_authenticate(user=admin)
    return client


@pytest.fixture
def search_users(db):
    """三个搜索字段可区分用户（命中面覆盖 username/email/phone）"""
    return [
        AuthUserFactory(auth_username="alice_search", email="alice@search.com", auth_phone="13911110001"),
        AuthUserFactory(auth_username="bob_search", email="bob@search.com", auth_phone="13911110002"),
        AuthUserFactory(auth_username="carol_x", email="carol@other.com", auth_phone="13911110003"),
    ]


@pytest.mark.django_db
class TestListAllUsersSearch:
    """list_all_users(search) Selector 语义锚定"""

    def test_no_arg_returns_all_users_zero_regression(self, search_users):
        names = [u.auth_username for u in AuthUserSelector.list_all_users()]
        assert names == ["alice_search", "bob_search", "carol_x"]

    def test_search_hits_each_field_icontains_or(self, search_users):
        assert [u.auth_username for u in AuthUserSelector.list_all_users(search="alice")] == ["alice_search"]
        assert [u.auth_username for u in AuthUserSelector.list_all_users(search="bob@")] == ["bob_search"]
        assert [u.auth_username for u in AuthUserSelector.list_all_users(search="13911110003")] == ["carol_x"]
        # 跨字段 OR：同一关键词跨字段命中多行（大小写不敏感）
        hit = {u.auth_username for u in AuthUserSelector.list_all_users(search="SEARCH")}
        assert hit == {"alice_search", "bob_search"}

    def test_search_case_insensitive(self, search_users):
        assert [u.auth_username for u in AuthUserSelector.list_all_users(search="ALICE")] == ["alice_search"]

    def test_search_miss_returns_empty(self, search_users):
        assert list(AuthUserSelector.list_all_users(search="zzz_not_exist")) == []

    @pytest.mark.parametrize("blank", ["", "   ", None])
    def test_blank_or_none_means_no_filter(self, search_users, blank):
        assert len(list(AuthUserSelector.list_all_users(search=blank))) == 3


@pytest.mark.django_db
class TestAuthUserListSearchPassthrough:
    """视图层 search 透传集成（信封 = CustomPageNumberPagination success_response 包装）"""

    def test_list_search_filters_results(self, admin_client, search_users):
        resp = admin_client.get(LIST_URL, {"search": "alice"})
        assert resp.status_code == status.HTTP_200_OK, resp.data
        results = resp.data["data"]["results"]
        assert [item["auth_username"] for item in results] == ["alice_search"]
        assert resp.data["data"]["count"] == 1

    def test_list_blank_search_returns_full(self, admin_client, search_users):
        resp = admin_client.get(LIST_URL, {"search": "   "})
        assert resp.status_code == status.HTTP_200_OK
        names = {item["auth_username"] for item in resp.data["data"]["results"]}
        # 全集 = 夹具 3 行 + admin 行（默认 page_size=20 单页全覆盖）
        assert names == {"alice_search", "bob_search", "carol_x", "sysadmin_search"}

    def test_list_without_search_zero_regression(self, admin_client, search_users):
        resp = admin_client.get(LIST_URL)
        assert resp.status_code == status.HTTP_200_OK
        names = {item["auth_username"] for item in resp.data["data"]["results"]}
        assert names == {"alice_search", "bob_search", "carol_x", "sysadmin_search"}

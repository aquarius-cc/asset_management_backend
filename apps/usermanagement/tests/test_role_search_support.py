"""[批次1/S3] /users/roles/ search 门面参数启用回归（search 由声明变运行时消费）。

定性订正（Fact-1）：RoleViewSet 全文件无 search_fields，ResponseWrapperMixin.list()
（core/mixins.py:92-112）虽经 filter_queryset，但 SearchFilter 无字段天然空转——
baseline role 端点声明的 search（api-schema-baseline.json:15546-15553）同为门面参数。
本批按 DR-3 收敛至 Selector 层：RoleSelector.list_roles(search) + RoleViewSet.get_queryset
覆盖（照 UserRoleViewSet:210-214 的 swagger_fake_view 守卫模式）。

门控设计：仅 list 动作消费 search——非 list 动作（retrieve/update/destroy 经
get_object）保持现行为，防止有效角色被 search 参数滤出 404（门控守卫用例锁定）。
filter_backends 不置空：OrderingFilter 继续生效（baseline :15519 ordering 声明与
运行时一致）；SearchFilter/DjangoFilterBackend 无字段天然空转。

CT-1/CT-4：视图层 search 透传集成 + 门控回归护栏。
"""

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.authusermanagement.tests.factories import SuperUserFactory
from apps.usermanagement.models import Role


ROLES_URL = reverse("roles-list")


@pytest.fixture
def admin_client(db):
    """system_admin 客户端（roles 读面 P3-9 收口：IsSystemAdmin）"""
    admin = SuperUserFactory(auth_username="sysadmin_roles_s3")
    client = APIClient()
    client.force_authenticate(user=admin)
    return client


@pytest.fixture
def role_rows(db):
    """三个可区分角色（code/name 命中面）"""
    Role.objects.create(role_code="s3_role_alpha", role_name="Alpha角色", role_level=1)
    Role.objects.create(role_code="s3_role_beta", role_name="Beta角色", role_level=2)
    Role.objects.create(role_code="s3_role_gamma", role_name="Gamma角色", role_level=3)


@pytest.mark.django_db
class TestRoleListSearchPassthrough:
    """RoleViewSet list search 透传集成（信封 = CustomPageNumberPagination success_response 包装）"""

    def test_roles_list_search_filters_results(self, admin_client, role_rows):
        resp = admin_client.get(ROLES_URL, {"search": "alpha"})
        assert resp.status_code == status.HTTP_200_OK, resp.data
        codes = [item["role_code"] for item in resp.data["data"]["results"]]
        assert codes == ["s3_role_alpha"]

    def test_roles_list_blank_search_returns_full(self, admin_client, role_rows):
        resp = admin_client.get(ROLES_URL, {"search": "   "})
        assert resp.status_code == status.HTTP_200_OK
        codes = {item["role_code"] for item in resp.data["data"]["results"]}
        # 动态库真值对照（先红跑实测：fresh 库含 RBAC 种子角色——硬编码名单脆弱）
        assert codes == {r.role_code for r in Role.objects.filter(is_deleted=False)}

    def test_retrieve_with_search_param_unaffected_gating(self, admin_client, role_rows):
        """门控守卫：retrieve+?search 不消费 search——有效角色不被滤出 404（现行为不变式）"""
        role = Role.objects.get(role_code="s3_role_alpha")
        resp = admin_client.get(
            reverse("roles-detail", kwargs={"pk": role.pk}), {"search": "zzz_not_exist"}
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data

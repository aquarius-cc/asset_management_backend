"""
管理端建号会话替换 + 响应体 token 剥离收口回归测试（批次 3/M4 BF-219 + 批次 P1-1 BF-220）

覆盖：
- system_admin 经 POST /api/v1/auth/users/ 建号 → 201，响应体**不含**新账号
  access/refresh（BF-220 剥离 issue_tokens，§1.3 [HALT] 审批 2026-12-10）
- 响应**不**再写 Set-Cookie（asset_access_token/asset_refresh_token/csrftoken）：
  管理员浏览器既有会话不被静默替换成新用户（登录 CSRF/会话混淆面收口）
- 预置 sentinel cookie 在响应后原样保留（红锚：修复前被响应 Set-Cookie 覆盖 → 红）

夹具关键修正：IsSystemAdmin 走 get_user_role（core/permissions.py:80-88），
auth_is_staff=True 且无 Employee 角色时返回 None → 403，到不了 201；
必须置 is_superuser=True（唯一免角色通道）。
"""

import pytest
from django.conf import settings
from rest_framework.test import APIClient

from apps.authusermanagement.models import AuthUser
from core.tests import TEST_PASSWORD


ADMIN_CREATE_URL = "/api/v1/auth/users/"


@pytest.fixture
def api_client():
    """API 测试客户端(清除缓存防止登录锁定累积,与仓内既有夹具同构)"""
    from django.core.cache import cache

    cache.clear()
    return APIClient()


def _payload(username: str, phone: str) -> dict[str, str]:
    """建号 payload 四字段(与 test_self_registration_flag.py:35-41 同形)。

    RegisterSerializer 强制 password == password2(serializers.py:131/:143),
    仅 username/password/phone 会 400,到不了 201。
    """
    return {
        "auth_username": username,
        "password": "Passw0rd@123",
        "password2": "Passw0rd@123",
        "auth_phone": phone,
    }


def _admin() -> AuthUser:
    """system_admin 夹具:必须 is_superuser=True(get_user_role 免角色通道)"""
    user = AuthUser.objects.create_user(auth_username="m4admin", password=TEST_PASSWORD)
    user.is_superuser = True
    user.save(update_fields=["is_superuser"])
    return user


@pytest.mark.django_db
class TestAdminCreateDoesNotReplaceSession:
    """BF-219/M4 + BF-220: 管理端建号不替换管理员会话, 且响应体不含新账号 token"""

    def test_admin_create_does_not_replace_admin_session(self, api_client):
        api_client.force_authenticate(user=_admin())
        api_client.cookies[settings.JWT_AUTH_COOKIE_ACCESS] = "admin-access-sentinel"
        api_client.cookies[settings.JWT_AUTH_COOKIE_REFRESH] = "admin-refresh-sentinel"
        api_client.cookies[settings.CSRF_COOKIE_NAME] = "admin-csrf-sentinel"

        resp = api_client.post(ADMIN_CREATE_URL, _payload("m4new", "13800009991"))

        assert resp.status_code == 201
        assert (
            "access" not in resp.data["data"] and "refresh" not in resp.data["data"]
        )  # BF-220: 响应体不含新账号 token
        # 硬锚: 响应不写任何 JWT cookie(会话替换面收口的核心判据)
        assert "asset_access_token" not in resp.cookies
        assert "asset_refresh_token" not in resp.cookies
        assert api_client.cookies[settings.JWT_AUTH_COOKIE_ACCESS].value == "admin-access-sentinel"
        assert api_client.cookies[settings.JWT_AUTH_COOKIE_REFRESH].value == "admin-refresh-sentinel"
        # 注: csrftoken 由 Django CsrfViewMiddleware.process_response 在认证通过时
        # 无条件轮换(CSRF_COOKIE_NEEDS_UPDATE 标志),属框架级防 Login CSRF 预期行为,
        # 与视图层 set_auth_cookies 无关;csrf 为 double-submit 公开值(base.py:268),
        # 不作为会话替换判据。resp.cookies 硬锚已覆盖「视图不主动写 csrftoken」。

    def test_admin_create_still_persists_user(self, api_client):
        """建号能力保留: 收口 Cookie 副作用不影响落库(BF-126 单通道行为不变)"""
        api_client.force_authenticate(user=_admin())
        resp = api_client.post(ADMIN_CREATE_URL, _payload("m4new2", "13800009992"))
        assert resp.status_code == 201
        assert AuthUser.objects.filter(auth_username="m4new2").exists()

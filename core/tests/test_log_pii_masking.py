"""
日志标识脱敏接入点回归（BF-261 发现 7-5）

红点（对未掩码接入实现必红）：
- TestThrottleLogMasking.test_phone_login_lockout_logs_masked —— 手机号登录
  锁定 warning（record_failure :148）不得含完整手机号。
- TestThrottleLogMasking.test_locked_account_logs_masked —— allow_request :118
  锁定中分支同口径。
- TestThrottleLogMasking.test_cache_key_unmasked —— 缓存键 _fail_key 仍用
  原始 username（业务语义不变，仅日志面掩码）。
- TestAdapterDescriptionMasking —— audit_adapter description 掩码、
  record_code 库内关联键不动（残余待拍板口径）。
- TestLoggingMixinMasking —— mixins._log_user_identifier 单源掩码 +
  匿名/未认证回退 + 非手机号零误伤；perform_* 三方法接线经源码结构断言。

夹具纪律：throttles 与 test_login_lockout_throttle.py 同构（mock cache + caplog）；
mixin 用 SimpleNamespace request 直调单源函数（不依赖 router 上下文）。
"""

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from core.mixins import LoggingMixin
from core.throttles import LoginLockoutThrottle


PHONE = "13812345678"
MASKED_PHONE = "138****5678"


def _phone_request() -> SimpleNamespace:
    return SimpleNamespace(data={"auth_username": PHONE}, META={})


@pytest.fixture
def fake_cache(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock()
    fake.get.return_value = 0
    monkeypatch.setattr("core.throttles.cache", fake)
    return fake


class TestThrottleLogMasking:
    """throttles 锁定日志掩码（record_failure :148 / allow_request :118）"""

    def test_phone_login_lockout_logs_masked(self, fake_cache: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
        """record_failure 阈值 warning 不得含完整手机号"""
        fake_cache.add.return_value = False
        fake_cache.incr.return_value = LoginLockoutThrottle.LOCKOUT_THRESHOLD
        with caplog.at_level(logging.WARNING, logger="core.throttles"):
            LoginLockoutThrottle().record_failure(_phone_request(), None)
        assert "登录锁定触发" in caplog.text
        assert PHONE not in caplog.text
        assert MASKED_PHONE in caplog.text

    def test_locked_account_logs_masked(self, fake_cache: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
        """allow_request 锁定中分支 warning 不得含完整手机号"""
        fake_cache.get.return_value = LoginLockoutThrottle.LOCKOUT_THRESHOLD + 1
        with caplog.at_level(logging.WARNING, logger="core.throttles"):
            assert LoginLockoutThrottle().allow_request(_phone_request(), None) is False
        assert PHONE not in caplog.text
        assert MASKED_PHONE in caplog.text

    def test_cache_key_unmasked(self, fake_cache: MagicMock) -> None:
        """缓存键 _fail_key 仍用原始 username（业务语义不变）"""
        fake_cache.add.return_value = True
        LoginLockoutThrottle().record_failure(_phone_request(), None)
        called_key = fake_cache.add.call_args[0][0]
        assert called_key == f"login_fail_{PHONE}_unknown"


class TestAdapterDescriptionMasking:
    """audit_adapter description 掩码 / record_code 不动"""

    def test_login_description_masked(self) -> None:
        """log_login description 掩码手机号、record_code 保持原始（残余待拍板）"""
        from apps.authusermanagement.audit_adapter import AuthAuditAdapter

        captured: dict[str, Any] = {}

        def _fake_log(*args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        with patch("core.audit_service.GenericAuditService.log_login", side_effect=_fake_log):
            AuthAuditAdapter.log_login(SimpleNamespace(auth_username=PHONE, email="a@b.c"))
        assert captured["description"] == f"用户登录: {MASKED_PHONE}"
        assert captured["record_code"] == PHONE  # 库内关联键不动

    def test_register_description_masked(self) -> None:
        """log_register description 同口径掩码、record_code 不动"""
        from apps.authusermanagement.audit_adapter import AuthAuditAdapter

        captured: dict[str, Any] = {}

        def _fake_log(*args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        with patch("core.audit_service.GenericAuditService.log_create", side_effect=_fake_log):
            AuthAuditAdapter.log_register(SimpleNamespace(auth_username=PHONE, email="a@b.c"))
        assert captured["description"] == f"用户注册: {MASKED_PHONE}"
        assert captured["record_code"] == PHONE


class _FakeAuthUser:
    """AuthUser 测试替身：__str__ 返回 auth_username（与 models.py:194-196 真实形态一致）"""

    def __init__(self, auth_username: str, is_authenticated: bool = True) -> None:
        self.auth_username = auth_username
        self.is_authenticated = is_authenticated

    def __str__(self) -> str:
        return str(self.auth_username)


def _mixin_with_user(username: str | None) -> LoggingMixin:
    mixin = LoggingMixin()
    user = None if username is None else _FakeAuthUser(username)
    mixin.request = SimpleNamespace(user=user)  # type: ignore[attr-defined]
    return mixin


class TestLoggingMixinMasking:
    """mixins._log_user_identifier 单源掩码 + perform_* 接线结构断言"""

    @pytest.mark.parametrize(
        ("username", "expected"),
        [(PHONE, MASKED_PHONE), ("emp-001", "emp-001"), (None, "anonymous")],
    )
    def test_log_user_identifier(self, username: str | None, expected: str) -> None:
        """单源函数：手机号掩码、工号原样、无 user 回退 anonymous"""
        assert _mixin_with_user(username)._log_user_identifier() == expected

    def test_unauthenticated_falls_back_to_anonymous(self) -> None:
        """is_authenticated=False（匿名访问者）回退 anonymous，不落标识"""
        mixin = LoggingMixin()
        mixin.request = SimpleNamespace(user=_FakeAuthUser(PHONE, is_authenticated=False))  # type: ignore[attr-defined]
        assert mixin._log_user_identifier() == "anonymous"

    @pytest.mark.parametrize("method", ["perform_create", "perform_update", "perform_destroy"])
    def test_perform_methods_wired_to_single_source(self, method: str) -> None:
        """perform_* 三方法源码均经 _log_user_identifier 单源（接线结构断言，防回退明文 f-string）"""
        import inspect

        source = inspect.getsource(getattr(LoggingMixin, method))
        assert "_log_user_identifier()" in source
        assert "self.request.user}" not in source

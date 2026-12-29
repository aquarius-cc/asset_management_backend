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


class TestThrottleLogNoIPLeak:
    """【BF-261 R6】throttles 日志不泄露明文 IP（mask_ip 掩码后仅前两段保留）"""

    def test_lockout_log_masks_ip(self, fake_cache: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
        """allow_request :121 锁定中日志 IP 经 mask_ip（192.168.1.100 → 192.168.*.*）"""
        # 构造带 META 的 request（_client_ip 从 META 取 IP）
        request = SimpleNamespace(data={"auth_username": PHONE}, META={"REMOTE_ADDR": "192.168.1.100"})
        throttle = LoginLockoutThrottle()
        fake_cache.get.return_value = 5  # 触发锁定中分支

        with caplog.at_level(logging.WARNING, logger="core.throttles"):
            throttle.allow_request(request, MagicMock())

        # 日志含掩码 IP（192.168.*.*），不含完整 IP（192.168.1.100）
        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("192.168.*.*" in msg for msg in warning_msgs), f"日志应含掩码 IP: {warning_msgs}"
        assert not any("192.168.1.100" in msg for msg in warning_msgs), f"日志不应含完整 IP: {warning_msgs}"

    def test_record_failure_log_masks_ip(self, fake_cache: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
        """record_failure :155 锁定触发日志 IP 经 mask_ip"""
        request = SimpleNamespace(data={"auth_username": PHONE}, META={"REMOTE_ADDR": "10.0.0.1"})
        throttle = LoginLockoutThrottle()
        # 模拟 cache.add 失败（键已存在）+ cache.incr 返回 5（达阈值触发锁定）
        fake_cache.add.return_value = False
        fake_cache.incr.return_value = 5

        with caplog.at_level(logging.WARNING, logger="core.throttles"):
            throttle.record_failure(request, MagicMock())

        # 日志含掩码 IP（10.0.*.*），不含完整 IP（10.0.0.1）
        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("10.0.*.*" in msg for msg in warning_msgs), f"日志应含掩码 IP: {warning_msgs}"
        assert not any("10.0.0.1" in msg for msg in warning_msgs), f"日志不应含完整 IP: {warning_msgs}"


class TestThrottleNoFailKeyLeak:
    """【BF-261 R5】throttles 竞态日志不泄露 fail_key（含明文 username+IP）"""

    def test_increment_fail_count_race_no_fail_key(
        self, fake_cache: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """_increment_fail_count :139 竞态 warning 改固定文案（不含 fail_key 值）"""
        throttle = LoginLockoutThrottle()
        # 模拟 cache.add 失败（键已存在）+ cache.incr 抛 ValueError（竞态）
        fake_cache.add.return_value = False
        fake_cache.incr.side_effect = ValueError("key expired")

        with caplog.at_level(logging.WARNING, logger="core.throttles"):
            count = throttle._increment_fail_count("login_fail_13812345678_192.168.1.100")

        # 日志为固定文案，不含 fail_key 值（13812345678/192.168.1.100/login_fail_）
        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("重试种入" in msg for msg in warning_msgs), f"日志应为固定文案: {warning_msgs}"
        assert not any("13812345678" in msg for msg in warning_msgs), f"日志不应含手机号: {warning_msgs}"
        assert not any("192.168.1.100" in msg for msg in warning_msgs), f"日志不应含 IP: {warning_msgs}"
        assert not any("login_fail_" in msg for msg in warning_msgs), f"日志不应含 fail_key 前缀: {warning_msgs}"
        # 竞态后按新窗口 1 计（不抛出）
        assert count == 1


class TestR8JobcodeMasking:
    """【BF-261 R8】R8 四处日志点 jobcode 掩码（audit/operation_log_service/repair_asset_service/notification_service）"""

    def test_audit_context_jobcode_masked(self, caplog: pytest.LogCaptureFixture) -> None:
        """audit.py:87,94 operator_jobcode 经 mask_login_identifier（手机号掩码）"""
        from apps.assetmanagement.audit import AuditContext

        # 构造 AuditContext 触发 __exit__ 日志（成功与异常分支）
        with caplog.at_level(logging.INFO, logger="apps.assetmanagement.audit"):
            with AuditContext("update", "ASSET-001") as ctx:
                ctx.operator_name = "张三"
                ctx.operator_jobcode = PHONE  # 手机号工号

        # 成功分支日志：jobcode 掩码（138****5678），不含明文（13812345678）
        info_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert any(MASKED_PHONE in msg for msg in info_msgs), f"成功日志应含掩码 jobcode: {info_msgs}"
        assert not any(PHONE in msg for msg in info_msgs), f"成功日志不应含明文 jobcode: {info_msgs}"

    def test_audit_context_exception_jobcode_masked(self, caplog: pytest.LogCaptureFixture) -> None:
        """audit.py:94 异常分支 jobcode 掩码同口径"""
        from apps.assetmanagement.audit import AuditContext

        with caplog.at_level(logging.WARNING, logger="apps.assetmanagement.audit"):
            try:
                with AuditContext("delete", "ASSET-002") as ctx:
                    ctx.operator_name = "李四"
                    ctx.operator_jobcode = PHONE
                    raise ValueError("audit-test-error")
            except ValueError:
                pass

        # 异常分支日志：jobcode 掩码 + exception_type（A5/OC-3 硬防线）
        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(MASKED_PHONE in msg for msg in warning_msgs), f"异常日志应含掩码 jobcode: {warning_msgs}"
        assert not any(PHONE in msg for msg in warning_msgs), f"异常日志不应含明文 jobcode: {warning_msgs}"
        assert any("exception_type=ValueError" in msg for msg in warning_msgs), (
            f"异常日志应含 exception_type: {warning_msgs}"
        )

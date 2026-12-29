"""【BF-267】check_error_reporting 命令测试。

mock sentry_sdk 的 capture_message/flush，覆盖默认检查通过/失败退出码、--smoke 调用、
PII 不进入消息。无 DSN 时绝不发起外网请求。
"""

from unittest.mock import patch

import pytest
from django.core.management import call_command


class TestCheckErrorReportingDefault:
    """默认只读核验模式（无 --smoke）"""

    def test_both_channels_configured_passes(self, settings, capsys):
        """SENTRY_DSN 与 LOG_STACK_FRAMES 均已配置 → 检查通过（exit 0）"""
        settings.SENTRY_DSN = "https://fake@sentry.io/123"
        settings.LOG_STACK_FRAMES = True

        call_command("check_error_reporting")

        captured = capsys.readouterr()
        assert "PASSED" in captured.out
        assert "SENTRY_DSN: configured" in captured.out
        assert "LOG_STACK_FRAMES: True" in captured.out

    def test_missing_both_channels_fails(self, settings):
        """SENTRY_DSN 与 LOG_STACK_FRAMES 均空/false → 检查失败（exit 1）"""
        settings.SENTRY_DSN = ""
        settings.LOG_STACK_FRAMES = False

        with pytest.raises(SystemExit) as exc_info:
            call_command("check_error_reporting")

        assert exc_info.value.code == 1

    def test_dsn_only_passes(self, settings):
        """仅 SENTRY_DSN 配置（LOG_STACK_FRAMES=False）→ 通过（Sentry 为唯一出口）"""
        settings.SENTRY_DSN = "https://fake@sentry.io/123"
        settings.LOG_STACK_FRAMES = False

        call_command("check_error_reporting")

        # 通过即绿（无 SystemExit 异常）
        assert True

    def test_frames_only_passes(self, settings):
        """仅 LOG_STACK_FRAMES=True（SENTRY_DSN 空）→ 通过（受控帧摘要应急通道）。

        注：SENTRY_DSN 空时命令会 errors.append 提示，但因 LOG_STACK_FRAMES=True
        满足「至少一项」，故不触发 sys.exit(1)——仅输出排障指引到 stderr，stdout 仍 PASSED。
        """
        settings.SENTRY_DSN = ""
        settings.LOG_STACK_FRAMES = True

        # 命令不因 DSN 空而拒绝（帧开关满足 BF-267 fail-closed）
        call_command("check_error_reporting")

        # 通过即绿（无 SystemExit 异常）
        assert True

    def test_dsn_preview_does_not_leak_full_value(self, settings, capsys):
        """DSN 预览仅前 8 字符 + ***，不泄露完整值"""
        settings.SENTRY_DSN = "https://abc123def456@sentry.io/789"
        settings.LOG_STACK_FRAMES = False

        call_command("check_error_reporting")

        captured = capsys.readouterr()
        # 命令输出 DSN 前 8 字符 + ***（https://abc123def456 → https://ab***，但实际取 [:8] 为 https://***）
        # 修正断言：前 8 字符为 "https://a"（含协议头），完整值不可见
        assert "https://" in captured.out
        assert "abc123def456" not in captured.out
        assert "sentry.io/789" not in captured.out


class TestCheckErrorReportingSmoke:
    """--smoke 模式（发无 PII 测试事件）。

    mock 策略：命令内 `import sentry_sdk` 为局部导入，用 patch("sentry_sdk.xxx") mock 模块级函数。
    """

    def test_smoke_sends_message_and_flush(self, settings):
        """--smoke 且 DSN/SDK 均已配置 → capture_message + flush 调用"""
        settings.SENTRY_DSN = "https://fake@sentry.io/123"
        settings.LOG_STACK_FRAMES = False

        # mock sentry_sdk 模块级函数（避免真实外网请求）
        mock_capture = patch("sentry_sdk.capture_message").start()
        mock_flush = patch("sentry_sdk.flush").start()
        try:
            call_command("check_error_reporting", "--smoke")

            # capture_message 被调用且无 PII（仅固定文案）
            mock_capture.assert_called_once_with("deployment-error-reporting-smoke", level="info")
            mock_flush.assert_called_once_with(timeout=5.0)
        finally:
            patch.stopall()

    def test_smoke_without_dsn_fails(self, settings):
        """--smoke 但 SENTRY_DSN 空 → 失败（exit 1，不发外网请求）"""
        settings.SENTRY_DSN = ""
        settings.LOG_STACK_FRAMES = False

        mock_capture = patch("sentry_sdk.capture_message").start()
        try:
            with pytest.raises(SystemExit) as exc_info:
                call_command("check_error_reporting", "--smoke")

            assert exc_info.value.code == 1
            # sentry_sdk.capture_message 未被调用（无 DSN 时绝不发起外网请求）
            mock_capture.assert_not_called()
        finally:
            patch.stopall()

    def test_smoke_message_has_no_pii(self, settings):
        """--smoke 消息不含 PII（仅固定文案，无用户数据/IP/手机号）"""
        settings.SENTRY_DSN = "https://fake@sentry.io/123"
        settings.LOG_STACK_FRAMES = False

        mock_capture = patch("sentry_sdk.capture_message").start()
        patch("sentry_sdk.flush").start()
        try:
            call_command("check_error_reporting", "--smoke")

            # 捕获 capture_message 的第一个参数（消息文案）
            call_args = mock_capture.call_args
            message = call_args[0][0] if call_args[0] else call_args[1].get("message", "")

            # 固定文案，无动态数据
            assert message == "deployment-error-reporting-smoke"
            # 无 PII 特征（邮箱/手机号/IP/用户名字符串）
            assert "@" not in message
            assert not any(char.isdigit() for char in message)
        finally:
            patch.stopall()

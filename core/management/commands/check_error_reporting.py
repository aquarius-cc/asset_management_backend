"""【BF-267 7-3】生产错误追踪可查性自检命令。

只读核验 SENTRY_DSN 有效性、sentry_sdk 可导入性、LOG_STACK_FRAMES 生效值；
--smoke 时发一条不含 PII 的 sentry_sdk.capture_message 并 flush，供部署侧确认
Sentry 事件实际可达。缺失时返回非零并给排障指引。

A5/OC-3 硬防线：本命令不打印完整 DSN、不泄露任何 PII；无 DSN 时绝不发起外网请求。
"""

from __future__ import annotations

import sys
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Check error-reporting readiness (Sentry DSN / LOG_STACK_FRAMES / sentry_sdk)"

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--smoke",
            action="store_true",
            help="Send a non-PII test event to Sentry and flush (requires valid DSN + sdk)",
        )

    def _check_sentry_sdk(self) -> bool:
        """Check if sentry_sdk is importable; return True if available."""
        try:
            import sentry_sdk  # noqa: F401

            self.stdout.write("sentry_sdk: importable")
            return True
        except ImportError:
            self.stdout.write("sentry_sdk: NOT importable (pip install sentry-sdk)")
            return False

    def _check_dsn_and_frames(self, log_stack_frames: bool) -> tuple[str, list[str]]:
        """Check SENTRY_DSN and LOG_STACK_FRAMES; return (dsn_preview, errors)."""
        errors: list[str] = []
        sentry_dsn = getattr(settings, "SENTRY_DSN", None) or ""

        if sentry_dsn:
            dsn_preview = sentry_dsn[:8] + "***"
            self.stdout.write(f"SENTRY_DSN: configured ({dsn_preview})")
            return sentry_dsn, errors

        self.stdout.write("SENTRY_DSN: not configured")
        # 【BF-267】DSN empty but frame switch True → only WARN (satisfies "at least one" without triggering failure)
        if not log_stack_frames:
            errors.append("SENTRY_DSN is empty; configure it or set LOG_STACK_FRAMES=true (BF-267 fail-closed)")
        else:
            self.stdout.write(
                self.style.WARNING(
                    "  WARN: SENTRY_DSN empty but LOG_STACK_FRAMES=true satisfies BF-267 (at least one channel)"
                )
            )

        return sentry_dsn, errors

    def _run_smoke(self, sentry_dsn: str, sdk_available: bool) -> list[str]:
        """Run --smoke mode: send non-PII test event; return errors."""
        errors: list[str] = []

        if not sentry_dsn:
            errors.append("--smoke requires SENTRY_DSN to be configured")
            return errors

        if not sdk_available:
            errors.append("--smoke requires sentry_sdk to be importable")
            return errors

        try:
            import sentry_sdk

            # No PII: only fixed message, no user data/IP/phone number
            sentry_sdk.capture_message("deployment-error-reporting-smoke", level="info")
            sentry_sdk.flush(timeout=5.0)  # flush is a module-level function (not client.flush)
            self.stdout.write(self.style.SUCCESS("--smoke: test event sent to Sentry"))
        except Exception as exc:
            errors.append(f"--smoke failed: {type(exc).__name__}: {exc}")

        return errors

    def handle(self, *args: Any, **options: Any) -> None:
        smoke: bool = options.get("smoke", False)
        errors: list[str] = []

        # 1. LOG_STACK_FRAMES effective value (AR-4 default-deny)
        log_stack_frames = getattr(settings, "LOG_STACK_FRAMES", False)
        self.stdout.write(f"LOG_STACK_FRAMES: {log_stack_frames}")

        # 2. SENTRY_DSN and LOG_STACK_FRAMES check
        sentry_dsn, dsn_errors = self._check_dsn_and_frames(log_stack_frames)
        errors.extend(dsn_errors)

        # 3. sentry_sdk importability
        sdk_available = self._check_sentry_sdk()
        if not sdk_available:
            errors.append("sentry_sdk is not installed; run pip install sentry-sdk")

        # 4. Both channels empty check (same criteria as production.py fail-closed)
        if not sentry_dsn and not log_stack_frames:
            errors.append(
                "Both SENTRY_DSN and LOG_STACK_FRAMES are unset; production will refuse to start "
                "(BF-267 fail-closed: at least one error-reporting channel required)"
            )

        # 5. --smoke mode
        if smoke:
            errors.extend(self._run_smoke(sentry_dsn, sdk_available))

        # 6. Summary: non-zero exit if errors + troubleshooting guide
        if errors:
            self.stderr.write(self.style.ERROR("\n=== Error-reporting check FAILED ==="))
            for err in errors:
                self.stderr.write(f"  - {err}")
            self.stderr.write(
                "\nTroubleshooting:\n"
                "  1. Set SENTRY_DSN in .env (get DSN from Sentry project settings)\n"
                "  2. Or set LOG_STACK_FRAMES=true for controlled frame summaries (relative paths only)\n"
                "  3. Install sentry-sdk: pip install sentry-sdk\n"
                "  4. Re-run: python manage.py check_error_reporting [--smoke]\n"
            )
            sys.exit(1)

        self.stdout.write(self.style.SUCCESS("\n=== Error-reporting check PASSED ==="))

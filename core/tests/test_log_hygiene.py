"""日志卫生结构门 v2（OC-3/BF-208 口径固化）

两个 AST 扫描器 + 允许清单守卫 + 自测 + 行为断言：
- 结构门：生产代码（排除 tests/migrations/docs/conftest/隐藏目录）中
  exc_info 关键字与 logger.exception 恰为 0（BF-208 收口后）。
- message 守卫：logger.*(f"{e}" / str(e) / 惰性 %s 裸异常名) 恰等于 EXC_MSG_ALLOWLIST
  （gap1 残留 3 处登记下批；修完清空清单，守卫转红提醒）。
- 自测：tmp_path 夹具固化扫描器形态判定与排除规则（含 P-1/P-2 防误红锚）。
- 行为：_safe_log / GenericAuditService 写失败路径 capture_exception_safe 恰一次、
  日志只留 exception_type、原文与 exc_info 不落盘。
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from unittest import mock

import pytest
from django.db import transaction
from django.test import TestCase


_BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent

# 文件相对路径 → 允许的 message 级 str(exc) 出现次数（登记下批，修完清空）
# 【BF-261 第 3 步】throttles.py:35 与 notification_service.py:145 已修（exception_type），
# 收敛为仅 feishu webhook 一条（本批不动该文件）。
EXC_MSG_ALLOWLIST: dict[str, int] = {
    "docker/feishu-webhook/app.py": 1,  # :188 惰性 "%s" + err
}

_EXCLUDED_PARTS = frozenset({"tests", "migrations", "docs"})
_EXCLUDED_DIRS = frozenset(
    {
        "__pycache__",
        "htmlcov",
        "node_modules",
        "asset_management_backend.egg-info",
    }
)
# 当前实测收敛集合（不含 error/exception/ex）；新增异常别名须同步扩充, 勿视为全量语义词表
_EXC_NAMES = frozenset({"e", "exc", "exc_val", "err"})
_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "critical", "exception"})


def _should_skip(rel: str) -> bool:
    """排除 tests/migrations/docs/conftest 及 rglob 不读 .gitignore 的隐藏/缓存目录。"""
    parts = rel.split("/")
    if parts[-1] == "conftest.py":
        return True
    if any(p in _EXCLUDED_PARTS for p in parts):
        return True
    return any(p.startswith(".") or p in _EXCLUDED_DIRS for p in parts[:-1])


def _is_logger_receiver(node: ast.AST, logger_names: set[str]) -> bool:
    """logger / logging / self.logger / getLogger(...) 四形态（偏严，防回潮优先）。"""
    if isinstance(node, ast.Name):
        return node.id in logger_names | {"logger", "log", "logging"}
    if isinstance(node, ast.Attribute):
        return node.attr in {"logger", "log"}
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Attribute) and node.func.attr == "getLogger"
    return False


def _logger_names_of(tree: ast.AST) -> set[str]:
    return {
        n.targets[0].id  # type: ignore[attr-defined]
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and isinstance(n.targets[0], ast.Name)
        and isinstance(n.value, ast.Call)
        and isinstance(n.value.func, ast.Attribute)
        and n.value.func.attr == "getLogger"
    }


def _collect_unsafe_log_sites(root: Path | None = None) -> dict[str, int]:
    """结构门：exc_info 关键字 + logger.exception 的 文件 → 计数（BF-208 后应为空）。"""
    root = root or _BACKEND_ROOT
    sites: dict[str, int] = {}
    for py in root.rglob("*.py"):
        rel = py.relative_to(root).as_posix()
        if _should_skip(rel):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8-sig"), filename=rel)
        logger_names = _logger_names_of(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if any(kw.arg == "exc_info" for kw in node.keywords):
                sites[rel] = sites.get(rel, 0) + 1
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _LOG_METHODS
                and _is_logger_receiver(node.func.value, logger_names)
                and node.func.attr == "exception"
            ):
                sites[rel] = sites.get(rel, 0) + 1
    return sites


def _has_exc_in_message(call: ast.Call) -> bool:
    """message 级 str(exc) 三形态判定（含 P-1 精度）。"""
    # 形态②：直接实参 str(e)/repr(e)
    for arg in list(call.args) + [kw.value for kw in call.keywords]:
        if (
            isinstance(arg, ast.Call)
            and isinstance(arg.func, ast.Name)
            and arg.func.id in {"str", "repr"}
            and len(arg.args) == 1
            and isinstance(arg.args[0], ast.Name)
            and arg.args[0].id in _EXC_NAMES
        ):
            return True
    # 形态①：f-string 内裸 Name∈集合（Call 内 Name 不命中）
    for arg in list(call.args) + [kw.value for kw in call.keywords]:
        if isinstance(arg, ast.JoinedStr):
            for v in arg.values:
                if isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Name) and v.value.id in _EXC_NAMES:
                    return True
    # 形态③：惰性 %s/%r + 顶层位置实参裸 Name∈集合（P-1：非集合名 idx/item_id 不命中）
    if (
        call.args
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
        and ("%s" in call.args[0].value or "%r" in call.args[0].value)
    ):
        for a in call.args[1:]:
            if isinstance(a, ast.Name) and a.id in _EXC_NAMES:
                return True
    return False


def _collect_message_leaks(root: Path | None = None) -> dict[str, int]:
    """message 守卫：logger.* 异常原文落 message 的 文件 → 计数。"""
    root = root or _BACKEND_ROOT
    sites: dict[str, int] = {}
    for py in root.rglob("*.py"):
        rel = py.relative_to(root).as_posix()
        if _should_skip(rel):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8-sig"), filename=rel)
        logger_names = _logger_names_of(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LOG_METHODS
                and _is_logger_receiver(node.func.value, logger_names)
                and _has_exc_in_message(node)
            ):
                sites[rel] = sites.get(rel, 0) + 1
    return sites


def test_no_unsafe_log_sites() -> None:
    assert not _collect_unsafe_log_sites(), "OC-3 违规（exc_info/logger.exception）"


def test_message_leak_sites_match_allowlist() -> None:
    sites = _collect_message_leaks()
    unexpected = {f: n for f, n in sites.items() if f not in EXC_MSG_ALLOWLIST}
    assert not unexpected, f"允许清单外 message 级 str(exc): {unexpected}"
    for f, exp in EXC_MSG_ALLOWLIST.items():
        assert sites.get(f, 0) == exp, f"{f} 计数漂移: 期望 {exp} 实际 {sites.get(f, 0)}"
    assert sum(sites.values()) == sum(EXC_MSG_ALLOWLIST.values())


# ── DR-1 单源防回潮护栏（BF-227）────────────────────────────────────────────


_INCSHUN_REL = "core/audit_failure.py"  # 单源本体: 合法 .inc() 所在, 排除


def _has_audit_inc_chain(node: ast.AST) -> bool:
    """匹配 AUDIT_WRITE_FAILED.labels(...).inc() 的 Attribute 链(不解析符号来源)。"""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "inc"
        and isinstance(node.func.value, ast.Call)
        and isinstance(node.func.value.func, ast.Attribute)
        and node.func.value.func.attr == "labels"
    ):
        return False
    base = node.func.value.func.value
    return isinstance(base, ast.Name) and base.id == "AUDIT_WRITE_FAILED"


def _collect_inline_audit_incs(root: Path | None = None) -> dict[str, int]:
    """DR-1 结构门: AUDIT_WRITE_FAILED 内联 .inc() 的文件 → 计数(audit_failure.py 单源本体外应为空)。"""
    root = root or _BACKEND_ROOT
    sites: dict[str, int] = {}
    for py in root.rglob("*.py"):
        rel = py.relative_to(root).as_posix()
        if rel == _INCSHUN_REL or _should_skip(rel):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8-sig"), filename=rel)
        hits = sum(1 for n in ast.walk(tree) if _has_audit_inc_chain(n))
        if hits:
            sites[rel] = hits
    return sites


def test_no_inline_audit_inc_outside_single_source() -> None:
    """DR-1 防回潮(BF-227): 内联计数只允许存在于 core/audit_failure.py 单源本体。"""
    assert not _collect_inline_audit_incs(), (
        "DR-1 违规: AUDIT_WRITE_FAILED 内联 .inc() 出现在单源外, 须走 record_audit_failure() 收口"
    )


def test_inline_inc_guard_green_fixture(tmp_path) -> None:
    """夹具 C-绿(BF-227): 单源本体 core/audit_failure.py 内合法 .inc() 不判红(防误红)。"""
    _write(
        tmp_path,
        "core/audit_failure.py",
        "from core.metrics import AUDIT_WRITE_FAILED\n\n\n"
        "def record(*, channel, exc):\n"
        "    AUDIT_WRITE_FAILED.labels(channel=channel).inc()\n",
    )
    assert _collect_inline_audit_incs(tmp_path) == {}


def test_inline_inc_guard_red_fixture(tmp_path) -> None:
    """夹具 C-红(BF-227): 其它文件同类内联 .inc() 判红(防漏检); 排除目录不漏检。"""
    _write(
        tmp_path,
        "apps/x/service.py",
        "from core.metrics import AUDIT_WRITE_FAILED\n\n\n"
        "def f(*, channel):\n"
        "    AUDIT_WRITE_FAILED.labels(channel=channel).inc()\n",
    )
    for excluded in ("tests", "migrations", "docs"):
        _write(tmp_path, f"{excluded}/x.py", "AUDIT_WRITE_FAILED.labels(channel='c').inc()\n")
    assert _collect_inline_audit_incs(tmp_path) == {"apps/x/service.py": 1}


# ── scanner 自测（§7.4 夹具，固化形态判定与排除规则）─────────────────────────


def _write(tmp_path: Path, rel: str, body: str) -> None:
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


_BAD_BODY = """import logging

logger = logging.getLogger(__name__)

def f(e, exc, err):
    logger.debug("d", exc_info=True)
    logger.info("i", exc_info=True)
    logger.warning("w", exc_info=True)
    logger.error("x", exc_info=True)
    logger.exception("boom")
    logger.error("命中1: %s", err)
    logger.error(f"命中2: {exc}")
    logger.error("命中3", str(e))
"""


def test_scanner_detects_both_shapes_and_exclusions(tmp_path):
    """夹具 A：bad.py 5 处结构命中（4×exc_info + 1×logger.exception），排除目录不漏检不误检。"""
    _write(tmp_path, "utils/bad.py", _BAD_BODY)
    for excluded in ("tests", "migrations", "docs"):
        _write(tmp_path, f"{excluded}/x.py", _BAD_BODY)
    _write(tmp_path, "conftest.py", _BAD_BODY)
    _write(tmp_path, ".venv/lib/x.py", _BAD_BODY)
    assert _collect_unsafe_log_sites(tmp_path) == {"utils/bad.py": 5}


def test_message_leak_scanner_precision(tmp_path):
    """夹具 B：P-1/P-2 防误红锚 + 形态② str/repr 命中锚。"""
    body = """import logging

logger = logging.getLogger(__name__)

def compliant(e, exc, idx, item_id, exception_type, error_response):
    logger.error("批量操作第 %s 条异常(exception_type=%s)", idx, exception_type(e))
    logger.error("...%s", item_id, exception_type(e))
    logger.error("...", exception_type(e))
    error_response(message=str(exc))

def violating(owner, e, exc):
    logger.warning("%s: ...%s", owner, exc)
    logger.error(f"失败: {e}")
    logger.error("失败", str(exc))
    logger.error("失败", repr(e))
"""
    _write(tmp_path, "utils/m.py", body)
    assert _collect_message_leaks(tmp_path) == {"utils/m.py": 4}


# ── 行为断言（§7.1，patch 消费模块名）────────────────────────────────────────


def _error_records(caplog: pytest.LogCaptureFixture, substr: str) -> list:
    return [r for r in caplog.records if substr in r.getMessage()]


class TestAuditSafeLogBehavior:
    """AuditLogger._safe_log 失败路径：capture 恰一次、零 exc_info、原文不落盘"""

    def test_safe_log_non_strict_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        import apps.assetmanagement.services  # noqa: F401  先触发包初始化，避免 audit↔services 循环导入
        from apps.assetmanagement.audit import AuditLogger
        from core.metrics import AUDIT_WRITE_FAILED

        counter = AUDIT_WRITE_FAILED.labels(channel="asset_operation_log")
        with (
            mock.patch("core.audit_failure.capture_exception_safe") as spy,
            caplog.at_level(logging.ERROR),
        ):
            before = counter._value.get()
            result = AuditLogger._safe_log(mock.MagicMock(side_effect=RuntimeError("db down")))
            delta = counter._value.get() - before
        assert result is False
        assert spy.call_count == 1
        assert delta == 1
        records = _error_records(caplog, "日志记录失败")
        assert len(records) == 1
        record = records[0]
        assert record.exc_info is None
        assert "db down" not in record.getMessage()
        assert "exception_type=RuntimeError" in record.getMessage()

    def test_safe_log_strict_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        import apps.assetmanagement.services  # noqa: F401  先触发包初始化，避免 audit↔services 循环导入
        from apps.assetmanagement.audit import AuditLogger

        with (
            mock.patch("core.audit_failure.capture_exception_safe") as spy,
            caplog.at_level(logging.ERROR),
        ):
            with pytest.raises(RuntimeError, match="db down"):
                AuditLogger._safe_log(mock.MagicMock(side_effect=RuntimeError("db down")), strict=True)
        assert spy.call_count == 0
        records = _error_records(caplog, "日志记录失败")
        assert len(records) == 1
        assert records[0].exc_info is None
        assert "db down" not in records[0].getMessage()


class TestGenericAuditServiceFailureBehavior:
    """GenericAuditService 写失败：capture 恰一次、日志含 exception_type、指标 +1"""

    @pytest.mark.django_db
    def test_write_failure_captured_once_and_no_exc_info(self, caplog: pytest.LogCaptureFixture) -> None:
        from core.audit_service import GenericAuditService
        from core.metrics import AUDIT_WRITE_FAILED

        counter = AUDIT_WRITE_FAILED.labels(channel="generic_audit_log")
        before = counter._value.get()
        with (
            mock.patch(
                "core.audit_service.AuditLog.objects.create",
                side_effect=RuntimeError("db down"),
            ),
            mock.patch("core.audit_failure.capture_exception_safe") as spy,
            TestCase.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
            caplog.at_level(logging.ERROR),
        ):
            GenericAuditService.log_operation("RC_BF208", "app", "op", "desc")
        # on_commit 回调在 atomic 退出时执行, 指标增量须在 with 外读取
        delta = counter._value.get() - before
        assert spy.call_count == 1
        assert delta == 1
        records = _error_records(caplog, "通用审计日志记录失败")
        assert len(records) == 1
        record = records[0]
        assert record.exc_info is None
        assert "db down" not in record.getMessage()
        assert "exception_type=RuntimeError" in record.getMessage()


class TestAuditContextExitNoLeak:
    """AuditContext.__exit__ 异常路径零泄露（BF-227 补 D-14 :81 空档，对齐 test_health_ready 范式）"""

    def test_exit_exception_warning_only_type_no_secret(self, caplog: pytest.LogCaptureFixture) -> None:
        import apps.assetmanagement.services  # noqa: F401  先触发包初始化，避免 audit↔services 循环导入
        from apps.assetmanagement.audit import AuditContext

        secret_fixture = "redis://:s3cr3t@redis:6379/0 postgresql://u:p@db:5432/prod"
        exc = RuntimeError(secret_fixture)
        with caplog.at_level(logging.WARNING, logger="apps.assetmanagement.audit"):
            with pytest.raises(RuntimeError):
                with AuditContext("update", asset_code="A001", operator_jobcode="E001"):
                    raise exc
        records = [r for r in caplog.records if r.name == "apps.assetmanagement.audit" and r.levelno == logging.WARNING]
        assert len(records) == 1
        record = records[0]
        assert record.exc_info is None
        msg = record.getMessage()
        assert "exception_type=RuntimeError" in msg
        for leak in ("s3cr3t", "u:p", "redis:6379", "db:5432", secret_fixture):
            assert leak not in msg


class TestOperationLogFailureBehavior:
    """_insert_operation_log 失败路径(BF-252/2.2): strict 重抛只记 exception_type, 原文与 exc_info 不落盘"""

    @pytest.mark.django_db
    def test_insert_failure_logs_only_exception_type_and_reraises(self, caplog: pytest.LogCaptureFixture) -> None:
        from apps.assetmanagement.services.operation_log_service import OperationLogService

        secret_fixture = "s3cr3t@db:5432 业务值"
        with (
            mock.patch(
                "apps.assetmanagement.services.operation_log_service.AssetOperationLog.objects.create",
                side_effect=RuntimeError(secret_fixture),
            ),
            caplog.at_level(logging.ERROR),
        ):
            with pytest.raises(RuntimeError, match="s3cr3t"):
                OperationLogService.log_operation(asset_code="BF252-001", operation_type="create", description="d")
        records = _error_records(caplog, "记录操作日志失败")
        assert len(records) == 1
        record = records[0]
        assert record.exc_info is None
        msg = record.getMessage()
        assert "exception_type=RuntimeError" in msg
        for leak in ("s3cr3t", "db:5432", "业务值", secret_fixture):
            assert leak not in msg


# ==================== BF-278 运行时锚（默认测试 settings 继承 base LOGGING） ====================


class TestNotificationLoggerRuntimeLevel:
    """BF-278 运行时行为锚：默认测试 settings（development 经 base 继承）下 apps.notification logger 真实生效"""

    def test_apps_notification_consumer_logger_effective_level_is_info(self):
        """logging.getLogger("apps.notification.consumer").getEffectiveLevel() == logging.INFO
        
        运行时锚证明 base.py 新增的 "apps.notification": {"level": "INFO"} 经 Django dictConfig
        真实生效——子 logger 无显式级别，继承父级 apps.notification 的 INFO。
        注意：本断言在默认测试 settings（pytest.ini: DJANGO_SETTINGS_MODULE=config.settings.development）下执行，
        development.py 经 from .base import * 继承 LOGGING，无覆写——非 production settings 断言。
        """
        logger = logging.getLogger("apps.notification.consumer")
        assert logger.getEffectiveLevel() == logging.INFO

    def test_apps_notification_logger_no_handlers_propagate_true(self):
        """apps.notification logger 不挂 handler、propagate 默认 True（经 root console/file 落盘）"""
        logger = logging.getLogger("apps.notification")
        assert len(logger.handlers) == 0  # 不挂 handler
        assert logger.propagate is True  # 传播至 root

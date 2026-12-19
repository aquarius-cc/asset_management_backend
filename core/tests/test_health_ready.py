"""
health/ready 冒烟测试（F-P2-1，OC-6 落地护栏）

覆盖:
1. /health/ 全依赖健康 → 200 + status=healthy + checks 含 database/redis
2. /health/ Redis 不可用 → 503 + status=unhealthy（database 仍 healthy）
3. /ready/ 全依赖就绪 → 200 + status=ready
4. /ready/ Redis 不可用 → 503 + 且响应体不泄露异常详情（H-3 安全要求）
5. 批次 2 / M-03+M-04: 探测失败 WARNING 结构化脱敏日志(B1-B6)、超时/重试配置化(B7/B8)、
   静态护栏(H1 配置区间并入 B8 / H2 顶层禁 import redis 并入 B7)
"""

import ast
import json
import logging
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.db import connection
from django.db.utils import OperationalError
from django.test.utils import CaptureQueriesContext

from core.json_formatter import StructuredJSONFormatter
from core.logging_filters import TraceIDFilter


# [BF-233] 仓根 scripts/ 入 sys.path：消费 health_probe_ast 共享判定（DR-1 单实现）。
# parents[3]=仓根（本文件在 core/tests/ 下：parents[2]=backend、parents[3]=仓根）；
# 后端 conftest.py:14 仅插入 apps/，不含 scripts/，故此处显式插入（对齐 scripts/tests/conftest.py:12-13 范式）。
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from health_probe_ast import find_set_config_atomic_violations


SECRET_FIXTURE = "redis://:s3cr3t@redis:6379/0 postgresql://u:p@db:5432/prod"


def _fake_redis(monkeypatch: pytest.MonkeyPatch, *, ok: bool):
    """注入假 redis 模块：ok=True ping 成功；ok=False from_url 抛含凭据连接错误(批次 2 夹具改造)。"""
    module = types.ModuleType("redis")
    redis_cls = MagicMock()
    if ok:
        conn = MagicMock()
        conn.ping.return_value = True
        redis_cls.from_url.return_value = conn
    else:
        redis_cls.from_url.side_effect = ConnectionError(SECRET_FIXTURE)
    module.Redis = redis_cls  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "redis", module)
    return module


def _assert_structured_probe_log(record, *, ctx, expected):
    """B5 两档 helper(复刻 test_logging_console_trace.py:20-43 权威范式, 零中间件时序依赖)。"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("core.logging_filters.get_current_trace_id", lambda: ctx)
        assert TraceIDFilter().filter(record) is True
        payload = json.loads(StructuredJSONFormatter().format(record))
    assert payload["trace_id"] == expected
    assert {"time", "level", "trace_id", "message", "module"} <= payload.keys()
    assert "exception" not in payload
    assert "s3cr3t" not in json.dumps(payload, ensure_ascii=False)


def _probe_log_records(caplog):
    return [r for r in caplog.records if r.name == "health" and r.levelno == logging.WARNING]


class _SpyCursor:
    """[BF-233] 探针 cursor 间谍（DR-1：步骤1 in_atomic_block 红测与步骤5 PG 语义双断言共用）。

    拦截条件：``sql.strip() == "SELECT 1"``——拦截只认 SQL 文本，``connection.in_atomic_block``
    的当前值由 ``on_probe`` 回调记录为**断言对象**（而非过滤门槛）。二者不可合一：步骤1 红测
    要断言的正是「SELECT 1 执行时 in_atomic_block 为真」，若把 in_atomic_block 兼作拦截门槛，
    修复前 autocommit 下该值恒假 → 条件短路 → spy 永远静默 → 红测拿不到断言对象（逻辑冲突，
    本批实施期实测暴露）。步骤5 双断言同理需无条件拦截后读 current_setting。

    纵深防御动机（BF-233 判定段直证）：Django 6.0.8 PG ``is_usable()`` 健康检查走裸 psycopg
    cursor（postgresql/base.py:486-496「bypassing Django's utilities」），与本 spy 遮蔽的
    ``BaseDatabaseWrapper.cursor`` 两条路径不交叉；池化前提 CONN_MAX_AGE==0
    （postgresql/base.py:192-195）与本项目 600 互斥 → 池路径不存在。故健康检查结构性不经过
    本 spy，拦截条件无需为它设门槛。

    ``real_cursor`` 必须是 monkeypatch 之前捕获的原始 bound method（先捕获后使用，
    消除「patch 前/后」时序陷阱）；``on_probe`` 在拦截命中瞬间调用（红测记录
    ``connection.in_atomic_block``；PG 语义测试经真实 cursor 读 current_setting）。
    """

    def __init__(self, real_cursor, on_probe):
        self._real_cursor = real_cursor
        self._on_probe = on_probe
        self._cursor = None

    def __enter__(self):
        self._cursor = self._real_cursor().__enter__()
        return self

    def __exit__(self, *args):
        return self._cursor.__exit__(*args)

    def execute(self, sql, params=None):
        if sql.strip() == "SELECT 1":
            self._on_probe()
        return self._cursor.execute(sql, params if params is not None else [])

    def close(self):
        if self._cursor is not None:
            self._cursor.close()


def _assert_no_secrets(msg: str) -> None:
    for secret in ("s3cr3t", "u:p", "redis:6379", "db:5432"):
        assert secret not in msg


@pytest.mark.django_db
class TestHealthEndpoint:
    """GET /health/ 冒烟"""

    def test_all_healthy_returns_200(self, client, monkeypatch):
        _fake_redis(monkeypatch, ok=True)
        resp = client.get("/health/")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "healthy"
        assert data["checks"]["database"] == "healthy"
        assert data["checks"]["redis"] == "healthy"
        assert data["version"] == "1.0.0"

    def test_redis_down_returns_503(self, client, monkeypatch):
        _fake_redis(monkeypatch, ok=False)
        resp = client.get("/health/")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "unhealthy"
        assert data["checks"]["database"] == "healthy"
        assert data["checks"]["redis"] == "unhealthy"


@pytest.mark.django_db
class TestReadyEndpoint:
    """GET /ready/ 冒烟"""

    def test_all_connected_returns_200(self, client, monkeypatch):
        _fake_redis(monkeypatch, ok=True)
        resp = client.get("/ready/")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ready"
        assert data["service"] == "asset-management-backend"
        assert data["checks"]["database"] == "connected"
        assert data["checks"]["redis"] == "connected"

    def test_redis_down_returns_503_without_detail_leak(self, client, monkeypatch):
        """H-3：未认证探测不得暴露依赖异常详情"""
        _fake_redis(monkeypatch, ok=False)
        resp = client.get("/ready/")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "not_ready"
        assert data["checks"]["redis"] == "unavailable"
        body = resp.content.decode("utf-8")
        assert "redis unavailable (injected)" not in body
        assert "Traceback" not in body


@pytest.mark.django_db
class TestProbeObservability:
    """批次 2 / M-03+M-04: 探测失败可观测 + 零敏感信息泄露(OC-3/SC-1)。"""

    def test_health_db_failure_503_and_single_warning_no_leak(self, client, monkeypatch, caplog):
        """B1: DB 失败 → 503 + 响应体逐键不变 + 恰 1 条 WARNING + 零敏感串 + X-Request-ID 透传"""
        _fake_redis(monkeypatch, ok=True)
        with (
            caplog.at_level(logging.WARNING, logger="health"),
            patch("django.db.connection.cursor", side_effect=OperationalError(SECRET_FIXTURE)),
        ):
            resp = client.get("/health/", HTTP_X_REQUEST_ID="req-batch2-abc")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "unhealthy"
        assert data["checks"]["database"] == "unhealthy"
        assert data["checks"]["redis"] == "healthy"
        assert data["version"] == "1.0.0"
        assert resp["X-Request-ID"] == "req-batch2-abc"
        records = _probe_log_records(caplog)
        assert len(records) == 1
        msg = records[0].getMessage()
        assert "dependency=database" in msg
        assert "OperationalError" in msg
        _assert_no_secrets(msg)

    def test_health_redis_failure_503_and_single_warning_no_leak(self, client, monkeypatch, caplog):
        """B2: Redis 失败 → 503 + 响应体逐键不变 + 恰 1 条 WARNING(含类型名, 零敏感串)"""
        _fake_redis(monkeypatch, ok=False)
        with caplog.at_level(logging.WARNING, logger="health"):
            resp = client.get("/health/")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "unhealthy"
        assert data["checks"]["database"] == "healthy"
        assert data["checks"]["redis"] == "unhealthy"
        records = _probe_log_records(caplog)
        assert len(records) == 1
        msg = records[0].getMessage()
        assert "dependency=redis" in msg
        assert "ConnectionError" in msg
        _assert_no_secrets(msg)

    def test_ready_db_failure_503_and_single_warning_no_leak(self, client, monkeypatch, caplog):
        """B3: /ready/ DB 失败 → 503 + 响应体逐键不变 + 1 条 WARNING + 响应体/日志零泄露"""
        _fake_redis(monkeypatch, ok=True)
        with (
            caplog.at_level(logging.WARNING, logger="health"),
            patch("django.db.connection.cursor", side_effect=OperationalError(SECRET_FIXTURE)),
        ):
            resp = client.get("/ready/")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "not_ready"
        assert data["service"] == "asset-management-backend"
        assert data["checks"]["database"] == "unavailable"
        assert data["checks"]["redis"] == "connected"
        assert "s3cr3t" not in resp.content.decode("utf-8")
        records = _probe_log_records(caplog)
        assert len(records) == 1
        msg = records[0].getMessage()
        assert "dependency=database" in msg
        assert "OperationalError" in msg
        _assert_no_secrets(msg)

    def test_ready_redis_failure_503_and_single_warning_no_leak(self, client, monkeypatch, caplog):
        """B4: /ready/ Redis 失败 → 503 + 1 条 WARNING + 响应体/日志零泄露"""
        _fake_redis(monkeypatch, ok=False)
        with caplog.at_level(logging.WARNING, logger="health"):
            resp = client.get("/ready/")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "not_ready"
        assert data["checks"]["redis"] == "unavailable"
        assert "s3cr3t" not in resp.content.decode("utf-8")
        records = _probe_log_records(caplog)
        assert len(records) == 1
        msg = records[0].getMessage()
        assert "dependency=redis" in msg
        assert "ConnectionError" in msg
        _assert_no_secrets(msg)

    def test_structured_fields_two_trace_contexts(self, client, monkeypatch, caplog):
        """B5: 结构化字段两档(请求链路内透传 + 无上下文兜底), 零中间件时序依赖"""
        _fake_redis(monkeypatch, ok=False)
        with caplog.at_level(logging.WARNING, logger="health"):
            client.get("/health/")
        records = _probe_log_records(caplog)
        assert len(records) == 1
        for ctx, expected in (("req-batch2-fixed", "req-batch2-fixed"), (None, "-")):
            _assert_structured_probe_log(records[0], ctx=ctx, expected=expected)

    def test_probe_logs_have_no_exc_info(self, client, monkeypatch, caplog):
        """B6: traceback 封死——record.exc_info 必须为 None(formatter 二次泄露面)"""
        _fake_redis(monkeypatch, ok=False)
        with patch("django.db.connection.cursor", side_effect=OperationalError(SECRET_FIXTURE)):
            with caplog.at_level(logging.WARNING, logger="health"):
                client.get("/ready/")
        records = _probe_log_records(caplog)
        assert len(records) == 2
        assert all(r.exc_info is None for r in records)

    def test_probe_socket_timeout_from_settings(self, client, monkeypatch):
        """B7: 超时取自配置(AR-4) + H2 AST 护栏(health_probe 顶层禁 import redis)"""
        module = _fake_redis(monkeypatch, ok=True)
        original = getattr(settings, "HEALTH_REDIS_SOCKET_TIMEOUT_SECONDS", None)
        monkeypatch.setattr(settings, "HEALTH_REDIS_SOCKET_TIMEOUT_SECONDS", 7, raising=False)
        client.get("/health/")
        assert module.Redis.from_url.call_args.kwargs["socket_timeout"] == 7
        monkeypatch.setattr(settings, "HEALTH_REDIS_SOCKET_TIMEOUT_SECONDS", original, raising=False)
        client.get("/health/")
        assert module.Redis.from_url.call_args.kwargs["socket_timeout"] == 3
        # H2 AST 护栏: health_probe.py 模块顶层不得 import redis(假模块注入依赖函数内 import)
        source = (Path(__file__).resolve().parents[2] / "core" / "health_probe.py").read_text(encoding="utf-8")
        for node in ast.parse(source).body:
            if isinstance(node, ast.Import):
                assert all(alias.name != "redis" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "redis"

    def test_probe_retry_from_settings(self, client, monkeypatch, caplog):
        """B8: 重试次数取自配置 + H1 区间护栏(int 且 0 ≤ n ≤ 1) + n=-1 运行时兜底"""
        # H1 静态护栏: 配置存在、int、0 ≤ n ≤ 1(修复前以 getattr 兜住 AttributeError 面)
        n_retries = getattr(settings, "HEALTH_REDIS_MAX_RETRIES", None)
        assert isinstance(n_retries, int) and 0 <= n_retries <= 1
        module = _fake_redis(monkeypatch, ok=False)
        with caplog.at_level(logging.WARNING, logger="health"):
            client.get("/health/")
        assert module.Redis.from_url.call_count == 1
        assert len(_probe_log_records(caplog)) == 1
        monkeypatch.setattr(settings, "HEALTH_REDIS_MAX_RETRIES", 1, raising=False)
        module_retried = _fake_redis(monkeypatch, ok=False)
        client.get("/health/")
        assert module_retried.Redis.from_url.call_count == 2
        # n=-1 运行时兜底: max(0, n) → 仍 1 次探测 + 1 条 WARNING(防 range(0) 静默恒红)
        monkeypatch.setattr(settings, "HEALTH_REDIS_MAX_RETRIES", -1, raising=False)
        module_clamped = _fake_redis(monkeypatch, ok=False)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="health"):
            client.get("/health/")
        assert module_clamped.Redis.from_url.call_count == 1
        assert len(_probe_log_records(caplog)) == 1


class TestProbeDatabaseStatementTimeout:
    """[D-13①] probe_database statement_timeout 兜底: PG 注入 set_config, 非 PG 跳过"""

    def test_real_connection_probe_healthy(self, db):
        """真连接行为锚：probe_database healthy；PG 下注入 set_config，其他 vendor 跳过"""
        from django.db import connection

        from core.health_probe import probe_database

        with CaptureQueriesContext(connection) as ctx:
            assert probe_database() is True
        has_set_config = any("set_config" in q["sql"] for q in ctx.captured_queries)
        if connection.vendor == "postgresql":
            assert has_set_config
        else:
            assert not has_set_config

    @pytest.mark.django_db
    def test_pg_vendor_injects_set_config(self, monkeypatch):
        """PG 分支: 执行 set_config('statement_timeout', ...) 且探针 healthy"""
        from unittest.mock import MagicMock

        from core import health_probe

        cursor = MagicMock()
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        conn.vendor = "postgresql"
        monkeypatch.setattr("django.db.connection", conn)
        monkeypatch.setattr(settings, "HEALTH_DB_STATEMENT_TIMEOUT_MS", 3000, raising=False)
        assert health_probe.probe_database() is True
        executed = [call.args[0] for call in cursor.execute.call_args_list]
        assert any("set_config" in sql for sql in executed)

    @pytest.mark.django_db
    def test_pg_zero_timeout_skips_set_config(self, monkeypatch):
        """HEALTH_DB_STATEMENT_TIMEOUT_MS=0: PG 下也跳过(显式关闭兜底)"""
        from unittest.mock import MagicMock

        from core import health_probe

        cursor = MagicMock()
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        conn.vendor = "postgresql"
        monkeypatch.setattr("django.db.connection", conn)
        monkeypatch.setattr(settings, "HEALTH_DB_STATEMENT_TIMEOUT_MS", 0, raising=False)
        assert health_probe.probe_database() is True
        executed = [call.args[0] for call in cursor.execute.call_args_list]
        assert not any("set_config" in sql for sql in executed)

    @pytest.mark.django_db(transaction=True)
    def test_probe_select1_runs_inside_atomic_block(self, monkeypatch):
        """[BF-233 步骤1 红测] 修复前 autocommit 下 SELECT 1 不在任何事务内 → in_atomic_block=False → 红。

        脱离 db fixture 的外层 atomic（:267 假绿成因），用 transaction=True 还原生产 autocommit
        语义。spy 在 SELECT 1 执行瞬间记录 connection.in_atomic_block：
        - 修复前（两次独立 execute，无事务包裹）：autocommit 下每条 execute 各自成隐式事务，
          SELECT 1 执行时 in_atomic_block=False → 断言失败（红）。
        - 修复后（transaction.atomic() 包裹两条 execute）：SELECT 1 在 atomic 块内执行，
          in_atomic_block=True → 断言通过（绿）。
        SQLite 下 PG 分支跳过 set_config，但结构断言（同事务性）仍成立 → CI 全环境可跑。
        """
        from django.db import connection

        from core.health_probe import probe_database

        observed_in_atomic = []

        def _on_probe():
            observed_in_atomic.append(connection.in_atomic_block)

        real_cursor = connection.cursor
        monkeypatch.setattr(connection, "cursor", lambda: _SpyCursor(real_cursor, _on_probe))
        assert probe_database() is True
        assert observed_in_atomic, "spy 未拦截到 SELECT 1（探针未执行或拦截条件失配）"
        assert all(observed_in_atomic), (
            f"SELECT 1 未在 atomic 块内执行（in_atomic_block={observed_in_atomic}）——"
            "BF-233 缺口：is_local=true 在 autocommit 下保护不到探针查询"
        )
        # [BF-233] 显式恢复原始 cursor：transaction=True 的 teardown 会 TRUNCATE 清库，
        # 若 spy 仍遮蔽 connection.cursor，TRUNCATE 经 _SpyCursor 委托时 cursor 状态异常
        # （单跑 PASS、全类跑 ERROR 的根因）。undo 后 teardown 走真 cursor，清库正常。
        monkeypatch.undo()

    def test_ast_guard_real_repo_is_green(self):
        """[BF-233 步骤3] AST 结构守卫真仓绿锚：修复后 health_probe.py 零违例。

        判定逻辑唯一实现于 scripts/health_probe_ast.py（DR-1），本用例仅消费共享函数。
        路径解析 parents[2]=backend（对齐 :233 H2 守卫范式）。
        """
        source = (Path(__file__).resolve().parents[2] / "core" / "health_probe.py").read_text(encoding="utf-8")
        violations = find_set_config_atomic_violations(source)
        assert violations == [], f"真仓修复后应零违例，实际: {violations}"

    def test_ast_guard_buggy_form_is_red(self):
        """[BF-233 步骤3] AST 守卫红夹具：buggy 形态（cursor 内但无 atomic 祖先）→ 违例非空。

        夹具字符串自包含（不依赖真仓状态），证谓词能抓住当前缺口形态防回潮。
        """
        buggy_source = (
            "def probe():\n"
            "    with connection.cursor() as cursor:\n"
            "        cursor.execute(\"SELECT set_config('statement_timeout', '3000', true)\")\n"
            '        cursor.execute("SELECT 1")\n'
        )
        violations = find_set_config_atomic_violations(buggy_source)
        assert len(violations) >= 1, f"buggy 形态应违例，实际: {violations}"

    def test_ast_guard_correct_form_is_green(self):
        """[BF-233 步骤3] AST 守卫绿夹具：正确形态（atomic 外 + cursor 内）→ 零违例。"""
        correct_source = (
            "def probe():\n"
            "    with transaction.atomic():\n"
            "        with connection.cursor() as cursor:\n"
            "            cursor.execute(\"SELECT set_config('statement_timeout', '3000', true)\")\n"
            '            cursor.execute("SELECT 1")\n'
        )
        violations = find_set_config_atomic_violations(correct_source)
        assert violations == [], f"正确形态应零违例，实际: {violations}"

    @pytest.mark.django_db(transaction=True)
    def test_statement_timeout_scoped_to_probe_transaction(self, monkeypatch):
        """[BF-233 步骤5] PG 语义双断言：statement_timeout 在探针事务内生效 + 退出后复原 baseline。

        存在理由（冻结规格）：步骤1 的 in_atomic_block 与步骤3 的 AST 守卫只证「两条语句在同一
        事务」，证不了 is_local=true 语义与值注入——后人把第三参改 false，结构守卫全绿但连接池
        污染回归（complete-patterns.md :1505 明确要防的场景），只有 current_setting() 能锁死。

        双断言：① 执行时生效——探针事务内 current_setting('statement_timeout') ∈ ("3s","3000ms")
        （覆盖 PG 显示归一化两形态）；② 退出 atomic 后复原——再读 == baseline（is_local=true
        不污染池化连接的设计意图直证）。baseline 前置捕获（不硬编码 '0'，免被既有会话设置干扰）。

        CI 默认即 PG（ci.yml:219-240 postgres:16 service + pytest.ini:2 development→PG），
        测试每次真跑；非 PG vendor 时 skip（不计失败，CT-7 权威以 CI 为准）。
        """
        from core.health_probe import probe_database

        if connection.vendor != "postgresql":
            pytest.skip("statement_timeout 为 PG 专有语义")

        # 先捕获原始 cursor 工厂（monkeypatch 之前），三处原始读取统一走 real_cursor（消除时序陷阱）
        real_cursor = connection.cursor

        # baseline 前置捕获：经真实 cursor 读会话默认值（不硬编码 '0'）
        with real_cursor() as c:
            c.execute("SELECT current_setting('statement_timeout')")
            baseline = c.fetchone()[0]

        observed: list = []

        def _on_probe():
            # spy 拦截 SELECT 1 瞬间：经真实 cursor 另读 current_setting（同连接同事务内）
            with real_cursor() as probe:
                probe.execute("SELECT current_setting('statement_timeout')")
                observed.append(probe.fetchone()[0])

        monkeypatch.setattr(connection, "cursor", lambda: _SpyCursor(real_cursor, _on_probe))
        assert probe_database() is True
        assert observed, "spy 未拦截到 SELECT 1（探针未执行）"

        # 断言①：执行时生效——值在探针语句上生效（PG 归一化两形态）
        assert observed[0] in ("3s", "3000ms"), (
            f"statement_timeout 未在探针事务内生效（observed={observed}）——is_local 语义或值注入失效"
        )

        # 断言②：退出 atomic 后复原到 baseline（is_local=true 不污染池化连接）
        with real_cursor() as c:
            c.execute("SELECT current_setting('statement_timeout')")
            after = c.fetchone()[0]
        assert after == baseline, (
            f"退出 atomic 后 statement_timeout 未复原（baseline={baseline}, after={after}）——is_local=true 池污染回归"
        )

        # 显式恢复原始 cursor（防 transaction=True teardown TRUNCATE 经 spy，同步骤1 教训）
        monkeypatch.undo()

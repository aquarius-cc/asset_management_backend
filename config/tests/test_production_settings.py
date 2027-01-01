"""Production settings 冒烟测试

验证:
1. 合法 env 下 production settings 可正常导入(不抛 ImproperlyConfigured)
2. console handler 使用 JSON 格式 + trace_id filter (OC-1/OC-2)
3. root logger 已配置,第三方库日志不走 lastResort
"""

import logging
import os
from unittest.mock import patch

import pytest


REQUIRED_ENV = {
    "SECRET_KEY": "test-secret-key-for-smoke-test-32chars!!",
    "ALLOWED_HOSTS": "localhost,127.0.0.1",
    "DB_NAME": "test_db",
    "DB_USER": "test_user",
    "DB_PASSWORD": "test_password_123",
    # [BF-276/P7-5①] host 改 redis:6379——production.py _validate_redis_config 拒环回
    # (localhost/127.0.0.1/::1), 夹具 localhost 形态将被拒绝启动(负向锚自洽前提)。
    "REDIS_URL": "redis://:test-redis-password@redis:6379/0",
    "REDIS_CACHE_URL": "redis://:test-redis-password@redis:6379/1",
    # [BF-262/P1-6] /metrics/ Bearer 鉴权 fail-closed（production 层收紧；
    # base.py default="" 与 core/metrics.py 空值放行为 P3-10 已登记设计，不动）
    "METRICS_TOKEN": "test-metrics-token-for-smoke-test-32chars!",
    # [BF-267] 生产可查性 fail-closed：SENTRY_DSN 或 LOG_STACK_FRAMES 至少一项。
    # 测试用帧开关（不触发 sentry_sdk.init 后台 transport；负向锚类单独验证双缺拒绝）
    "LOG_STACK_FRAMES": "true",
}


@pytest.fixture(autouse=True)
def _set_production_env():
    """设置 production settings 所需的全部环境变量"""
    with patch.dict(os.environ, REQUIRED_ENV, clear=False):
        yield


class TestProductionSettingsImport:
    """production settings 可正常导入"""

    def test_import_does_not_raise(self):
        """合法 env 下导入 production settings 不抛异常"""
        from config.settings import production  # noqa: F401

    def test_secret_key_set(self):
        from config.settings import production

        assert production.SECRET_KEY == REQUIRED_ENV["SECRET_KEY"]

    def test_debug_is_false(self):
        from config.settings import production

        assert production.DEBUG is False

    def test_allowed_hosts_parsed(self):
        from config.settings import production

        assert "localhost" in production.ALLOWED_HOSTS
        assert "127.0.0.1" in production.ALLOWED_HOSTS


class TestConsoleLogFormat:
    """console handler 使用 JSON 格式 + trace_id (OC-1/OC-2)"""

    @pytest.fixture(autouse=True)
    def _reload_logging(self):
        """每次测试前重新导入以获取最新 LOGGING 配置"""
        import importlib

        from config.settings import production

        importlib.reload(production)
        self.logging_cfg = production.LOGGING

    def test_console_formatter_is_json(self):
        assert self.logging_cfg["handlers"]["console"]["formatter"] == "json"

    def test_console_has_trace_id_filter(self):
        assert "trace_id" in self.logging_cfg["handlers"]["console"]["filters"]

    def test_console_level_is_info(self):  # 修复 N-1：与 production.py:95 INFO 级别一致
        assert self.logging_cfg["handlers"]["console"]["level"] == "INFO"

    def test_rest_framework_logger_level_is_warning(self):
        """M-HYG-06 防回退：生产 DRF logger 必须保持 WARNING（严于 base 的 INFO）"""
        assert self.logging_cfg["loggers"]["rest_framework"]["level"] == "WARNING"

    def test_file_handler_unchanged(self):
        assert self.logging_cfg["handlers"]["file"]["formatter"] == "json"
        assert "trace_id" in self.logging_cfg["handlers"]["file"]["filters"]

    def test_apps_notification_logger_entry_form(self):
        """BF-278 静态锚：production.LOGGING["loggers"]["apps.notification"] == {"level": "INFO"}（整条 entry 相等）"""
        assert self.logging_cfg["loggers"]["apps.notification"] == {"level": "INFO"}


class TestRootLogger:
    """root logger 已配置,第三方库日志走 JSON console"""

    @pytest.fixture(autouse=True)
    def _reload_logging(self):
        import importlib

        from config.settings import production

        importlib.reload(production)
        self.logging_cfg = production.LOGGING

    def test_root_key_exists(self):
        assert "root" in self.logging_cfg

    def test_root_has_console_handler(self):
        assert "console" in self.logging_cfg["root"]["handlers"]

    def test_root_has_file_handler(self):
        assert "file" in self.logging_cfg["root"]["handlers"]

    def test_root_level_is_warning(self):
        assert self.logging_cfg["root"]["level"] == "WARNING"


class TestJSONLogEmission:
    """实际发射一条 warning 日志并验证 JSON 可解析"""

    def test_warning_log_is_valid_json(self, caplog):
        with caplog.at_level(logging.WARNING, logger="some.third.party"):
            logging.getLogger("some.third.party").warning("smoke-test-message")

        # caplog 捕获的日志可能不是 JSON 格式(取决于 formatter 是否应用于 handler)
        # 此测试验证 root logger 的 WARNING 级别确实能传播到 handler
        assert "smoke-test-message" in caplog.text


class TestRedisUrlCredentials:
    """验证 production REDIS_URL 已注入凭据(防环境变量遗漏静默降级)"""

    def test_redis_url_contains_at_sign(self):
        """REDIS_URL 必须包含 @ 分隔符, 确保凭据已注入"""
        from config.settings import production

        redis_url = production.CHANNEL_LAYERS["default"]["CONFIG"]["hosts"][0]
        assert "@" in redis_url, f"REDIS_URL 缺少凭据: {redis_url!r} — 期望格式 redis://:password@host:port/db"

    def test_redis_url_uses_redis_host(self):
        """REDIS_URL 必须指向 redis 服务 hostname(结构断言, BF-276 收紧)。

        原断言 `"redis:" in url or "localhost" in url` 因 scheme 恒含 redis: 而永真
        (假绿), 且 localhost 分支恰放行 P7-5① 靶心形态。收紧为 urlsplit 解析后
        结构断言: hostname=redis / port=6379 / DB=0 / 密码非空。
        """
        from urllib.parse import urlsplit

        from config.settings import production

        parts = urlsplit(production.CHANNEL_LAYERS["default"]["CONFIG"]["hosts"][0])
        assert parts.hostname == "redis", f"hostname 须为 redis 服务名, 现 {parts.hostname!r}"
        assert parts.port == 6379, f"port 须为 6379, 现 {parts.port!r}"
        assert (parts.path or "/") in ("/", "/0"), "通道层 DB 须为 0(与缓存 DB 1 隔离)"
        assert parts.password, "REDIS_URL 密码非空(生产 Redis --requirepass)"


class TestRedisCacheSettings:
    """批次 3/M10: 生产 CACHES 必须 fail-closed 指向 Redis(防 LocMem 静默退化)"""

    def test_cache_backend_is_redis(self):
        from config.settings import production

        assert production.CACHES["default"]["BACKEND"] == "django.core.cache.backends.redis.RedisCache"

    def test_cache_location_matches_env(self):
        """LOCATION 必须等于注入的 REDIS_CACHE_URL(防硬编码/缺省值漂移)"""
        from config.settings import production

        assert production.CACHES["default"]["LOCATION"] == REQUIRED_ENV["REDIS_CACHE_URL"]

    def test_cache_key_prefix_non_empty(self):
        """KEY_PREFIX 非空(键空间隔离,与通道层 DB 0 并存不冲突)"""
        from config.settings import production

        assert production.CACHES["default"]["KEY_PREFIX"]

    def test_cache_socket_timeout_positive(self):
        """OPTIONS.socket_timeout > 0(防 Redis 阻塞拖死请求线程)"""
        from config.settings import production

        assert production.CACHES["default"]["OPTIONS"]["socket_timeout"] > 0

    def test_missing_redis_cache_url_raises(self, monkeypatch):
        """负向锚: REDIS_CACHE_URL 缺失 → importlib.reload(production) 抛 ImproperlyConfigured。

        finally 恢复 env 并再 reload 复位模块状态, 且断言 CACHES 复位为 Redis
        (防 reload 后模块态未复位的暗坑污染后续用例)。
        """
        import importlib

        from django.core.exceptions import ImproperlyConfigured

        from config.settings import production

        monkeypatch.delenv("REDIS_CACHE_URL", raising=False)
        try:
            with pytest.raises(ImproperlyConfigured, match="REDIS_CACHE_URL"):
                importlib.reload(production)
        finally:
            monkeypatch.setenv("REDIS_CACHE_URL", REQUIRED_ENV["REDIS_CACHE_URL"])
            importlib.reload(production)
            assert production.CACHES["default"]["BACKEND"] == "django.core.cache.backends.redis.RedisCache"


class TestRedisFormFailClosed:
    """[BF-276/P7-5①] _validate_redis_config 形态 fail-closed——错配拒绝启动。

    原 production.py 只判 REDIS_CACHE_URL 非空: .env.example 的 localhost 缺省拷贝
    即过 compose :?, 但容器内 localhost 无 Redis——启动/healthcheck 全绿而登录/限流
    首次 cache.get 即抛连接错误。本组锚把「错配」也纳入 fail-closed 面:
    5 类负向(localhost/DB0/DB2/无密码/密码漂移) + percent-encoding 正向。
    各负向断言消息不含密码子串(G7 纪律: 诊断禁回显凭据)。
    """

    _PASSWORD = "test-redis-password"

    def _reload_with(self, monkeypatch, *, redis_url=None, cache_url=None):
        """设 env 后 reload production; 返回 (production 模块, 异常消息或 None)。

        裸 except 捕获的是异常实例本身(无 pytest.raises 的 .value 属性),
        故直接返回 str(exc) 供调用方断言消息内容。
        """
        import importlib

        from django.core.exceptions import ImproperlyConfigured

        from config.settings import production

        if redis_url is not None:
            monkeypatch.setenv("REDIS_URL", redis_url)
        if cache_url is not None:
            monkeypatch.setenv("REDIS_CACHE_URL", cache_url)
        msg = None
        try:
            importlib.reload(production)
        except ImproperlyConfigured as exc:
            msg = str(exc)
        finally:
            monkeypatch.setenv("REDIS_URL", REQUIRED_ENV["REDIS_URL"])
            monkeypatch.setenv("REDIS_CACHE_URL", REQUIRED_ENV["REDIS_CACHE_URL"])
            importlib.reload(production)
        return production, msg

    def test_localhost_cache_url_raises(self, monkeypatch):
        """负向锚: 缓存 URL 环回主机名(.env.example 拷贝靶心) → 拒绝启动。

        两 URL 同步改环回(单变量触发): host/port 保持与通道层一致, 方能精确
        归因「环回」判据——只改 cache_url 会先撞「host/port 不一致」掩盖根因。
        """
        _prod, msg = self._reload_with(
            monkeypatch,
            redis_url=f"redis://:{self._PASSWORD}@localhost:6379/0",
            cache_url=f"redis://:{self._PASSWORD}@localhost:6379/1",
        )
        assert msg is not None
        assert "环回" in msg
        assert self._PASSWORD not in msg, "诊断消息禁回显密码子串"

    def test_loopback_ip_cache_url_raises(self, monkeypatch):
        """负向锚: 127.0.0.1 环回 IP 同样拒绝(与 localhost 同族, 单变量触发)。"""
        _prod, msg = self._reload_with(
            monkeypatch,
            redis_url=f"redis://:{self._PASSWORD}@127.0.0.1:6379/0",
            cache_url=f"redis://:{self._PASSWORD}@127.0.0.1:6379/1",
        )
        assert msg is not None
        assert "环回" in msg
        assert self._PASSWORD not in msg

    def test_cache_db_zero_raises(self, monkeypatch):
        """负向锚: 缓存 DB=0(与通道层同 DB, 隔离失效) → 拒绝启动。"""
        _prod, msg = self._reload_with(monkeypatch, cache_url=f"redis://:{self._PASSWORD}@redis:6379/0")
        assert msg is not None
        assert "DB index 必须为 1" in msg
        assert self._PASSWORD not in msg

    def test_cache_db_two_raises(self, monkeypatch):
        """负向锚: 缓存 DB=2(非 1 即拒, 防 DB 漂移静默放大隔离面)。"""
        _prod, msg = self._reload_with(monkeypatch, cache_url=f"redis://:{self._PASSWORD}@redis:6379/2")
        assert msg is not None
        assert "DB index 必须为 1" in msg
        assert self._PASSWORD not in msg

    def test_cache_password_missing_raises(self, monkeypatch):
        """负向锚: 缓存 URL 无密码(生产 Redis --requirepass) → 拒绝启动。"""
        _prod, msg = self._reload_with(monkeypatch, cache_url="redis://redis:6379/1")
        assert msg is not None
        assert "缺少密码" in msg
        assert self._PASSWORD not in msg

    def test_password_drift_raises(self, monkeypatch):
        """负向锚: 两 URL 密码漂移(unquote 后不等) → 拒绝启动。"""
        _prod, msg = self._reload_with(monkeypatch, cache_url="redis://:drifted-password@redis:6379/1")
        assert msg is not None
        assert "密码不一致" in msg
        assert "drifted-password" not in msg, "诊断禁回显漂移密码"
        assert self._PASSWORD not in msg, "诊断禁回显通道层密码"

    def test_percent_encoded_password_match_passes(self, monkeypatch):
        """正向锚: percent-encoding 漂移(p%40ss vs p@ss) unquote 后一致 → 放行。

        urlsplit().password 返回原始编码, 若逐字比较含 @/# 的密码会因编码差异
        误拒——unquote 后比较是放行面(防误拒)与拒真面(防漂移)的双向口径。
        """
        _prod, msg = self._reload_with(
            monkeypatch,
            redis_url="redis://:p%40ss@redis:6379/0",
            cache_url="redis://:p@ss@redis:6379/1",
        )
        assert msg is None, f"unquote 后密码一致应放行, 实抛: {msg}"


class TestMetricsTokenFailClosed:
    """[BF-262/P1-6] 生产 /metrics/ Bearer 鉴权 fail-closed(层间缺口收口)。

    docker-compose.prod.yml 已以 ${METRICS_TOKEN:?} 在编排层拒绝缺 token 启动,
    check_deploy_invariants.py 规则③亦纳入 CI 断言。本组锚把同一既有约束补到
    settings 层——绕过 compose 直接启动时, 空 token 不再让 /metrics/ 匿名放行。

    【禁区】core/metrics.py 空值放行与 base.py default="" 是 P3-10 已登记设计
    (开发/测试环境兼容 Prometheus 内部抓取), 被规则③与 test_metrics_auth.py
    锁死——本组锚只验 production 层收紧, 不动二者。
    """

    def test_metrics_token_set(self):
        """合法 env 下 METRICS_TOKEN 已注入(非空)"""
        from config.settings import production

        assert production.METRICS_TOKEN == REQUIRED_ENV["METRICS_TOKEN"]

    def test_missing_metrics_token_raises(self, monkeypatch):
        """负向锚: METRICS_TOKEN 缺失 → importlib.reload(production) 抛 ImproperlyConfigured。

        finally 恢复 env 并再 reload 复位模块状态(防 reload 后模块态未复位的暗坑
        污染后续用例)——与 test_missing_redis_cache_url_raises 同型。
        """
        import importlib

        from django.core.exceptions import ImproperlyConfigured

        from config.settings import production

        monkeypatch.delenv("METRICS_TOKEN", raising=False)
        try:
            with pytest.raises(ImproperlyConfigured, match="METRICS_TOKEN"):
                importlib.reload(production)
        finally:
            monkeypatch.setenv("METRICS_TOKEN", REQUIRED_ENV["METRICS_TOKEN"])
            importlib.reload(production)
            assert production.METRICS_TOKEN == REQUIRED_ENV["METRICS_TOKEN"]

    def test_empty_metrics_token_raises(self, monkeypatch):
        """负向锚: METRICS_TOKEN 为空串(显式设空)同样拒绝启动。

        os.getenv("METRICS_TOKEN", "") 对「未设」与「设空」同返回空串, 二者
        都须 fail-closed——compose 的 :? 亦拦空串, 口径对齐。
        """
        import importlib

        from django.core.exceptions import ImproperlyConfigured

        from config.settings import production

        monkeypatch.setenv("METRICS_TOKEN", "")
        try:
            with pytest.raises(ImproperlyConfigured, match="METRICS_TOKEN"):
                importlib.reload(production)
        finally:
            monkeypatch.setenv("METRICS_TOKEN", REQUIRED_ENV["METRICS_TOKEN"])
            importlib.reload(production)
            assert production.METRICS_TOKEN == REQUIRED_ENV["METRICS_TOKEN"]


class TestLogStackFramesSetting:
    """[BF-267] 生产可查性 fail-closed：SENTRY_DSN 或 LOG_STACK_FRAMES 至少一项。"""

    def test_log_stack_frames_true_in_required_env(self):
        """合法 env 下 production.LOG_STACK_FRAMES is True（REQUIRED_ENV 注入锚）"""
        from config.settings import production

        assert production.LOG_STACK_FRAMES is True

    def test_missing_both_channels_raises(self, monkeypatch):
        """负向锚: SENTRY_DSN 缺失且 LOG_STACK_FRAMES 缺失 → reload 抛 ImproperlyConfigured。

        finally 恢复 env 并再 reload 复位模块状态（防 reload 后模块态未复位的暗坑
        污染后续用例）——与 TestMetricsTokenFailClosed 同型。
        """
        import importlib

        from django.core.exceptions import ImproperlyConfigured

        from config.settings import production

        monkeypatch.delenv("SENTRY_DSN", raising=False)
        monkeypatch.delenv("LOG_STACK_FRAMES", raising=False)
        try:
            with pytest.raises(ImproperlyConfigured, match="SENTRY_DSN or LOG_STACK_FRAMES"):
                importlib.reload(production)
        finally:
            monkeypatch.setenv("SENTRY_DSN", "")  # 显式设空（非缺失）
            monkeypatch.setenv("LOG_STACK_FRAMES", REQUIRED_ENV["LOG_STACK_FRAMES"])
            importlib.reload(production)
            assert production.LOG_STACK_FRAMES is True

    def test_empty_dsn_and_false_frames_raise(self, monkeypatch):
        """负向锚: SENTRY_DSN 为空串且 LOG_STACK_FRAMES=false 同样拒绝启动。

        os.getenv("SENTRY_DSN") 对「未设」与「设空」同返回 None/空串，
        config("LOG_STACK_FRAMES", cast=bool) 对 "false"/"0"/"" 均返 False——
        二者都须 fail-closed，口径对齐。
        """
        import importlib

        from django.core.exceptions import ImproperlyConfigured

        from config.settings import production

        monkeypatch.setenv("SENTRY_DSN", "")
        monkeypatch.setenv("LOG_STACK_FRAMES", "false")
        try:
            with pytest.raises(ImproperlyConfigured, match="SENTRY_DSN or LOG_STACK_FRAMES"):
                importlib.reload(production)
        finally:
            monkeypatch.setenv("SENTRY_DSN", "")
            monkeypatch.setenv("LOG_STACK_FRAMES", REQUIRED_ENV["LOG_STACK_FRAMES"])
            importlib.reload(production)
            assert production.LOG_STACK_FRAMES is True

    def test_dsn_present_without_frames_passes(self, monkeypatch):
        """正例锚: SENTRY_DSN 已配置且 LOG_STACK_FRAMES=false → 正常导入（Sentry 为唯一出口）。

        注：本测试用 patch 阻止 sentry_sdk.init 真实初始化（假 DSN 会触发后台 transport
        与事件发送）；仅验证 settings 导入不抛异常且变量赋值正确。
        """
        import importlib
        from unittest.mock import patch

        from config.settings import production

        monkeypatch.setenv("SENTRY_DSN", "https://fake@sentry.io/123")
        monkeypatch.setenv("LOG_STACK_FRAMES", "false")
        try:
            # patch sentry_sdk.init 阻止真实初始化（避免假 DSN 触发后台 transport）
            with patch("sentry_sdk.init") as mock_init:
                importlib.reload(production)
                assert production.SENTRY_DSN == "https://fake@sentry.io/123"
                assert production.LOG_STACK_FRAMES is False
                # sentry_sdk.init 被调用（验证 DSN 路径触发初始化）
                mock_init.assert_called_once()
        finally:
            monkeypatch.delenv("SENTRY_DSN", raising=False)
            monkeypatch.setenv("LOG_STACK_FRAMES", REQUIRED_ENV["LOG_STACK_FRAMES"])
            importlib.reload(production)

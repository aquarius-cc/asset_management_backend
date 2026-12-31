import os
from urllib.parse import unquote, urlsplit

from decouple import config
from django.core.exceptions import ImproperlyConfigured

from .base import *


# 生产环境关闭调试
DEBUG = False

# 【修复】从环境变量强制读取密钥,缺失时抛出异常
# 统一使用 SECRET_KEY 变量名,与 base.py 保持一致
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise ImproperlyConfigured("SECRET_KEY environment variable is required in production")

# C-2: 额外验证 — 拒绝已知弱密钥（belt-and-suspenders）
_INSECURE_KEYS = frozenset(
    {
        "django-insecure-placeholder-see-env-settings",
        "django-insecure-dev-only-key-change-in-production-1234567890",
        "change-me-in-production",
        "your-secret-key-here-change-in-production",
        "change-this-to-a-real-secret-key-before-running",
        "changeme",
        "dev-only-key-!@#$%^&*()_+-=[]{}|;:,.<>?-not-for-production-2026",
    }
)
if SECRET_KEY in _INSECURE_KEYS or len(SECRET_KEY) < 20:
    raise ImproperlyConfigured(
        "SECRET_KEY is too weak for production. Must be ≥20 characters.\n"
        'Generate: python -c "from django.core.management.utils import '
        'get_random_secret_key; print(get_random_secret_key())"'
    )

# 【修复】ALLOWED_HOSTS 缺失时抛出异常
ALLOWED_HOSTS = os.getenv("ALLOWED_HOSTS", "")
if not ALLOWED_HOSTS:
    raise ImproperlyConfigured("ALLOWED_HOSTS environment variable is required in production")
ALLOWED_HOSTS = [host.strip() for host in ALLOWED_HOSTS.split(",") if host.strip()]

# 生产数据库(通过环境变量配置)
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME", "asset_management"),
        "USER": os.getenv("DB_USER", "postgres"),
        "PASSWORD": os.getenv("DB_PASSWORD"),
        "HOST": os.getenv("DB_HOST", "localhost"),
        "PORT": os.getenv("DB_PORT", "5432"),
        # 【修复】补充连接池配置
        "CONN_MAX_AGE": 600,
        "CONN_HEALTH_CHECKS": True,
    }
}

# DB_PASSWORD 缺失时立即报错,与 SECRET_KEY 同等待遇
if not DATABASES["default"]["PASSWORD"]:
    raise ImproperlyConfigured("DB_PASSWORD environment variable is required in production")

# 安全设置
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_SECURE = True
# JWT 认证 Cookie (access/refresh/csrftoken) 仅通过 HTTPS 传输
JWT_AUTH_COOKIE_SECURE = True
# 【AUD-21 批次2】自助注册生产 fail-closed: 未显式设置 AUTH_SELF_REGISTRATION_ENABLED=true 即关闭
# (显式导入 decouple.config: --strict no-implicit-reexport 下 from .base import * 不携带 config)
AUTH_SELF_REGISTRATION_ENABLED = config("AUTH_SELF_REGISTRATION_ENABLED", default=False, cast=bool)

# 【安全头治理】所有安全响应头由 Nginx 边缘层唯一下发
# 理由: /static/、/media/ 由 Nginx 直接服务(绕过 Django), 只有 Nginx 能全量覆盖
# 关闭 Django SecurityMiddleware 的安全头发射, 避免双发:
SECURE_HSTS_SECONDS = 0  # HSTS 由 Nginx 唯一下发(max-age=63072000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
SECURE_CONTENT_TYPE_NOSNIFF = False  # X-Content-Type-Options 由 Nginx 下发
SECURE_REFERRER_POLICY = ""  # Referrer-Policy 由 Nginx 下发
# XFrameOptionsMiddleware 从生产 MIDDLEWARE 中移除(见下方 MIDDLEWARE 覆写)
# X-Frame-Options 由 Nginx 下发

# HTTPS 重定向 + 反向代理识别(与安全头正交, 保持不动)
SECURE_SSL_REDIRECT = True
# 【修复】Nginx 反向代理：Django 通过此头识别原始 HTTPS 协议
# 缺失会导致 SECURE_SSL_REDIRECT=True 引发无限重定向循环
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# 【安全头治理】移除 XFrameOptionsMiddleware — X-Frame-Options 由 Nginx 唯一下发
# base.py 中保留该中间件, 开发环境行为不变
MIDDLEWARE = [m for m in MIDDLEWARE if m != "django.middleware.clickjacking.XFrameOptionsMiddleware"]

# 静态文件收集(由 Nginx 代管)
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_ROOT = BASE_DIR / "media"

# 限制 CORS(从环境变量读取)
CORS_ALLOW_ALL_ORIGINS = False
cors_origins = os.getenv("CORS_ALLOWED_ORIGINS", "")
CORS_ALLOWED_ORIGINS = [origin.strip() for origin in cors_origins.split(",") if origin.strip()]

# 生产环境控制台使用 JSON 格式(OC-2)；trace_id filter 由 base.py 统一挂载(M-23 DR-1 收敛)
LOGGING["handlers"]["console"]["level"] = "INFO"  # 方案 A：stdout 成为文件 handler 超集（INFO 级请求日志也透传）
LOGGING["handlers"]["console"]["formatter"] = "json"
LOGGING["loggers"]["django"]["level"] = "WARNING"
LOGGING["loggers"]["rest_framework"]["level"] = "WARNING"

# WebSocket 通道层:生产环境必须使用 Redis
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {"hosts": [os.getenv("REDIS_URL")]},  # type: ignore[dict-item]
    },
}

# REDIS_URL 缺失时立即报错,Docker 容器内 127.0.0.1 不可达
if not CHANNEL_LAYERS["default"]["CONFIG"]["hosts"][0]:  # type: ignore[index]
    raise ImproperlyConfigured("REDIS_URL environment variable is required in production")

# 【DR-1 收敛】InMemoryChannelLayer 禁止用于生产(必须使用 Redis)
if CHANNEL_LAYERS["default"]["BACKEND"] == "channels.layers.InMemoryChannelLayer":
    raise ImproperlyConfigured("生产环境禁止使用 InMemoryChannelLayer, 必须使用 Redis")

# ==================== 应用缓存(批次 3/M10): 生产 fail-closed → Redis ====================
# 登录锁定/DRF 限流/部门后代缓存共享 Redis(多 worker 计数一致,消除 LocMem 阈值放大)。
# 与通道层隔离: 缓存用 DB 1、通道层用 DB 0(compose 注入 REDIS_CACHE_URL)。
# fail-closed: 缺失即拒绝启动——LocMem 静默退化会放大锁定阈值(5 × worker 数)。
# 【BF-276/P7-5①】缺失校验之外增形态 fail-closed(_validate_redis_config):
# .env.example 的 localhost 缺省拷贝即过 compose :? 但容器内 localhost 无 Redis,
# 启动/healthcheck 全绿而登录/限流首次 cache.get 即抛——fail-closed 只挡「缺失」
# 不挡「错配」的缺口在此收口。部署形态三锚见 check_deploy_invariants.py 规则⑥。
REDIS_CACHE_URL = os.getenv("REDIS_CACHE_URL", "")
if not REDIS_CACHE_URL:
    raise ImproperlyConfigured("REDIS_CACHE_URL environment variable is required in production")


def _parse_redis_url(value: str, var_name: str) -> tuple[str, str, int, str | None, int]:
    """解析 Redis URL 为 (scheme, hostname, port, password, db) 五元组。

    非法形态抛 ImproperlyConfigured——消息只报字段名, 禁回显 URL/密码(G7 纪律)。
    urlsplit().password 返回 percent-encoding 原始编码, 调用方比较前须 unquote。
    """
    parts = urlsplit(value)
    if parts.scheme not in ("redis", "rediss"):
        raise ImproperlyConfigured(f"{var_name}: scheme 必须为 redis 或 rediss(现 '{parts.scheme}')")
    if not parts.hostname:
        raise ImproperlyConfigured(f"{var_name}: 缺少主机名(期望 redis://[:password@]host[:port][/db])")
    try:
        port = parts.port or 6379
    except ValueError:
        raise ImproperlyConfigured(f"{var_name}: 端口非法(须为 1-65533 数字)") from None
    db_path = parts.path.lstrip("/")
    try:
        db = int(db_path) if db_path else 0
    except ValueError:
        raise ImproperlyConfigured(f"{var_name}: DB index 非法(须为数字路径, 如 /1)") from None
    return parts.scheme, parts.hostname, port, parts.password, db


def _validate_redis_config(redis_url: str, cache_url: str, key_prefix: str) -> None:
    """双 URL 形态交叉校验(P7-5① 错配收口); 违例抛 ImproperlyConfigured, 消息禁回显密码。

    校验面: host/port 两 URL 一致 / 缓存密码 unquote 后非空且与通道层一致 /
    缓存 DB 强制 =1(与通道层 DB 0 隔离, 对齐证据清单 P7-5 #4 判据) /
    hostname 拒环回(localhost/127.0.0.1/::1——容器内 localhost 无 Redis) /
    KEY_PREFIX 非空(键空间隔离, base.py CACHE_REDIS_KEY_PREFIX 缺省漂移防线)。
    """
    _scheme_r, host_r, port_r, pass_r, _db_r = _parse_redis_url(redis_url, "REDIS_URL")
    _scheme_c, host_c, port_c, pass_c, db_c = _parse_redis_url(cache_url, "REDIS_CACHE_URL")
    if (host_r, port_r) != (host_c, port_c):
        raise ImproperlyConfigured(
            "REDIS_CACHE_URL 与 REDIS_URL 的 host/port 不一致(缓存与通道层须同实例隔离 DB: 缓存 DB1/通道 DB 0)"
        )
    # 环回检查先于凭据类检查: localhost 形态须命中「环回」判据而非先撞密码/DB
    # (判据归因精确性——.env.example 拷贝靶心的诊断消息应直指环回根因)。
    loopback = {"localhost", "127.0.0.1", "::1"}
    if host_c.lower() in loopback or host_r.lower() in loopback:
        raise ImproperlyConfigured(
            "REDIS_URL/REDIS_CACHE_URL 主机名禁止环回地址(容器内 localhost 无 Redis, "
            "启动全绿而运行期连接失败; 生产须 redis 服务名)"
        )
    if not key_prefix:
        raise ImproperlyConfigured("CACHE_REDIS_KEY_PREFIX 为空(键空间隔离失效, 请检查 base.py 配置)")
    if not pass_c:
        raise ImproperlyConfigured("REDIS_CACHE_URL 缺少密码(生产 Redis 须 --requirepass, 占位/缺省值拒绝)")
    if unquote(pass_c) != unquote(pass_r or ""):
        raise ImproperlyConfigured(
            "REDIS_CACHE_URL 与 REDIS_URL 密码不一致(unquote 后比较, 防 percent-encoding 差异误拒)"
        )
    if db_c != 1:
        raise ImproperlyConfigured(f"REDIS_CACHE_URL 的 DB index 必须为 1(现 {db_c}; 与通道层 DB 0 隔离)")


_validate_redis_config(os.getenv("REDIS_URL", ""), REDIS_CACHE_URL, CACHE_REDIS_KEY_PREFIX)

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_CACHE_URL,
        "OPTIONS": {
            "socket_timeout": CACHE_REDIS_SOCKET_TIMEOUT_SECONDS,
            "socket_connect_timeout": CACHE_REDIS_CONNECT_TIMEOUT_SECONDS,
            "retry_on_timeout": CACHE_REDIS_RETRY_ON_TIMEOUT,
        },
        "KEY_PREFIX": CACHE_REDIS_KEY_PREFIX,
    }
}

# ==================== /metrics/ Bearer 鉴权(BF-262/P1-6): 生产 fail-closed ====================
# docker-compose.prod.yml 已以 ${METRICS_TOKEN:?} 在编排层拒绝缺 token 启动,
# check_deploy_invariants.py 规则③亦把该形态纳入 CI 断言。本断言把同一既有约束
# 补到 settings 层——**层间缺口收口, 非新增红线**: 绕过 compose 直接启动(daphne/
# manage.py/runserver)时, 空 token 不再让 /metrics/ 匿名放行 QPS/延迟/5xx/审计写入
# 失败/通知死信指标(BF-190 登记口径)。
# 【禁区】core/metrics.py 的空值放行与 base.py 的 default="" 是 P3-10 已登记设计
# (开发/测试环境兼容 Prometheus 内部抓取), 被 check_deploy_invariants 规则③与
# core/tests/test_metrics_auth.py 锁死——本断言**只在 production 层**收紧, 不动二者。
METRICS_TOKEN = os.getenv("METRICS_TOKEN", "")
if not METRICS_TOKEN:
    raise ImproperlyConfigured("METRICS_TOKEN environment variable is required in production")

# ==================== BF-267 7-3/AR-4: 生产可查性 fail-closed ====================
# 显式声明 LOG_STACK_FRAMES(不改 base.py 默认值, AR-4 纪律; config 已在 :3 导入)。
# Sentry DSN 与受控帧摘要通道至少配置一项, 否则生产拒绝启动——双通道皆空时
# 异常不可查(A5/OC-3 禁 exc_info 落日志, Sentry 为唯一完整堆栈出口)。
# 形态对齐 :144-155 METRICS_TOKEN 先例(层间缺口收口, 非新增红线)。
LOG_STACK_FRAMES = config("LOG_STACK_FRAMES", default=False, cast=bool)

# ==================== Sentry 错误追踪(B-观测性) ====================
# 仅生产环境、通过 SENTRY_DSN 启用; 未设置时零侵入跳过
SENTRY_DSN = os.getenv("SENTRY_DSN")

# 【BF-267 fail-closed】DSN 缺失且受控帧摘要未开 → 拒绝启动(双通道皆空不可查)。
# 提示文案说明二者至少配置一项及配置方式; A5/OC-3 禁止 exc_info 落日志。
if not SENTRY_DSN and not LOG_STACK_FRAMES:
    raise ImproperlyConfigured(
        "Production requires SENTRY_DSN or LOG_STACK_FRAMES=true (at least one error-reporting channel). "
        "A5/OC-3 forbids exc_info in logs; configure SENTRY_DSN for full stack traces, or set "
        "LOG_STACK_FRAMES=true for controlled frame summaries (relative paths/line numbers/function names only)."
    )

if SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.django import DjangoIntegration

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[DjangoIntegration()],
        traces_sample_rate=0.1,
        # 性能分析(依赖 traces 采样开启)
        profiles_sample_rate=0.1,
        # send_default_pii=False: 不上报用户 IP/姓名等 PII
        send_default_pii=False,
        environment=os.getenv("DJANGO_ENVIRONMENT", "production"),
        release=os.getenv("APP_VERSION", "unknown"),
    )

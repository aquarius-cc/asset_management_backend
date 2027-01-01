# =============================================================================
# Nginx 虚拟主机配置模板 —— HTTP-only 引导态（M-37 三态状态机·态1）
# =============================================================================
# 使用场景: ${CERT_PATH}/fullchain.pem 不存在时（全新首装 / 证书卷丢失）由
# entrypoint.sh 选择本模板渲染, 打破「nginx 依赖证书、certbot 依赖 nginx」死锁。
# 与完整 TLS 模板(default.conf.tpl)的差异:
#   - 无 443 server 块(证书不存在, 引用即启动失败)
#   - 80 端口直接承载全部业务路由(API/health/ws/静态/SPA), 签发窗口业务不断
#   - 无 HSTS 头(避免 TLS 前污染浏览器缓存; 其余安全头保留)
#   - 保留 acme-challenge 路由供 certbot webroot HTTP-01 验证
# 证书首现后由 cert-watch.sh 重渲染 default.conf.tpl 并 reload 切入 TLS 态。
#
# 变量由 entrypoint.sh 通过 envsubst 渲染: ${DOMAIN} ${CERT_PATH}

server {
    listen 80;
    server_name ${DOMAIN};

    # 【MA-15】CSP 单源下发点（观察期先 Report-Only,一周后切下行 enforce）
    # 【BF-278】HTTP 态引导期需放行 ws://${DOMAIN}（TLS 模板已覆盖 wss，本模板专补 ws）
    add_header Content-Security-Policy-Report-Only "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' wss://${DOMAIN} ws://${DOMAIN}; font-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; report-uri /_csp-violation-report/" always;
    # enforce 切换行(观察周门禁全过后启用,注释掉上一行):
    # add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' wss://${DOMAIN} ws://${DOMAIN}; font-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; report-uri /_csp-violation-report/" always;

    # Let's Encrypt ACME HTTP-01 验证 (webroot 卷与 certbot sidecar 共享)
    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
        allow all;
    }

    # --- API 代理 (30 req/s + burst 50) ---
    location /api/ {
        limit_req zone=api_limit burst=50 nodelay;

        proxy_pass http://asset_backend;
        # 安全头防御护栏: 剥离 Django 可能返回的安全头, 由 server 级 add_header 唯一下发
        proxy_hide_header Strict-Transport-Security;
        proxy_hide_header X-Content-Type-Options;
        proxy_hide_header X-Frame-Options;
        proxy_hide_header Referrer-Policy;
        proxy_hide_header Permissions-Policy;
        proxy_hide_header Content-Security-Policy;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_connect_timeout 10s;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
        proxy_buffering on;
        proxy_buffer_size 8k;
        proxy_buffers 8 8k;
    }

    # --- 登录接口加强限流 (5 req/min + burst 3) ---
    location /api/v1/auth/login/ {
        limit_req zone=login_brute burst=3 nodelay;

        proxy_pass http://asset_backend;
        proxy_hide_header Strict-Transport-Security;
        proxy_hide_header X-Content-Type-Options;
        proxy_hide_header X-Frame-Options;
        proxy_hide_header Referrer-Policy;
        proxy_hide_header Permissions-Policy;
        proxy_hide_header Content-Security-Policy;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
    }

    location /api/v1/auth/token/ {
        limit_req zone=login_limit burst=3 nodelay;

        proxy_pass http://asset_backend;
        proxy_hide_header Strict-Transport-Security;
        proxy_hide_header X-Content-Type-Options;
        proxy_hide_header X-Frame-Options;
        proxy_hide_header Referrer-Policy;
        proxy_hide_header Permissions-Policy;
        proxy_hide_header Content-Security-Policy;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
    }

    # --- WebSocket 代理 (通知系统) ---
    location /ws/ {
        proxy_pass http://asset_backend;
        proxy_hide_header Strict-Transport-Security;
        proxy_hide_header X-Content-Type-Options;
        proxy_hide_header X-Frame-Options;
        proxy_hide_header Referrer-Policy;
        proxy_hide_header Permissions-Policy;
        proxy_hide_header Content-Security-Policy;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    # --- 健康检查 (无限流, 无日志) ---
    location /health/ {
        proxy_pass http://asset_backend;
        proxy_hide_header Strict-Transport-Security;
        proxy_hide_header X-Content-Type-Options;
        proxy_hide_header X-Frame-Options;
        proxy_hide_header Referrer-Policy;
        proxy_hide_header Permissions-Policy;
        proxy_hide_header Content-Security-Policy;
        proxy_set_header Host $host;
        access_log off;
    }

    location /ready/ {
        proxy_pass http://asset_backend;
        proxy_hide_header Strict-Transport-Security;
        proxy_hide_header X-Content-Type-Options;
        proxy_hide_header X-Frame-Options;
        proxy_hide_header Referrer-Policy;
        proxy_hide_header Permissions-Policy;
        proxy_hide_header Content-Security-Policy;
        proxy_set_header Host $host;
        access_log off;
    }

    # --- Prometheus 指标 (OC-4): 仅内网可抓取 ---
    # Prometheus 经容器网直抓 web:8000/metrics/，不经本 Nginx；本精确 location 仅
    # 10.0.0.0/8 代理后端、其余 deny all（纵深防御）——不落 SPA catch-all。
    location = /metrics/ {
        allow 10.0.0.0/8;
        deny all;

        proxy_pass http://asset_backend;
        proxy_hide_header Strict-Transport-Security;
        proxy_hide_header X-Content-Type-Options;
        proxy_hide_header X-Frame-Options;
        proxy_hide_header Referrer-Policy;
        proxy_hide_header Permissions-Policy;
        proxy_hide_header Content-Security-Policy;
        proxy_set_header Host $host;
        access_log off;
    }

    # --- CSP 违规上报 (MA-15: 转发 Django /_csp-violation-report/) ---
    location = /_csp-violation-report/ {
        proxy_pass http://asset_backend;
        proxy_hide_header Content-Security-Policy;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        access_log off;
    }

    # --- 静态文件 (30天缓存 + immutable 指纹) ---
    location /static/ {
        alias /app/staticfiles/;
        expires 30d;
        add_header Cache-Control "public, immutable";
        # 安全头必须显式重复 (nginx add_header 在 location 块中覆盖 server 级定义)
        add_header X-Content-Type-Options "nosniff" always;
        add_header X-Frame-Options "DENY" always;
        add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
        # 【BF-278】location 级 CSP 需显式重复（nginx add_header 覆盖 server 级），同步追加 ws://${DOMAIN}
        add_header Content-Security-Policy-Report-Only "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' wss://${DOMAIN} ws://${DOMAIN}; font-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; report-uri /_csp-violation-report/" always;
        access_log off;
    }

    # --- 媒体文件 (30天缓存) ---
    location /media/ {
        alias /app/media/;
        expires 30d;
        add_header Cache-Control "public";
        add_header X-Content-Type-Options "nosniff" always;
        add_header X-Frame-Options "DENY" always;
        add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
        # 【BF-278】location 级 CSP 同步追加 ws://${DOMAIN}
        add_header Content-Security-Policy-Report-Only "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' wss://${DOMAIN} ws://${DOMAIN}; font-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; report-uri /_csp-violation-report/" always;
        access_log off;
    }

    # --- 前端 SPA (Vue Router History 模式 fallback) ---
    location / {
        root /app/dist;
        index index.html;
        try_files $uri $uri/ /index.html;
    }
}

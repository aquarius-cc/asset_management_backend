# =============================================================================
# 备份容器: PostgreSQL 全量 + Redis RDB + 媒体文件 归档 + 恢复演练
# =============================================================================
FROM postgres:16-alpine

# BF-273: redis 包提供 redis-cli(redis_backup.sh --rdb 依赖,postgres:16-alpine 基镜像不自带)
RUN apk add --no-cache dcron bash aws-cli redis

COPY asset_management_backend/scripts/backup.sh /backup.sh
COPY asset_management_backend/scripts/backup_verify.sh /verify.sh
COPY asset_management_backend/scripts/redis_backup.sh /redis_backup.sh
COPY asset_management_backend/scripts/media_backup.sh /media_backup.sh
COPY asset_management_backend/scripts/restore_test.sh /restore_test.sh
COPY asset_management_backend/scripts/backup_status.sh /backup_status.sh
COPY asset_management_backend/docker/backup/crontab /etc/crontabs/root
# BF-273: /backup_status.sh 补入执行位(防宿主侧 git 执行位丢失致 --selftest 直跑 permission denied;
# 容器内正常路径为 source 调用,不需要执行位——两处互为冗余)
RUN chmod +x /backup.sh /verify.sh /redis_backup.sh /media_backup.sh /restore_test.sh /backup_status.sh \
    && chmod 600 /etc/crontabs/root

ENTRYPOINT ["crond", "-f", "-l", "2"]

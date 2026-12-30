#!/bin/bash
# restore_test.sh - 恢复演练脚本
# 依据: 08-数据备份恢复方案.md §4 恢复演练
# 用法: ./restore_test.sh <backup_file> [test_db_name]
# 环境变量: DB_HOST, DB_PORT, DB_USER, DB_PASSWORD
# BF-273 改造: 严格 RESTORE_OK(createdb 与 pg_restore 退出码均须 0)/stderr 留存报告/
#             四条件综合判定(RESTORE_OK && RTO && TABLE_COUNT>0 && ASSET_COUNT>0)/
#             EXIT trap 写 drill 域指标(置于参数校验之前, 参数缺失也记 drill 失败)
set -uo pipefail

# --- BF-273: 状态追踪管道(trap 前置, 覆盖参数校验失败的退出路径) ---
# 容器内路径 /backup_status.sh(Dockerfile COPY); 宿主直跑时守卫静默跳过
[ -f /backup_status.sh ] && . /backup_status.sh || true

_restore_exit_handler () {
  local _rc=$?
  # 跳过分支不计入成功/失败指标(对齐 backup.sh 的 _BACKUP_SKIP 语义)
  if [ -n "${_RESTORE_SKIP:-}" ]; then return 0; fi
  if type backup_status_write >/dev/null 2>&1; then
    backup_status_write "$_rc" drill
  fi
}
trap _restore_exit_handler EXIT

BACKUP_FILE="${1:?用法: $0 <backup_file> [test_db_name]}"
TEST_DB="${2:-asset_management_restore_test}"
DB_HOST="${DB_HOST:-localhost}"
DB_PORT="${DB_PORT:-5432}"
DB_USER="${DB_USER:-postgres}"
RESULT_DIR="${RESULT_DIR:-/tmp/restore_test_results}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
RESULT_FILE="$RESULT_DIR/restore_test_${TIMESTAMP}.md"
# BF-273: stderr 留存日志(pg_restore/pg_dump 诊断信息入报告, 去 2>/dev/null 盲点; 假红可诊断)
STDERR_LOG="$RESULT_DIR/restore_test_${TIMESTAMP}.stderr.log"

mkdir -p "$RESULT_DIR"

# --- 状态追踪(严格口径: 双退出码均须 0 才为 true; BF-273 封板拍板) ---
CREATEDB_RC=1
PG_RESTORE_RC=1
RESTORE_OK=false
TABLE_COUNT=0
ASSET_COUNT=0
DURATION=0

# --- 步骤 0: 预清理(防上次演练被 kill 残留测试库导致本次失败) ---
PGPASSWORD="$DB_PASSWORD" dropdb -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" --if-exists "$TEST_DB" 2>/dev/null || true

echo "# 恢复演练报告" > "$RESULT_FILE"
echo "" >> "$RESULT_FILE"
echo "- **时间**: $(date '+%Y-%m-%d %H:%M:%S')" >> "$RESULT_FILE"
echo "- **备份文件**: $(basename "$BACKUP_FILE")" >> "$RESULT_FILE"
echo "- **测试数据库**: $TEST_DB" >> "$RESULT_FILE"
echo "" >> "$RESULT_FILE"

# --- 步骤 1: 创建测试数据库(BF-273: 捕获返回码, 真实失败不再 || true 吞掉) ---
echo "## 步骤 1: 创建测试数据库" >> "$RESULT_FILE"
PGPASSWORD="$DB_PASSWORD" createdb -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" "$TEST_DB" 2>>"$STDERR_LOG"
CREATEDB_RC=$?
echo "- **createdb 退出码**: $CREATEDB_RC" >> "$RESULT_FILE"
if [ "$CREATEDB_RC" -ne 0 ]; then
  echo "❌ 测试数据库 $TEST_DB 创建失败(退出码 $CREATEDB_RC), stderr 见 $STDERR_LOG" >> "$RESULT_FILE"
else
  echo "✅ 测试数据库 $TEST_DB 已就绪" >> "$RESULT_FILE"
fi

# --- 步骤 2: 恢复全量备份(BF-273: 捕获 PG_RESTORE_RC, stderr 留存) ---
echo "## 步骤 2: 全量恢复" >> "$RESULT_FILE"
START_TIME=$(date +%s)
PGPASSWORD="$DB_PASSWORD" pg_restore \
  -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" \
  -d "$TEST_DB" \
  --clean --if-exists \
  --no-owner --no-privileges \
  "$BACKUP_FILE" 2>>"$STDERR_LOG"
PG_RESTORE_RC=$?
END_TIME=$(date +%s)
DURATION=$((END_TIME - START_TIME))
echo "- **pg_restore 退出码**: $PG_RESTORE_RC" >> "$RESULT_FILE"
echo "- **耗时**: ${DURATION} 秒" >> "$RESULT_FILE"
echo "- **stderr 日志**: $STDERR_LOG" >> "$RESULT_FILE"
if [ "$DURATION" -lt 3600 ]; then
  echo "- **RTO 达标**: ✅ (< 3600s)" >> "$RESULT_FILE"
else
  echo "- **RTO 达标**: ❌ (≥ 3600s)" >> "$RESULT_FILE"
fi

# --- BF-273: 严格 RESTORE_OK 判定(createdb 与 pg_restore 退出码均须为 0) ---
if [ "$CREATEDB_RC" -eq 0 ] && [ "$PG_RESTORE_RC" -eq 0 ]; then
  RESTORE_OK=true
else
  RESTORE_OK=false
  echo "- ⚠️ 恢复存在非零退出码(createdb=$CREATEDB_RC, pg_restore=$PG_RESTORE_RC), 判为失败; 诊断见 stderr 日志" >> "$RESULT_FILE"
fi
echo "- **RESTORE_OK**: $RESTORE_OK" >> "$RESULT_FILE"

# --- 步骤 3: 数据完整性验证(BF-273: 各计数做数值格式校验, 非数值按 0 处理) ---
echo "## 步骤 3: 数据完整性" >> "$RESULT_FILE"

TABLE_COUNT=$(PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$TEST_DB" -t -A -c \
  "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE';" 2>>"$STDERR_LOG" || echo "0")
case "$TABLE_COUNT" in ''|*[!0-9]*) TABLE_COUNT=0;; esac
echo "- **表数量**: $TABLE_COUNT" >> "$RESULT_FILE"

ASSET_COUNT=$(PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$TEST_DB" -t -A -c \
  "SELECT count(*) FROM am_asset;" 2>>"$STDERR_LOG" || echo "0")
case "$ASSET_COUNT" in ''|*[!0-9]*) ASSET_COUNT=0;; esac
echo "- **资产记录数(am_asset)**: $ASSET_COUNT" >> "$RESULT_FILE"

EMPLOYEE_COUNT=$(PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$TEST_DB" -t -A -c \
  "SELECT count(*) FROM am_employee;" 2>>"$STDERR_LOG" || echo "0")
case "$EMPLOYEE_COUNT" in ''|*[!0-9]*) EMPLOYEE_COUNT=0;; esac
echo "- **员工记录数(am_employee)**: $EMPLOYEE_COUNT" >> "$RESULT_FILE"

AUTH_COUNT=$(PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$TEST_DB" -t -A -c \
  "SELECT count(*) FROM auth_user_management_table;" 2>>"$STDERR_LOG" || echo "0")
case "$AUTH_COUNT" in ''|*[!0-9]*) AUTH_COUNT=0;; esac
echo "- **认证用户数(auth_user_management_table)**: $AUTH_COUNT" >> "$RESULT_FILE"

# --- 步骤 4: 清理测试数据库 ---
echo "## 步骤 4: 清理" >> "$RESULT_FILE"
PGPASSWORD="$DB_PASSWORD" dropdb -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" "$TEST_DB" 2>/dev/null || true
echo "- 测试数据库 $TEST_DB 已清理" >> "$RESULT_FILE"

# --- 步骤 5: 综合判定(BF-273 四条件: RESTORE_OK && RTO && TABLE_COUNT>0 && ASSET_COUNT>0) ---
echo "" >> "$RESULT_FILE"
echo "## 综合判定" >> "$RESULT_FILE"
if [ "$RESTORE_OK" = true ] && [ "$DURATION" -lt 3600 ] \
   && [ "$TABLE_COUNT" -gt 0 ] && [ "$ASSET_COUNT" -gt 0 ]; then
  echo "**结论: ✅ 演练通过**" >> "$RESULT_FILE"
  echo "报告已保存: $RESULT_FILE"
  exit 0
else
  echo "**结论: ❌ 演练失败,请检查上述步骤**" >> "$RESULT_FILE"
  echo "报告已保存: $RESULT_FILE"
  exit 1
fi
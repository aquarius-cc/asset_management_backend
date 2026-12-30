#!/bin/bash
# backup_status.sh - 备份可观测状态写入（N-2 / 对抗设计 / BF-273 多域扩展）
# 由 backup.sh(pg) / redis_backup.sh / media_backup.sh / backup_verify.sh / restore_test.sh 的 EXIT trap 调用。
#
# 契约（BF-273 封版）：
#   1. 原子发布：同卷 tmp→mv、非 root 可读(644)、写入失败不反噬业务(最佳努力)。
#   2. 域解析优先级：BACKUP_DOMAIN 环境变量 > 显式第二参数 > basename "$0" case 映射；
#      映射表 backup.sh→pg、redis_backup.sh→redis、media_backup.sh→media、
#      verify.sh|backup_verify.sh→verify、restore_test.sh→drill；
#      三来源结果一律经白名单 pg|redis|media|verify|drill 校验，未知域拒写时间戳、
#      仅在失败时累计聚合 backup_failures_total（防 . / 等字符进入 Prometheus 指标名）。
#   3. 指标键：
#      - legacy：backup_last_success_timestamp 仅 pg 域成功刷新；
#        backup_failures_total 为所有域失败聚合递增（既有语义零改动，
#        BackupOverdue/BackupFailed/BackupMetricsMissing 三规则基准不变）。
#      - 分域：backup_<domain>_last_success_timestamp(gauge) +
#        backup_<domain>_failures_total(counter)，domain ∈ redis|media|verify|drill；
#        pg 域无分域键（legacy 双键即其专属通道）。
#   4. 时间戳键按需写入：仅该域首次成功后才出现；严禁缺失补 0——
#      否则 time() - 0 立即为真，新域首告被错误提前触发；域失败只累计 failures。
#      缺失戳由 absent() 规则兜底（BackupVerify/Media/Redis/RestoreDrillMetricMissing）。
#   5. 合并写入：awk 仅提取既有数值，全量重生成每指标唯一 HELP/TYPE 块的完整 .prom
#      （textfile 解析器不接受同一指标重复 HELP/TYPE 行）；文件缺失则创建、
#      域键缺失则追加、绝不覆盖其他域既有键。
#   6. 并发：flock 独立 fd 8（调用方脚本已占 fd 9 如 backup.sh:34，本函数被 source
#      进同一 shell，复用 9 会覆盖外层锁句柄）；子 shell 包裹；保留 command -v flock
#      降级分支（对齐 backup.sh:33 口径，宁重复勿漏记）。
#   7. --selftest：临时目录多域顺序/并发写自测（bash /backup_status.sh --selftest），
#      有 flock 时断言键全集+计数完整，降级模式仅断言键全集不丢。

# 合法域白名单（与 alert_rules.yml 分域指标键一一对应）
_BACKUP_STATUS_DOMAINS="pg redis media verify drill"

# basename → 域 token 映射（容器内为 /verify.sh，宿主直跑为 backup_verify.sh，双名必覆盖）
_backup_status_domain_from_name () {
  case "$1" in
    backup.sh)        echo "pg" ;;
    redis_backup.sh)  echo "redis" ;;
    media_backup.sh)  echo "media" ;;
    verify.sh|backup_verify.sh) echo "verify" ;;
    restore_test.sh)  echo "drill" ;;
    *)                echo "" ;;
  esac
}

# 域解析：BACKUP_DOMAIN 环境变量 > 显式第二参数 > basename "$0"；白名单外返回空
_backup_status_resolve_domain () {
  local _explicit="${1:-}" _candidate=""
  if [ -n "${BACKUP_DOMAIN:-}" ]; then
    _candidate="$BACKUP_DOMAIN"
  elif [ -n "$_explicit" ]; then
    _candidate="$_explicit"
  else
    _candidate="$(_backup_status_domain_from_name "$(basename "${BASH_SOURCE[1]:-$0}" 2>/dev/null || echo unknown)")"
  fi
  case " $_BACKUP_STATUS_DOMAINS " in
    *" $_candidate "*) echo "$_candidate" ;;
    *)                 echo "" ;;
  esac
}

backtrack () {
  echo "# BACKUP STATUS TRACE" >&2
  echo "# Status: $(date -Iseconds) | RC: $1 | File: ${BACKUP_STATUS_DIR:-/data/backup_status}/backup_status.prom" >&2
}

backup_status_write () {
  local _rc="${1:-1}"
  local _dir="${BACKUP_STATUS_DIR:-/data/backup_status}"
  local _domain
  _domain="$(_backup_status_resolve_domain "${2:-}")"
  # 最佳努力：任何异常静默吞掉，备份业务流程不受影响
  {
    mkdir -p "$_dir" 2>/dev/null || true
    umask 022
    chmod 755 "$_dir" 2>/dev/null || true
    local f="$_dir/backup_status.prom"
    local now
    now=$(date +%s 2>/dev/null || echo 0)
    # flock 保护：fd 8 独立于调用方已占用的 fd 9；子 shell 包裹防句柄泄漏；降级分支照常执行
    if command -v flock >/dev/null 2>&1; then
      (
        exec 8>"$_dir/.backup_status.lock"
        if flock -w 10 8; then
          _backup_status_merge_write "$f" "$_rc" "$_domain" "$now"
        else
          # 锁等待超时(>10s)：防御性跳过并留痕（调用方脚本各自有业务锁，重叠窗口极小）
          echo "# BACKUP STATUS: flock timeout, skip write" >&2
        fi
      ) 2>/dev/null || true
    else
      _backup_status_merge_write "$f" "$_rc" "$_domain" "$now"
    fi
  } 2>/dev/null || true
  return 0
}

# 合并写入内部实现：读既有数值 → 按域更新 → 全量重生成唯一 HELP/TYPE 块 → tmp→mv
_backup_status_merge_write () {
  local f="$1" _rc="$2" _domain="$3" now="$4"
  local _legacy_ts=0 _legacy_fail=0
  local _redis_ts="" _redis_fail=0
  local _media_ts="" _media_fail=0
  local _verify_ts="" _verify_fail=0
  local _drill_ts="" _drill_fail=0
  local _val

  if [ -f "$f" ]; then
    _val=$(awk '$1=="backup_last_success_timestamp"{v=$2} END{print v+0}' "$f" 2>/dev/null || echo 0)
    case "$_val" in ''|*[!0-9]*) _val=0;; esac
    _legacy_ts="$_val"
    _val=$(awk '$1=="backup_failures_total"{v=$2} END{print v+0}' "$f" 2>/dev/null || echo 0)
    case "$_val" in ''|*[!0-9]*) _val=0;; esac
    _legacy_fail="$_val"
    # 分域既有值提取（空串=键不存在，禁补 0 契约：不存在就保持不存在）
    _val=$(awk '$1=="backup_redis_last_success_timestamp"{v=$2} END{print v}' "$f" 2>/dev/null || true)
    case "$_val" in ''|*[!0-9]*) _val="";; esac
    _redis_ts="$_val"
    _val=$(awk '$1=="backup_redis_failures_total"{v=$2} END{print v+0}' "$f" 2>/dev/null || echo 0)
    case "$_val" in ''|*[!0-9]*) _val=0;; esac
    _redis_fail="$_val"
    _val=$(awk '$1=="backup_media_last_success_timestamp"{v=$2} END{print v}' "$f" 2>/dev/null || true)
    case "$_val" in ''|*[!0-9]*) _val="";; esac
    _media_ts="$_val"
    _val=$(awk '$1=="backup_media_failures_total"{v=$2} END{print v+0}' "$f" 2>/dev/null || echo 0)
    case "$_val" in ''|*[!0-9]*) _val=0;; esac
    _media_fail="$_val"
    _val=$(awk '$1=="backup_verify_last_success_timestamp"{v=$2} END{print v}' "$f" 2>/dev/null || true)
    case "$_val" in ''|*[!0-9]*) _val="";; esac
    _verify_ts="$_val"
    _val=$(awk '$1=="backup_verify_failures_total"{v=$2} END{print v+0}' "$f" 2>/dev/null || echo 0)
    case "$_val" in ''|*[!0-9]*) _val=0;; esac
    _verify_fail="$_val"
    _val=$(awk '$1=="backup_drill_last_success_timestamp"{v=$2} END{print v}' "$f" 2>/dev/null || true)
    case "$_val" in ''|*[!0-9]*) _val="";; esac
    _drill_ts="$_val"
    _val=$(awk '$1=="backup_drill_failures_total"{v=$2} END{print v+0}' "$f" 2>/dev/null || echo 0)
    case "$_val" in ''|*[!0-9]*) _val=0;; esac
    _drill_fail="$_val"
  fi

  # 按域更新：成功→刷该域戳；失败→只累计该域 failures + 聚合 failures；未知域→仅聚合
  local _fail_inc=0
  if [ "$_rc" -ne 0 ]; then
    _fail_inc=1
    case "$_domain" in
      redis)  _redis_fail=$((_redis_fail + 1)) ;;
      media)  _media_fail=$((_media_fail + 1)) ;;
      verify) _verify_fail=$((_verify_fail + 1)) ;;
      drill)  _drill_fail=$((_drill_fail + 1)) ;;
    esac
  else
    case "$_domain" in
      pg)     _legacy_ts="$now" ;;
      redis)  _redis_ts="$now" ;;
      media)  _media_ts="$now" ;;
      verify) _verify_ts="$now" ;;
      drill)  _drill_ts="$now" ;;
    esac
  fi
  local _new_legacy_fail=$(( _legacy_fail + _fail_inc ))

  # 全量重生成：每指标唯一 HELP/TYPE 块；分域时间戳键仅在存在时输出（禁补 0）
  local tmp="${f%.prom}.prom.tmp.$$"
  {
    echo "# HELP backup_last_success_timestamp Last successful pg daily backup run (unix timestamp; BF-273: pg-domain exclusive)."
    echo "# TYPE backup_last_success_timestamp gauge"
    echo "backup_last_success_timestamp $_legacy_ts"
    echo "# HELP backup_failures_total Total failed backup runs across all domains (monotonic since volume creation)."
    echo "# TYPE backup_failures_total counter"
    echo "backup_failures_total $_new_legacy_fail"
    if [ -n "$_redis_ts" ]; then
      echo "# HELP backup_redis_last_success_timestamp Last successful redis RDB backup run (unix timestamp)."
      echo "# TYPE backup_redis_last_success_timestamp gauge"
      echo "backup_redis_last_success_timestamp $_redis_ts"
    fi
    echo "# HELP backup_redis_failures_total Total failed redis backup runs (monotonic since volume creation)."
    echo "# TYPE backup_redis_failures_total counter"
    echo "backup_redis_failures_total $_redis_fail"
    if [ -n "$_media_ts" ]; then
      echo "# HELP backup_media_last_success_timestamp Last successful media archive run (unix timestamp)."
      echo "# TYPE backup_media_last_success_timestamp gauge"
      echo "backup_media_last_success_timestamp $_media_ts"
    fi
    echo "# HELP backup_media_failures_total Total failed media backup runs (monotonic since volume creation)."
    echo "# TYPE backup_media_failures_total counter"
    echo "backup_media_failures_total $_media_fail"
    if [ -n "$_verify_ts" ]; then
      echo "# HELP backup_verify_last_success_timestamp Last successful weekly verify run (unix timestamp)."
      echo "# TYPE backup_verify_last_success_timestamp gauge"
      echo "backup_verify_last_success_timestamp $_verify_ts"
    fi
    echo "# HELP backup_verify_failures_total Total failed weekly verify runs (monotonic since volume creation)."
    echo "# TYPE backup_verify_failures_total counter"
    echo "backup_verify_failures_total $_verify_fail"
    if [ -n "$_drill_ts" ]; then
      echo "# HELP backup_drill_last_success_timestamp Last successful quarterly restore drill run (unix timestamp)."
      echo "# TYPE backup_drill_last_success_timestamp gauge"
      echo "backup_drill_last_success_timestamp $_drill_ts"
    fi
    echo "# HELP backup_drill_failures_total Total failed restore drill runs (monotonic since volume creation)."
    echo "# TYPE backup_drill_failures_total counter"
    echo "backup_drill_failures_total $_drill_fail"
  } > "$tmp" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
  chmod 644 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$f" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
  chmod 644 "$f" 2>/dev/null || true
  return 0
}

# --selftest：多域顺序/并发写键完整性自测（BF-273 契约 7）
_backup_status_selftest () {
  local _dir _f _rc_out=0
  _dir=$(mktemp -d "${TMPDIR:-/tmp}/backup_status_selftest.XXXXXX") || { echo "SELFTEST FAIL: mktemp" >&2; return 1; }
  _f="$_dir/backup_status.prom"
  export BACKUP_STATUS_DIR="$_dir"

  echo "== selftest: sequential multi-domain writes =="
  # 顺序写四域成功 + pg 成功 + 一次失败，断言键全集与计数
  BACKUP_DOMAIN=pg     backup_status_write 0
  BACKUP_DOMAIN=redis  backup_status_write 0
  BACKUP_DOMAIN=media  backup_status_write 0
  BACKUP_DOMAIN=verify backup_status_write 0
  BACKUP_DOMAIN=drill  backup_status_write 0
  BACKUP_DOMAIN=redis  backup_status_write 1   # 失败只累计 failures，不刷戳

  # 断言 1：legacy 双键存在且 pg 戳 > 0、聚合 failures == 1
  local _v
  _v=$(awk '$1=="backup_last_success_timestamp"{print $2}' "$_f")
  { [ -n "$_v" ] && [ "$_v" -gt 0 ]; } || { echo "SELFTEST FAIL: legacy ts missing/zero" >&2; _rc_out=1; }
  _v=$(awk '$1=="backup_failures_total"{print $2}' "$_f")
  [ "$_v" = "1" ] || { echo "SELFTEST FAIL: aggregate failures != 1 (got $_v)" >&2; _rc_out=1; }

  # 断言 2：四域时间戳键均存在且 > 0
  local _d
  for _d in redis media verify drill; do
    _v=$(awk -v k="backup_${_d}_last_success_timestamp" '$1==k{print $2}' "$_f")
    { [ -n "$_v" ] && [ "$_v" -gt 0 ]; } || { echo "SELFTEST FAIL: $_d ts missing/zero" >&2; _rc_out=1; }
  done

  # 断言 3：redis failures == 1，其余分域 failures == 0；失败不刷 redis 戳之外的键
  _v=$(awk '$1=="backup_redis_failures_total"{print $2}' "$_f")
  [ "$_v" = "1" ] || { echo "SELFTEST FAIL: redis failures != 1 (got $_v)" >&2; _rc_out=1; }
  for _d in media verify drill; do
    _v=$(awk -v k="backup_${_d}_failures_total" '$1==k{print $2}' "$_f")
    [ "$_v" = "0" ] || { echo "SELFTEST FAIL: $_d failures != 0 (got $_v)" >&2; _rc_out=1; }
  done

  # 断言 4：禁补 0 契约——新目录只写一个失败域，其余域时间戳键必须缺席（而非 0）
  local _dir2 _f2
  _dir2=$(mktemp -d "${TMPDIR:-/tmp}/backup_status_selftest2.XXXXXX") || { echo "SELFTEST FAIL: mktemp2" >&2; return 1; }
  _f2="$_dir2/backup_status.prom"
  BACKUP_STATUS_DIR="$_dir2" BACKUP_DOMAIN=drill backup_status_write 1
  for _d in redis media verify; do
    if awk -v k="backup_${_d}_last_success_timestamp" '$1==k{found=1} END{exit !found}' "$_f2"; then
      echo "SELFTEST FAIL: $_d ts key must be absent (no-zero-fill contract)" >&2; _rc_out=1
    fi
  done
  _v=$(awk '$1=="backup_drill_failures_total"{print $2}' "$_f2")
  [ "$_v" = "1" ] || { echo "SELFTEST FAIL: drill failures != 1 on failure-only write (got $_v)" >&2; _rc_out=1; }
  _v=$(awk '$1=="backup_last_success_timestamp"{print $2}' "$_f2")
  [ "$_v" = "0" ] || { echo "SELFTEST FAIL: legacy ts must stay 0 when no pg success (got $_v)" >&2; _rc_out=1; }

  # 断言 5：HELP/TYPE 唯一性——同一指标名不得出现重复帮助/类型行
  local _dup
  _dup=$(grep -c '^# TYPE backup_last_success_timestamp ' "$_f")
  [ "$_dup" = "1" ] || { echo "SELFTEST FAIL: duplicate TYPE block for legacy ts ($_dup)" >&2; _rc_out=1; }
  _dup=$(grep -c '^# TYPE backup_redis_failures_total ' "$_f")
  [ "$_dup" = "1" ] || { echo "SELFTEST FAIL: duplicate TYPE block for redis failures ($_dup)" >&2; _rc_out=1; }

  # 断言 6：并发写（仅 flock 在场时断言计数完整；降级模式只断言键全集不丢）
  if command -v flock >/dev/null 2>&1; then
    echo "== selftest: concurrent writes (flock present) =="
    local _dir3 _i
    _dir3=$(mktemp -d "${TMPDIR:-/tmp}/backup_status_selftest3.XXXXXX") || { echo "SELFTEST FAIL: mktemp3" >&2; return 1; }
    BACKUP_STATUS_DIR="$_dir3"
    for _i in 1 2 3 4 5 6 7 8; do
      BACKUP_DOMAIN=redis backup_status_write 1 &
    done
    wait
    local _f3="$_dir3/backup_status.prom"
    _v=$(awk '$1=="backup_failures_total"{print $2}' "$_f3" 2>/dev/null || echo 0)
    [ "$_v" = "8" ] || { echo "SELFTEST FAIL: concurrent aggregate failures != 8 (got $_v)" >&2; _rc_out=1; }
    _v=$(awk '$1=="backup_redis_failures_total"{print $2}' "$_f3" 2>/dev/null || echo 0)
    [ "$_v" = "8" ] || { echo "SELFTEST FAIL: concurrent redis failures != 8 (got $_v)" >&2; _rc_out=1; }
    # 键全集完整性（其他域键不被并发写丢失）
    for _d in media verify drill; do
      awk -v k="backup_${_d}_failures_total" '$1==k{found=1} END{exit !found}' "$_f3" \
        || { echo "SELFTEST FAIL: concurrent lost $_d failures key" >&2; _rc_out=1; }
    done
  else
    echo "== selftest: flock absent, degraded mode (key-set completeness only) =="
    local _dir4 _f4
    _dir4=$(mktemp -d "${TMPDIR:-/tmp}/backup_status_selftest4.XXXXXX") || { echo "SELFTEST FAIL: mktemp4" >&2; return 1; }
    BACKUP_STATUS_DIR="$_dir4"
    BACKUP_DOMAIN=redis backup_status_write 1
    BACKUP_DOMAIN=media backup_status_write 1
    BACKUP_STATUS_DIR="$_dir4" BACKUP_DOMAIN=verify backup_status_write 0
    _f4="$_dir4/backup_status.prom"
    for _d in redis media verify; do
      awk -v k="backup_${_d}_failures_total" '$1==k{found=1} END{exit !found}' "$_f4" \
        || { echo "SELFTEST FAIL: degraded lost $_d failures key" >&2; _rc_out=1; }
    done
    awk -v k="backup_verify_last_success_timestamp" '$1==k{found=1} END{exit !found}' "$_f4" \
      || { echo "SELFTEST FAIL: degraded lost verify ts key" >&2; _rc_out=1; }
  fi

  # 断言 7：未知域拒写时间戳、仅聚合 failures（白名单契约）
  local _dir5 _f5
  _dir5=$(mktemp -d "${TMPDIR:-/tmp}/backup_status_selftest5.XXXXXX") || { echo "SELFTEST FAIL: mktemp5" >&2; return 1; }
  _f5="$_dir5/backup_status.prom"
  BACKUP_STATUS_DIR="$_dir5" BACKUP_DOMAIN="../evil name" backup_status_write 1
  grep -q 'evil' "$_f5" && { echo "SELFTEST FAIL: illegal domain token leaked into metric file" >&2; _rc_out=1; }
  _v=$(awk '$1=="backup_failures_total"{print $2}' "$_f5" 2>/dev/null || echo 0)
  [ "$_v" = "1" ] || { echo "SELFTEST FAIL: unknown-domain failure not aggregated (got $_v)" >&2; _rc_out=1; }

  rm -rf "$_dir" "$_dir2" "${_dir3:-}" "${_dir4:-}" "${_dir5:-}" 2>/dev/null
  if [ "$_rc_out" -eq 0 ]; then
    echo "SELFTEST PASS: all assertions green"
  else
    echo "SELFTEST FAIL: see errors above" >&2
  fi
  return "$_rc_out"
}

if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
  if [ "${1:-}" = "--selftest" ]; then
    _backup_status_selftest
    exit $?
  fi
  echo "Usage: source $0; backup_status_write [exit_code] [domain]" >&2
  echo "       bash $0 --selftest" >&2
  exit 1
fi
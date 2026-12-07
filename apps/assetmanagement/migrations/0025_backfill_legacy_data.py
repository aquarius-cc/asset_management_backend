"""0025 遗留数据回填:recordcode / AssetType 树(parent+path+level) / paid_record 文本→JSON。

【背景】git 分叉合并后,0002~0019 区间数据迁移操作全部被剥空(Stripped):
- 完整链(A 支,0010_migrate 为其传递成员):0009 → 0010_migrate → 0011_remove_contract_total_quantity
  → 0012_update_contract_warranty_period_default → 0013 → 0014 → 0015 → 0016 → 0017 → 0018
  → 0019_merge;B 支:0010_remove_redundant_fields → 0011_assettype_recordcode… →
  0012_fill_recordcodes → 0019_merge。schema 由 0001_initial + 0020/0021 承接,但三类
  数据迁移永久丢失,由本迁移接管:
  1. recordcode 空值补齐(AssetType/Contract/Storage);
  2. AssetType parent_code(type_code) → parent(FK recordcode) 转换与 path/level 重建;
  3. Contract paid_record 文本格式 → JSON 格式转换(原实现位于 0010,已墓碑化)。

【纯度约束(F2/F4)】不依赖运行期模型:历史模型 + 硬编码前缀映射,顶层不导入
core.models / utils / services。
# exception_type 顶层导入依据(非「core.error_reporting 纯模块」表述):
# 1) 与 0010_migrate_paid_record_to_json.py:32 现行顶层导入一致,属既有先例;
# 2) app registry 在迁移图构建前已加载运行期模型/auth,故该导入为
#    “先于迁移的既有加载顺序”,非本次新增风险。
# 延迟导入仅针对 utils/services(两包 __init__ 急切导入服务/DRF),
# 避免迁移图构建期触发整条服务链。

【红线】不删 parent_code(0014_remove_assettype_parent_code 被剥空,字段仍在 schema)。
【幂等】recordcode 仅补空;parent 仅补 NULL;path/level 仅值变才写;paid_record 合法
JSON 跳过。第二遍执行零业务改动(测试断言值不变)。
【fail-closed】preflight 遇 parent_code 歧义(both_diff)或孤儿占比 >5% 时 raise,
部署中止,人工治理数据后重跑(操作 1 已写的 recordcode 幂等无害)。
"""

import json
import logging
import uuid
from decimal import Decimal
from typing import Any

from django.db import IntegrityError, migrations
from django.utils import timezone

from core.error_reporting import exception_type

logger = logging.getLogger(__name__)

# 与 models/asset_type.py:11 MAX_ASSET_TYPE_LEVEL 对齐;
# 迁移不导入运行期模型模块(F2/F4 纯度)。
_MAX_LEVEL = 5

# 前缀硬编码映射:与模型 RECORDCODE_PREFIX 一致(asset_type.py:29 / contract.py:18 /
# storage.py:18)。旧 0011 backfill 硬编码 REC- 前缀(已剥空);本方案改用模型前缀
# (既定偏离,已留痕)。
_RECORDCODE_PREFIXES = {"AssetType": "ASSETTYPE", "Contract": "CONTRACT", "Storage": "STORAGE"}

# 孤儿占比 HALT 阈值:>5% 部署中止;≤5% 记 warning 放行(orphan_skipped)
_ORPHAN_RATIO_LIMIT = 0.05

# recordcode 唯一约束冲突重试上限
_MAX_CODE_RETRIES = 3


def _generate_recordcode(prefix: str) -> str:
    """内联纯实现,与 core/models.py:28 逐字符一致(parity 测试锁定)。

    格式:{PREFIX}-YYYYMMDD-XXXXXXXX(8 位大写 hex)。运行期格式若变更,
    须同步本函数并保持 parity 测试绿。
    """
    return f"{prefix}-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"


def backfill_recordcodes(apps, schema_editor):
    """操作 1:补齐 recordcode 空值(全量含软删;仅补 NULL/'')。

    历史模型 .objects 为普通 Manager(Django state.py:896-921 对未标
    use_in_migrations 的默认 manager 做 shim,不过滤软删)→ 全量补。
    G6:不写 updated_at(.update() 本绕过 auto_now,回填非业务编辑)。
    IntegrityError 冲突重试 ≤3,仍失败记 error 留空(事后审计 SQL ② 兜底)。
    """
    # ROLLBACK_NOOP_REASON: 数据回填不可逆,反向保留写入值;恢复走备份。
    alias = schema_editor.connection.alias
    total_filled = 0
    for model_name, prefix in _RECORDCODE_PREFIXES.items():
        model = apps.get_model("assetmanagement", model_name)
        filled = 0
        # 仅补空值:NULL 与 '' 两趟(避免额外 Q 顶层导入,语义等价)
        for empty_filter in ({"recordcode__isnull": True}, {"recordcode": ""}):
            empty_pks = list(model.objects.using(alias).filter(**empty_filter).values_list("pk", flat=True))
            for pk in empty_pks:
                for _attempt in range(_MAX_CODE_RETRIES):
                    try:
                        model.objects.using(alias).filter(pk=pk).update(recordcode=_generate_recordcode(prefix))
                        filled += 1
                        total_filled += 1
                        break
                    except IntegrityError:
                        continue
                else:
                    logger.error(
                        "[0025] recordcode 重试%d次仍为空: model=%s pk=%s", _MAX_CODE_RETRIES, model_name, pk
                    )
        logger.info("[0025] recordcode 回填 %s: filled=%d", model_name, filled)
    logger.info("[0025] recordcode 回填完成: total=%d", total_filled)


def _classify_asset_type_parents(AssetType, alias):
    """共享父级分类(DR-1):preflight 与 backfill 同一判定,避免两套判定。

    【G1 口径】
    - by_type:仅非删且 type_code 非空(type_code 唯一约束只覆盖非删行,
      asset_type.py:70-74;全量构建会撞重复 type_code);
    - by_rc:全量含软删(recordcode 全局唯一);rc 命中软删行 → soft_parent_refs
      (FK to_field=recordcode 不看 is_deleted,指向软删父合法,不计孤儿)。
    - 歧义:by_type[pc] 与 by_rc[pc] 均命中且 pk 不同 → both_diff(preflight raise)。

    Returns:
        targets: {row_pk: 目标 recordcode 或 None} — 仅含 strip 后 parent_code 非空的非删行
        stats: {类别: 计数} both_same/type_only/rc_only/soft_parent_refs/orphan/both_diff
        ambiguous: 歧义明细文本列表(both_diff)
        total: 分母 = strip 后 parent_code 非空的非删行数(0 → 占比 0%,不除零)
    """
    rows_all = list(AssetType.objects.using(alias).all())
    by_type = {}
    by_rc = {}
    for row in rows_all:
        if row.recordcode:
            by_rc[row.recordcode] = row
        if not row.is_deleted and row.type_code:
            by_type[row.type_code] = row

    targets = {}
    stats = {"both_same": 0, "type_only": 0, "rc_only": 0, "soft_parent_refs": 0, "orphan": 0, "both_diff": 0}
    ambiguous = []
    total = 0
    for row in rows_all:
        if row.is_deleted or row.parent_code is None:
            continue
        parent_code = row.parent_code.strip()
        if not parent_code:
            continue
        total += 1
        type_hit = by_type.get(parent_code)
        rc_hit = by_rc.get(parent_code)
        if type_hit and rc_hit:
            if type_hit.pk != rc_hit.pk:
                stats["both_diff"] += 1
                ambiguous.append(f"parent_code={parent_code!r} 命中 type pk={type_hit.pk} 与 rc pk={rc_hit.pk}")
            else:
                stats["both_same"] += 1
                targets[row.pk] = type_hit.recordcode
        elif type_hit:
            if not type_hit.recordcode:
                # 防御:操作 1 重试耗尽留空 → 视同孤儿,不写 FK(避免 parent_id='' 违约)
                logger.warning("[0025] type 命中但目标 recordcode 为空: parent_code=%s", parent_code)
                stats["orphan"] += 1
                targets[row.pk] = None
            else:
                stats["type_only"] += 1
                targets[row.pk] = type_hit.recordcode
        elif rc_hit:
            targets[row.pk] = parent_code  # rc 命中:目标即 parent_code 本身
            if rc_hit.is_deleted:
                stats["soft_parent_refs"] += 1
            else:
                stats["rc_only"] += 1
        else:
            stats["orphan"] += 1
            targets[row.pk] = None
    return targets, stats, ambiguous, total


def preflight_asset_type_tree(apps, schema_editor):
    """操作 2:只读预检(fail-closed)— 歧义或孤儿占比 >5% raise,部署中止。

    不写任何数据;raise 时操作 1 的 recordcode 可能已写(幂等无害),修数据后重跑。
    【G1】孤儿占比分母 = strip 后 parent_code 非空的非删行数;0/0 → 0%(不除零)。
    """
    # ROLLBACK_NOOP_REASON: 本操作只读无写入,反向无语义。
    alias = schema_editor.connection.alias
    AssetType = apps.get_model("assetmanagement", "AssetType")
    _targets, stats, ambiguous, total = _classify_asset_type_parents(AssetType, alias)

    if ambiguous:
        preview = "; ".join(ambiguous[:5])
        raise RuntimeError(f"[0025] preflight HALT: parent_code 歧义 {len(ambiguous)} 条: {preview}")

    orphan_ratio = stats["orphan"] / total if total else 0.0
    if orphan_ratio > _ORPHAN_RATIO_LIMIT:
        raise RuntimeError(
            f"[0025] preflight HALT: 孤儿占比 {orphan_ratio:.2%}({stats['orphan']}/{total})"
            f" > {_ORPHAN_RATIO_LIMIT:.0%},人工治理数据后重跑"
        )
    if stats["orphan"]:
        logger.warning(
            "[0025] preflight: orphan_skipped=%d/%d,阈值内跳过 parent 写入", stats["orphan"], total
        )
    logger.info(
        "[0025] preflight 通过: total=%d both_same=%d type_only=%d rc_only=%d soft_parent_refs=%d orphan=%d",
        total, stats["both_same"], stats["type_only"], stats["rc_only"], stats["soft_parent_refs"], stats["orphan"],
    )


def _build_materialized_path(start_row, rc_index):
    """重建物化路径:根 /{type_code},后代逐段拼接(与运行期 _generate_path 同构)。

    【G2】截断口径(与 0002 原实现一致):parent_id 为 None → 自然根;父缺失 →
    该行成为根(其后代仍拼上祖先段);环 → start_row 视同根。三种截断均记 warning。
    """
    chain = []
    seen = set()
    node = start_row
    while True:
        if node.pk in seen:
            logger.warning("[0025] path 环,视同根: type_code=%s", start_row.type_code)
            return f"/{start_row.type_code}"
        seen.add(node.pk)
        chain.append(node)
        if node.parent_id is None:
            break
        parent = rc_index.get(node.parent_id)
        if parent is None:
            logger.warning("[0025] path 父缺失,视同根: type_code=%s parent_id=%s", node.type_code, node.parent_id)
            break
        node = parent
    path = ""
    for ancestor in reversed(chain):
        path += f"/{ancestor.type_code}"
    return path


def backfill_asset_type_tree(apps, schema_editor):
    """操作 3:AssetType 树回填 — parent(仅补 NULL)+ path 重建 + level 重算。

    【G1】parent 写入目标 = 分类结果 recordcode(软删父亦合法);已有值不覆盖
    (不一致记 warning)。【G2】path 索引全量构建(含软删,父为软删时后代仍保留
    祖先段);写入仅非删行。level = path 斜杠数 - 1(与运行期 _compute_level_path
    口径一致);>_MAX_LEVEL 记 warning 不阻断(深层遗留链人工复核,审计 ⑤b)。
    G6:不写 updated_at。不删 parent_code(根级红线)。
    两遍循环:先全量写 parent(内存同步,避免 path 重建时祖先后代序不确定),
    再重建 path/level。
    """
    # ROLLBACK_NOOP_REASON: 数据回填不可逆,反向保留写入值;恢复走备份。
    alias = schema_editor.connection.alias
    AssetType = apps.get_model("assetmanagement", "AssetType")
    targets, stats, _ambiguous, _total = _classify_asset_type_parents(AssetType, alias)

    # 写入面 = 非删行;path 索引 = 全量含软删(复用非删实例,避免双副本陈旧)
    active_rows = list(AssetType.objects.using(alias).filter(is_deleted=False))
    by_pk = {row.pk: row for row in active_rows}
    rc_index = {}
    for row in AssetType.objects.using(alias).all():
        if row.recordcode:
            rc_index[row.recordcode] = by_pk.get(row.pk, row)

    # 第 1 遍:parent 仅补 NULL(目标 recordcode;软删父亦合法)
    parent_filled = 0
    for row in active_rows:
        if row.pk not in targets:
            continue
        target = targets[row.pk]
        if target is None:
            continue  # 孤儿:不写
        if row.parent_id is None:
            AssetType.objects.using(alias).filter(pk=row.pk).update(parent_id=target)
            row.parent_id = target  # 内存同步,供第 2 遍 path 重建使用
            parent_filled += 1
        elif target and row.parent_id != target:
            logger.warning(
                "[0025] parent 已有值与 parent_code 不一致,不覆盖: type_code=%s parent_id=%s target=%s",
                row.type_code, row.parent_id, target,
            )

    # 第 2 遍:path/level 重建(仅值变才写)
    path_rewritten = level_rewritten = 0
    for row in active_rows:
        updates = {}
        new_path = _build_materialized_path(row, rc_index)
        if new_path != row.path:
            updates["path"] = new_path
            row.path = new_path
            path_rewritten += 1
        new_level = new_path.count("/") - 1
        if new_level > _MAX_LEVEL:
            logger.warning("[0025] level %d 超上限 %d(深层遗留链,人工复核): type_code=%s", new_level, _MAX_LEVEL, row.type_code)
        if new_level != row.level:
            updates["level"] = new_level
            row.level = new_level
            level_rewritten += 1
        if updates:
            AssetType.objects.using(alias).filter(pk=row.pk).update(**updates)

    logger.info(
        "[0025] AssetType 树回填完成: parent_filled=%d path_rewritten=%d level_rewritten=%d soft_parent_refs=%d orphan_skipped=%d",
        parent_filled, path_rewritten, level_rewritten, stats["soft_parent_refs"], stats["orphan"],
    )


def backfill_paid_records(apps, schema_editor):
    """操作 4:Contract paid_record 文本 → JSON(G4 有意全量含软删;G6 不写 updated_at)。

    【G5 双路分叉】本迁移 = approved + created_at=recorded_at(+08:00 ISO)
    (历史记录默认已审核,沿用 0010 原语义);运行期 _parse_paid_record 文本回退 =
    pending + created_at=now(新录入待审核)。同一文本行经两条路结果不同,系有意
    设计,双向测试锁定。
    【口径(与运行期独立,分写)】json.loads 成功(任意类型,含数组/标量/null)→
    intentional_skip 原样保留;文本解析 0 条 → warning + intentional_skip 原样保留。
    单行异常 → logger.error 只记 contract_code + 异常类型(MA-17,原文不落盘),
    error++,不中断整批。汇总日志:converted/intentional_skip/blank_skip/error
    (orphan_skipped 由 preflight 日志承载)。
    """
    # ROLLBACK_NOOP_REASON: 数据回填不可逆,反向保留写入值;恢复走备份。
    # 延迟导入(F4):utils/services 两包 __init__ 急切导入服务链/DRF,
    # 顶层导入会在迁移图构建期触发整条链。
    from apps.assetmanagement.services.payment_record import (
        build_payment_entry,
        calculate_amount_unpaid,
        sum_active_paid,
    )
    from utils.payment_record import parse_text_payment_records

    alias = schema_editor.connection.alias
    Contract = apps.get_model("assetmanagement", "Contract")
    converted = intentional_skip = blank_skip = error_count = 0

    rows = Contract.objects.using(alias).filter(paid_record__isnull=False).iterator(chunk_size=500)
    for contract in rows:
        try:
            raw = contract.paid_record
            if not raw.strip():
                blank_skip += 1
                continue
            try:
                json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                items = parse_text_payment_records(raw)
            else:
                intentional_skip += 1
                continue
            if not items:
                logger.warning("[0025] paid_record 文本解析 0 条,原样保留: contract_code=%s", contract.contract_code)
                intentional_skip += 1
                continue
            payments = [
                build_payment_entry(
                    item["amount"],
                    item["description"],
                    payment_date=item["date"],
                    created_at=item["recorded_at"],
                    status="approved",
                )
                for item in items
            ]
            amount_paid = sum_active_paid(payments)
            amount_unpaid = calculate_amount_unpaid(
                contract.contract_status, contract.settlemented_price, contract.contract_amount, amount_paid,
            )
            Contract.objects.using(alias).filter(pk=contract.pk).update(
                paid_record=json.dumps({"payments": payments}, ensure_ascii=False),
                amount_paid=amount_paid,
                amount_unpaid=amount_unpaid,
            )
            converted += 1
        except Exception as e:
            error_count += 1
            logger.error("[0025] 合同 %s 回填失败: %s", contract.contract_code, exception_type(e))

    logger.info(
        "[0025] paid_record 回填完成: converted=%d intentional_skip=%d blank_skip=%d error=%d",
        converted, intentional_skip, blank_skip, error_count,
    )


class Migration(migrations.Migration):
    """0025 遗留数据回填(接管 0002~0019 被剥空的三类数据迁移)。"""

    dependencies = [
        ("assetmanagement", "0024_add_lifecycle_model_ordering"),
    ]

    # 仅 RunPython、无 schema 操作;非事务执行,长回填不长期持锁,失败修数据后幂等重跑。
    atomic = False

    operations = [
        migrations.RunPython(backfill_recordcodes, migrations.RunPython.noop),
        migrations.RunPython(preflight_asset_type_tree, migrations.RunPython.noop),
        migrations.RunPython(backfill_asset_type_tree, migrations.RunPython.noop),
        migrations.RunPython(backfill_paid_records, migrations.RunPython.noop),
    ]

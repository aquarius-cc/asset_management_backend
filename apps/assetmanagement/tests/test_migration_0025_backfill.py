"""0025_backfill_legacy_data 单测 + 接线断言(不用 MigrationExecutor 范式)。

范式(锁定决策 7):MagicMock apps + 内存假 Manager(谓词感知 filter/all/iterator/
values_list/update,记录 update 调用)+ 假 schema_editor;不引入 MigrationExecutor。
真实链路行为由门禁兜底:空库全量 migrate + showmigrations + pytest 全量(Phase 5)。

覆盖:接线断言 / F2 parity(内联 recordcode 与 core.models 逐字符一致、_MAX_LEVEL
与模型常量一致)/ recordcode 只补空+前缀正确+冲突重试 / preflight 歧义 HALT+孤儿
占比边界(1/20=5% 过、1/19 raise)+软删父不计孤儿+空表不除零 / 树回填 parent 仅补
NULL+path 重建(软删父保留祖先段)+level 重算+幂等 / paid_record 文本→JSON 口径+
G4 软删全量+G6 不写 updated_at+G5 双路分叉对照。
"""

import importlib
import json
import logging
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import IntegrityError, migrations
from django.utils import timezone


_migration = importlib.import_module("apps.assetmanagement.migrations.0025_backfill_legacy_data")


# ============================ 假 ORM 基础设施(MA-17 文件共用导入) ============================


def _match(row, conds):
    """假谓词求值:支持 pk 等值、field 等值、field__isnull 三种形态(本测试面够用)。"""
    for key, expected in conds.items():
        if key == "pk":
            if row.pk != expected:
                return False
        elif key.endswith("__isnull"):
            field = key.removesuffix("__isnull")
            if (getattr(row, field) is None) != expected:
                return False
        else:
            if getattr(row, key) != expected:
                return False
    return True


class _FakeRow:
    """行替身:属性访问与历史模型实例同形(setattr 模拟 .update() 落值)。"""

    def __init__(self, pk, **fields):
        self.pk = pk
        for key, value in fields.items():
            setattr(self, key, value)


class _FakeQuerySet:
    def __init__(self, manager, conds):
        self._manager = manager
        self._conds = conds

    def _matched(self):
        return [row for row in self._manager.rows if _match(row, self._conds)]

    def __iter__(self):
        return iter(self._matched())

    def values_list(self, *fields, flat=False):
        field = fields[0]
        return [getattr(row, field) for row in self._matched()]

    def iterator(self, chunk_size=None):
        return iter(self._matched())

    def update(self, **values):
        return self._manager._do_update(self._conds, values)


class _FakeManager:
    """内存假 Manager:.using() 自返回;update 真实落值并记录调用;fail_times 注入冲突。"""

    def __init__(self, rows):
        self.rows = rows
        self.update_calls = []
        self.fail_times = 0

    def using(self, alias):
        return self

    def all(self):
        return list(self.rows)

    def filter(self, **conds):
        return _FakeQuerySet(self, conds)

    def _do_update(self, conds, values):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise IntegrityError("duplicate key value violates unique constraint")
        matched = [row for row in self.rows if _match(row, conds)]
        for row in matched:
            for key, value in values.items():
                setattr(row, key, value)
        self.update_calls.append((conds, values))
        return len(matched)


def _make_apps(stores):
    """假 apps:get_model 按模型名返回绑定假 Manager 的 mock。"""

    def _get_model(app_label, model_name):
        model = MagicMock()
        model.objects = stores[model_name]
        return model

    apps_mock = MagicMock()
    apps_mock.get_model.side_effect = _get_model
    return apps_mock


def _make_schema_editor(alias="default"):
    editor = MagicMock()
    editor.connection.alias = alias
    return editor


def _asset_type_row(pk, type_code, recordcode, parent_code=None, is_deleted=False, parent_id=None, path="", level=0):
    return _FakeRow(
        pk,
        type_code=type_code,
        recordcode=recordcode,
        parent_code=parent_code,
        is_deleted=is_deleted,
        parent_id=parent_id,
        path=path,
        level=level,
    )


def _contract_row(pk, code, paid_record, status="purchasing", amount=None, settled=None):
    return _FakeRow(
        pk,
        contract_code=code,
        paid_record=paid_record,
        contract_status=status,
        settlemented_price=settled,
        contract_amount=amount,
    )


# ============================ 接线断言 + F2 parity ============================


class TestMigrationWiring:
    """接线断言:四 RunPython 全接入、无夹带 schema 操作、反向 noop 有理由注释"""

    def test_operations_wire_all_backfills(self):
        runs = [op for op in _migration.Migration.operations if isinstance(op, migrations.RunPython)]
        assert len(runs) == 4
        assert {op.code for op in runs} == {
            _migration.backfill_recordcodes,
            _migration.preflight_asset_type_tree,
            _migration.backfill_asset_type_tree,
            _migration.backfill_paid_records,
        }
        assert len(_migration.Migration.operations) == 4  # 防夹带 schema 操作

    def test_dependencies_and_atomic(self):
        assert _migration.Migration.dependencies == [("assetmanagement", "0024_add_lifecycle_model_ordering")]
        assert _migration.Migration.atomic is False

    def test_all_reverses_are_noop_with_reason_comments(self):
        for op in _migration.Migration.operations:
            assert op.reverse_code is migrations.RunPython.noop
        # CI 步骤④(BF-005)门禁口径:RunPython.noop 必须与 ROLLBACK_NOOP_REASON 注释共存
        source = Path(_migration.__file__).read_text(encoding="utf-8")
        assert source.count("ROLLBACK_NOOP_REASON:") >= 4


class TestPurityParity:
    """F2:内联 recordcode 生成器与 core.models 逐字符一致;_MAX_LEVEL 与模型常量一致"""

    def test_generate_recordcode_parity_with_core_models(self):
        from core.models import generate_recordcode_with_prefix

        fixed = datetime(2026, 5, 4, 8, 30, tzinfo=timezone.UTC)
        fake_uuid = SimpleNamespace(hex="0123456789abcdef0123456789abcdef")
        with patch("django.utils.timezone.now", return_value=fixed), patch("uuid.uuid4", return_value=fake_uuid):
            assert _migration._generate_recordcode("ASSETTYPE") == generate_recordcode_with_prefix("ASSETTYPE")
            # 格式字面量双保险:漂移任一侧都会红
            assert _migration._generate_recordcode("CONTRACT") == "CONTRACT-20260504-01234567"

    def test_max_level_parity_with_models(self):
        from apps.assetmanagement.models.asset_type import MAX_ASSET_TYPE_LEVEL

        assert _migration._MAX_LEVEL == MAX_ASSET_TYPE_LEVEL


# ============================ 操作 1:backfill_recordcodes ============================


class TestBackfillRecordcodes:
    def _stores(self):
        return {
            "AssetType": _FakeManager(
                [
                    _FakeRow(pk=1, recordcode=None),
                    _FakeRow(pk=2, recordcode=""),
                    _FakeRow(pk=3, recordcode="ASSETTYPE-20260101-AAAAAAAA"),
                ]
            ),
            "Contract": _FakeManager([_FakeRow(pk=10, recordcode=None)]),
            "Storage": _FakeManager([]),
        }

    def test_only_fills_empty_with_correct_prefix(self):
        stores = self._stores()
        _migration.backfill_recordcodes(_make_apps(stores), _make_schema_editor())
        assert re.match(r"^ASSETTYPE-\d{8}-[0-9A-F]{8}$", stores["AssetType"].rows[0].recordcode)
        assert re.match(r"^ASSETTYPE-\d{8}-[0-9A-F]{8}$", stores["AssetType"].rows[1].recordcode)
        assert stores["AssetType"].rows[2].recordcode == "ASSETTYPE-20260101-AAAAAAAA"  # 已有值不动
        assert re.match(r"^CONTRACT-\d{8}-[0-9A-F]{8}$", stores["Contract"].rows[0].recordcode)
        # G6:回填不写 updated_at
        for manager in stores.values():
            for _conds, values in manager.update_calls:
                assert "updated_at" not in values

    def test_empty_tables_early_return(self):
        stores = {name: _FakeManager([]) for name in ("AssetType", "Contract", "Storage")}
        _migration.backfill_recordcodes(_make_apps(stores), _make_schema_editor())  # 不抛、不写
        assert all(len(manager.update_calls) == 0 for manager in stores.values())

    def test_idempotent_second_run_zero_updates(self):
        stores = self._stores()
        _migration.backfill_recordcodes(_make_apps(stores), _make_schema_editor())
        for manager in stores.values():
            manager.update_calls.clear()
        _migration.backfill_recordcodes(_make_apps(stores), _make_schema_editor())
        assert all(len(manager.update_calls) == 0 for manager in stores.values())

    def test_integrity_error_retry_then_success(self):
        stores = self._stores()
        stores["AssetType"].fail_times = 2  # 前两次 update 抛冲突,第三次成功
        _migration.backfill_recordcodes(_make_apps(stores), _make_schema_editor())
        assert re.match(r"^ASSETTYPE-\d{8}-[0-9A-F]{8}$", stores["AssetType"].rows[0].recordcode)

    def test_integrity_error_exhausted_leaves_empty_and_logs_error(self, caplog):
        stores = self._stores()
        stores["AssetType"].fail_times = 99  # 全部冲突 → 每 pk 重试 3 次后留空
        stores["Contract"].fail_times = 99
        with caplog.at_level(logging.ERROR):
            _migration.backfill_recordcodes(_make_apps(stores), _make_schema_editor())
        assert stores["AssetType"].rows[0].recordcode is None
        assert stores["AssetType"].rows[1].recordcode == ""  # 第二趟同样耗尽重试,原值保留
        assert stores["Contract"].rows[0].recordcode is None
        error_messages = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(error_messages) == 3  # AssetType×2 + Contract×1
        assert all("recordcode 重试" in message for message in error_messages)


# ============================ 操作 2:preflight_asset_type_tree ============================


class TestPreflightAssetTypeTree:
    def test_clean_data_passes_and_is_read_only(self):
        rows = [
            _asset_type_row(1, "ROOT", "RC-ROOT"),
            _asset_type_row(2, "CHILD", "RC-CHILD", parent_code="ROOT"),
        ]
        stores = {"AssetType": _FakeManager(rows)}
        _migration.preflight_asset_type_tree(_make_apps(stores), _make_schema_editor())  # 不 raise
        assert len(stores["AssetType"].update_calls) == 0  # 只读

    def test_both_diff_ambiguity_halts(self):
        # parent_code="P" 同时命中 by_type(pk=2,type_code="P")与 by_rc(pk=3,recordcode="P")→ 歧义 HALT
        rows = [
            _asset_type_row(1, "X", "RC-X", parent_code="P"),
            _asset_type_row(2, "P", "RC-A"),
            _asset_type_row(3, "Z", "P"),
        ]
        stores = {"AssetType": _FakeManager(rows)}
        with pytest.raises(RuntimeError, match="歧义"):
            _migration.preflight_asset_type_tree(_make_apps(stores), _make_schema_editor())

    def test_orphan_ratio_boundary(self):
        def build(n_resolvable):
            rows = [_asset_type_row(0, "T", "RC-T")]
            for i in range(1, n_resolvable + 1):
                rows.append(_asset_type_row(i, f"C{i}", f"RC-C{i}", parent_code="T"))
            rows.append(_asset_type_row(99, "ORPH", "RC-O", parent_code="NOPE-MISSING"))
            return rows

        # 19 可解析 + 1 孤儿 = 分母 20 → 5.00% → 通过(非 >5%)
        _migration.preflight_asset_type_tree(_make_apps({"AssetType": _FakeManager(build(19))}), _make_schema_editor())
        # 18 可解析 + 1 孤儿 = 分母 19 → 5.26% → raise
        with pytest.raises(RuntimeError, match="孤儿占比"):
            _migration.preflight_asset_type_tree(
                _make_apps({"AssetType": _FakeManager(build(18))}), _make_schema_editor()
            )

    def test_soft_deleted_parent_counts_as_soft_refs_not_orphan(self, caplog):
        # G1:parent_code 命中软删行 recordcode → soft_parent_refs(FK 合法),不计孤儿
        rows = [
            _asset_type_row(1, "OLD", "RC-OLD", is_deleted=True),
            _asset_type_row(2, "NEW", "RC-NEW", parent_code="RC-OLD"),
        ]
        stores = {"AssetType": _FakeManager(rows)}
        with caplog.at_level(logging.INFO):
            _migration.preflight_asset_type_tree(_make_apps(stores), _make_schema_editor())
        assert any("soft_parent_refs=1" in r.getMessage() for r in caplog.records)
        assert any("orphan=0" in r.getMessage() for r in caplog.records)

    def test_empty_table_no_zero_division(self):
        stores = {"AssetType": _FakeManager([])}
        _migration.preflight_asset_type_tree(_make_apps(stores), _make_schema_editor())  # 0/0 → 0%


# ============================ 操作 3:backfill_asset_type_tree ============================


class TestBackfillAssetTypeTree:
    def test_empty_table_early_return(self):
        stores = {"AssetType": _FakeManager([])}
        _migration.backfill_asset_type_tree(_make_apps(stores), _make_schema_editor())  # 不抛、不写
        assert stores["AssetType"].update_calls == []

    def test_parent_only_fills_null_and_warns_on_conflict(self, caplog):
        rows = [
            _asset_type_row(1, "ROOT", "RC-ROOT"),
            _asset_type_row(2, "CHILD", "RC-CHILD", parent_code="ROOT"),  # parent NULL → 补
            _asset_type_row(3, "KEPT", "RC-KEPT", parent_code="ROOT", parent_id="RC-ROOT"),  # 已有值且一致 → 不写
            _asset_type_row(
                4, "CONFLICT", "RC-C4", parent_code="ROOT", parent_id="RC-OTHER"
            ),  # 已有值不一致 → warning 不覆盖
        ]
        stores = {"AssetType": _FakeManager(rows)}
        with caplog.at_level(logging.WARNING):
            _migration.backfill_asset_type_tree(_make_apps(stores), _make_schema_editor())
        assert rows[1].parent_id == "RC-ROOT"  # 仅补 NULL
        assert rows[3].parent_id == "RC-OTHER"  # 不覆盖已有值
        assert any("不覆盖" in r.getMessage() for r in caplog.records)

    def test_path_level_rebuild_and_idempotent(self):
        rows = [
            _asset_type_row(1, "ROOT", "RC-ROOT"),
            _asset_type_row(2, "CHILD", "RC-CHILD", parent_code="ROOT"),
            _asset_type_row(3, "GRAND", "RC-G", parent_code="CHILD"),
        ]
        stores = {"AssetType": _FakeManager(rows)}
        _migration.backfill_asset_type_tree(_make_apps(stores), _make_schema_editor())
        assert (rows[0].path, rows[0].level) == ("/ROOT", 0)
        assert (rows[1].path, rows[1].level) == ("/ROOT/CHILD", 1)
        assert (rows[2].path, rows[2].level) == ("/ROOT/CHILD/GRAND", 2)
        # 幂等:第二遍零 update
        manager = stores["AssetType"]
        manager.update_calls.clear()
        _migration.backfill_asset_type_tree(_make_apps(stores), _make_schema_editor())
        assert manager.update_calls == []

    def test_soft_deleted_parent_keeps_ancestor_segment(self):
        # G2:父为软删 → 后代 path 仍保留祖先段;软删行自身不写;level 与 path 段数一致
        rows = [
            _asset_type_row(1, "OLD", "RC-OLD", is_deleted=True),
            _asset_type_row(2, "NEW", "RC-NEW", parent_code="RC-OLD"),
            _asset_type_row(3, "DEEP", "RC-D", parent_code="NEW"),
        ]
        stores = {"AssetType": _FakeManager(rows)}
        _migration.backfill_asset_type_tree(_make_apps(stores), _make_schema_editor())
        assert rows[0].path == ""  # 软删行不写
        assert rows[1].parent_id == "RC-OLD"  # 软删父亦合法写入
        assert (rows[1].path, rows[1].level) == ("/OLD/NEW", 1)
        assert (rows[2].path, rows[2].level) == ("/OLD/NEW/DEEP", 2)

    def test_orphan_and_cycle_warning(self, caplog):
        # 孤儿:不写 parent、path 视同根;环:视同根;parent_id 悬空:视同根(三种均 warning)
        # (单测直接调操作 3,绕过 preflight 阈值)
        rows = [
            _asset_type_row(1, "ORPH", "RC-O", parent_code="NOPE"),
            _asset_type_row(2, "CYA", "RC-A", parent_code="RC-B"),
            _asset_type_row(3, "CYB", "RC-B", parent_code="RC-A"),
            _asset_type_row(4, "GHOST", "RC-G", parent_id="RC-GHOST"),  # parent_code 空但 parent_id 悬空 → path 父缺失
        ]
        stores = {"AssetType": _FakeManager(rows)}
        with caplog.at_level(logging.WARNING):
            _migration.backfill_asset_type_tree(_make_apps(stores), _make_schema_editor())
        assert rows[0].parent_id is None and rows[0].path == "/ORPH"
        assert rows[1].path == "/CYA"
        assert rows[2].path == "/CYB"
        assert rows[3].path == "/GHOST"
        assert any("环" in r.getMessage() for r in caplog.records)
        assert any("父缺失" in r.getMessage() for r in caplog.records)

    def test_level_exceeding_max_warns_but_writes(self, caplog):
        # 深层遗留链:> _MAX_LEVEL 记 warning 不阻断(审计 ⑤b 人工复核)
        rows = [
            _asset_type_row(0, "L0", "RC-L0"),
            _asset_type_row(1, "L1", "RC-L1", parent_code="L0"),
            _asset_type_row(2, "L2", "RC-L2", parent_code="L1"),
            _asset_type_row(3, "L3", "RC-L3", parent_code="L2"),
            _asset_type_row(4, "L4", "RC-L4", parent_code="L3"),
            _asset_type_row(5, "L5", "RC-L5", parent_code="L4"),
            _asset_type_row(6, "L6", "RC-L6", parent_code="L5"),  # level 6 > 5
        ]
        stores = {"AssetType": _FakeManager(rows)}
        with caplog.at_level(logging.WARNING):
            _migration.backfill_asset_type_tree(_make_apps(stores), _make_schema_editor())
        assert rows[6].level == 6
        assert any("超上限" in r.getMessage() for r in caplog.records)


# ============================ 操作 4:backfill_paid_records ============================


_TEXT = "2024-01-15 10:00:00: 付款 10000 元 - 首付款"


class TestBackfillPaidRecords:
    def test_text_converted_to_approved_json_with_amounts(self):
        rows = [_contract_row(1, "C1", _TEXT, amount=Decimal("20000.00"))]
        stores = {"Contract": _FakeManager(rows)}
        _migration.backfill_paid_records(_make_apps(stores), _make_schema_editor())
        entry = json.loads(rows[0].paid_record)["payments"][0]
        assert entry["status"] == "approved"  # G5:0025 = approved
        assert entry["created_at"] == "2024-01-15T10:00:00+08:00"  # G5:recorded_at 保真
        assert entry["date"] == "2024-01-15"
        assert entry["amount"] == "10000.00"
        assert entry["description"] == "首付款"
        assert rows[0].amount_paid == Decimal("10000.00")
        assert rows[0].amount_unpaid == Decimal("10000.00")  # 20000 - 10000
        assert not hasattr(rows[0], "updated_at")  # G6:不写 updated_at
        # 幂等:第二遍合法 JSON → intentional_skip,零 update
        stores["Contract"].update_calls.clear()
        _migration.backfill_paid_records(_make_apps(stores), _make_schema_editor())
        assert stores["Contract"].update_calls == []

    def test_settlement_state_uses_settled_price(self):
        rows = [
            _contract_row(
                1, "C1", _TEXT, status="settlement_done", settled=Decimal("80000.00"), amount=Decimal("20000.00")
            )
        ]
        stores = {"Contract": _FakeManager(rows)}
        _migration.backfill_paid_records(_make_apps(stores), _make_schema_editor())
        assert rows[0].amount_unpaid == Decimal("70000.00")  # 80000 - 10000

    def test_legal_json_forms_skipped_verbatim(self, caplog):
        # json.loads 成功的任意类型(对象/数组/标量/null)→ intentional_skip 原样保留
        cases = [
            (1, "C-obj", '{"payments": []}'),
            (2, "C-arr", "[1, 2]"),
            (3, "C-scalar", "5"),
            (4, "C-null", "null"),
        ]
        rows = [_contract_row(pk, code, raw) for pk, code, raw in cases]
        originals = {pk: raw for pk, _code, raw in cases}
        stores = {"Contract": _FakeManager(rows)}
        with caplog.at_level(logging.INFO):
            _migration.backfill_paid_records(_make_apps(stores), _make_schema_editor())
        assert stores["Contract"].update_calls == []
        assert {row.pk: row.paid_record for row in rows} == originals  # 原样保留
        assert any("intentional_skip=4" in r.getMessage() for r in caplog.records)

    def test_blank_and_unmatched_text_preserved(self, caplog):
        rows = [
            _contract_row(1, "C-blank", "   \n "),
            _contract_row(2, "C-unmatched", "无付款信息文本"),
        ]
        stores = {"Contract": _FakeManager(rows)}
        with caplog.at_level(logging.INFO):
            _migration.backfill_paid_records(_make_apps(stores), _make_schema_editor())
        assert stores["Contract"].update_calls == []
        assert rows[0].paid_record == "   \n " and rows[1].paid_record == "无付款信息文本"
        assert any("blank_skip=1" in r.getMessage() for r in caplog.records)
        assert any("intentional_skip=1" in r.getMessage() for r in caplog.records)

    def test_soft_deleted_contract_converted_too(self):
        # G4:有意全量含软删(历史 Manager 不过滤软删),与审计 SQL ① 口径一致
        rows = [
            _FakeRow(
                1,
                contract_code="C-del",
                paid_record=_TEXT,
                contract_status="purchasing",
                settlemented_price=None,
                contract_amount=None,
                is_deleted=True,
            )
        ]
        stores = {"Contract": _FakeManager(rows)}
        _migration.backfill_paid_records(_make_apps(stores), _make_schema_editor())
        assert len(stores["Contract"].update_calls) == 1
        assert json.loads(rows[0].paid_record)["payments"][0]["status"] == "approved"

    def test_single_row_error_does_not_abort_batch(self, caplog):
        # 单行异常 → error++ 不中断;其余行照常转换
        class _Boom(_FakeRow):
            """settlemented_price 访问即抛 RuntimeError(模拟单行异常)。"""

            @property
            def settlemented_price(self):
                raise RuntimeError("boom")

        rows = [
            _contract_row(1, "C1", _TEXT),
            _Boom(2, contract_code="C-FAIL", paid_record=_TEXT, contract_status="purchasing", contract_amount=None),
            _contract_row(3, "C3", _TEXT),
        ]
        stores = {"Contract": _FakeManager(rows)}
        with caplog.at_level(logging.INFO):  # 汇总日志为 INFO,ERROR 断言同窗口兼容
            _migration.backfill_paid_records(_make_apps(stores), _make_schema_editor())
        assert json.loads(rows[0].paid_record)["payments"][0]["status"] == "approved"
        assert json.loads(rows[2].paid_record)["payments"][0]["status"] == "approved"
        assert any("C-FAIL" in r.getMessage() and "RuntimeError" in r.getMessage() for r in caplog.records)
        assert any("converted=2" in r.getMessage() for r in caplog.records)
        assert any("error=1" in r.getMessage() for r in caplog.records)


# ============================ G5 双路分叉对照 ============================


class TestG5DualPathDivergence:
    def test_same_text_runtime_pending_now_vs_migration_approved_recorded_at(self):
        from apps.assetmanagement.services.contract_service import _parse_paid_record

        text = "2024-01-15 10:00:00: 付款 100 元 - 测试"
        # 运行期回退 = pending + created_at=now(新录入待审核)
        runtime_entry = _parse_paid_record(text)["payments"][0]
        assert runtime_entry["status"] == "pending"
        assert runtime_entry["created_at"] != "2024-01-15T10:00:00+08:00"
        # 0025 回填 = approved + created_at=recorded_at(历史记录默认已审核)
        stores = {"Contract": _FakeManager([_contract_row(1, "C1", text)])}
        _migration.backfill_paid_records(_make_apps(stores), _make_schema_editor())
        migration_entry = json.loads(stores["Contract"].rows[0].paid_record)["payments"][0]
        assert migration_entry["status"] == "approved"
        assert migration_entry["created_at"] == "2024-01-15T10:00:00+08:00"

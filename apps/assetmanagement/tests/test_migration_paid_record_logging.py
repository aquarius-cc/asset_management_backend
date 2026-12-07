"""【MA-17】0025 数据迁移吞错路径 logger 回归(承接原 0010 版目的)。

直接调用 backfill_paid_records(apps, schema_editor),apps 以 MagicMock +
内存假 Manager 伪造(假件与 test_migration_0025_backfill 共用导入):
- 构造一条特定属性访问抛错的行 → 断言 logger.error 只记 contract_code +
  异常类型名(OC-3:str(exc)/traceback/原文不落盘),error 计数 +1 且不中断批次
- 构造已 JSON 化/空白/不匹配行 → 断言 error 计数不误增、汇总日志计数准确

原 0010 版回归点(print 吞错改 logger)随墓碑化转移至 0025 操作 4 承接。
"""

import importlib
import json
import logging

from apps.assetmanagement.tests.test_migration_0025_backfill import (
    _contract_row,
    _make_apps,
    _make_schema_editor,
)


_migration = importlib.import_module("apps.assetmanagement.migrations.0025_backfill_legacy_data")
backfill_paid_records = _migration.backfill_paid_records
MODULE = _migration.__name__


class _BoomRow:
    """settlemented_price 访问抛 RuntimeError 的行替身;原文带敏感标记供「原文不落盘」断言。"""

    def __init__(self, pk, code):
        self.pk = pk
        self.contract_code = code
        self.paid_record = "2024-01-15 10:00:00: 付款 99999 元 - SECRET-MARKER"
        self.contract_status = "purchasing"
        self.contract_amount = None
        self.amount_paid = None
        self.amount_unpaid = None

    @property
    def settlemented_price(self):
        raise RuntimeError("boom-secret-detail")


def _make_mock_apps(rows):
    """构造假 apps:get_model 一律返回绑定 Contract 假 Manager(承接原 0010 版命名)。"""
    from apps.assetmanagement.tests.test_migration_0025_backfill import _FakeManager

    manager = _FakeManager(list(rows))
    return manager, _make_apps({"Contract": manager}), _make_schema_editor()


class TestBackfillPaidRecordsLogging:
    """吞错路径日志回归(OC-3 日志安全口径)"""

    def test_error_logged_with_type_only_not_raw_text(self, caplog):
        boom = _BoomRow(2, "C-FAIL")
        ok_row = _contract_row(1, "C-OK", "2024-01-15 10:00:00: 付款 100 元")
        manager, apps_mock, editor = _make_mock_apps([boom, ok_row])
        with caplog.at_level(logging.ERROR, logger=MODULE):
            backfill_paid_records(apps_mock, editor)
        error_messages = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(error_messages) == 1
        # 只记 contract_code + 异常类型名(OC-3 口径)
        assert "C-FAIL" in error_messages[0]
        assert "RuntimeError" in error_messages[0]
        # 原文/异常详情不落盘
        assert not any("SECRET-MARKER" in m for m in error_messages)
        assert not any("99999" in m for m in error_messages)
        assert not any("boom-secret-detail" in m for m in error_messages)
        # 单行异常不中断批次:其余行照常落库
        assert len(manager.update_calls) == 1

    def test_skip_paths_do_not_count_error(self, caplog):
        rows = [
            _contract_row(1, "C-JSON", json.dumps({"payments": [], "total_paid": 0})),
            _contract_row(2, "C-BLANK", "   "),
            _contract_row(3, "C-UNMATCHED", "无付款信息文本"),
        ]
        manager, apps_mock, editor = _make_mock_apps(rows)
        with caplog.at_level(logging.INFO, logger=MODULE):
            backfill_paid_records(apps_mock, editor)
        assert manager.update_calls == []
        assert not any(r.levelname == "ERROR" for r in caplog.records)
        summary = [r.getMessage() for r in caplog.records if "回填完成" in r.getMessage()]
        assert summary and "converted=0 intentional_skip=2 blank_skip=1 error=0" in summary[0]

    def test_mixed_batch_summary_counts(self, caplog):
        rows = [
            _contract_row(1, "C1", "2024-01-15 10:00:00: 付款 100 元"),
            _contract_row(2, "C2", json.dumps({"payments": []})),
            _contract_row(3, "C3", "  "),
            _BoomRow(4, "C-FAIL"),
        ]
        manager, apps_mock, editor = _make_mock_apps(rows)
        with caplog.at_level(logging.INFO, logger=MODULE):
            backfill_paid_records(apps_mock, editor)
        summary = [r.getMessage() for r in caplog.records if "回填完成" in r.getMessage()]
        assert summary and "converted=1 intentional_skip=1 blank_skip=1 error=1" in summary[0]
        assert len(manager.update_calls) == 1  # 仅 C1 落库

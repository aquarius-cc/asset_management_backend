"""0027_asset_entry_person_snapshots backfill 单测 + 接线断言（独立假基建，不复用 0025）。

范式：轻量假 Manager/QuerySet（all/only/iterator/bulk_update）+ 假 apps.get_model；
不引入 MigrationExecutor、不触真实 DB。真实链路由门禁兜底：空库全量 migrate +
makemigrations --check 零漂移 + pytest 全量。

覆盖：operations 结构（恰 2×AddField + 1×RunPython，无破坏性操作）/ dependencies
锚定 0026 / backfill 按当前入库人 FK 派生 2 列 / 幂等（仅填快照为空行、二遍零更新）/
空 FK 或员工缺失行跳过。
"""

import importlib
from types import SimpleNamespace

from django.db import migrations


_migration = importlib.import_module("apps.assetmanagement.migrations.0027_asset_entry_person_snapshots")


# ============================ 假 ORM 基础设施（独立，不复用 0025） ============================


class _FakeQuerySet:
    """假 QuerySet：only() 空操作返 self；__iter__/iterator() 均产出行（本测试面够用）。"""

    def __init__(self, rows):
        self._rows = rows

    def only(self, *fields):
        return self  # 空操作，返 self

    def __iter__(self):
        return iter(self._rows)

    def iterator(self, chunk_size=None):
        return iter(self._rows)


class _FakeManager:
    """假 Manager：all() 返 _FakeQuerySet；bulk_update 仅记录调用（Manager 级，对齐 0026 真实调用面）。"""

    def __init__(self, rows):
        self.rows = rows
        self.bulk_update_calls = []

    def all(self):
        return _FakeQuerySet(self.rows)

    def bulk_update(self, objs, fields):
        self.bulk_update_calls.append((list(objs), list(fields)))
        return len(objs)


def _make_apps(asset_rows, employee_rows):
    """假 apps：get_model 返绑定行集假模型，.objects 为同一 _FakeManager 实例（可重复取用）。"""
    asset_model = SimpleNamespace(objects=_FakeManager(asset_rows))
    employee_model = SimpleNamespace(objects=_FakeManager(employee_rows))

    def _get_model(app_label, model_name):
        if (app_label, model_name) == ("assetmanagement", "Asset"):
            return asset_model
        if (app_label, model_name) == ("usermanagement", "Employee"):
            return employee_model
        raise AssertionError(f"unexpected get_model({app_label!r}, {model_name!r})")

    return SimpleNamespace(get_model=_get_model)


def _make_asset(fk_id, name_snap=None, jobcode_snap=None):
    return SimpleNamespace(
        asset_entry_person_recordcode_id=fk_id,
        asset_entry_person_name_snapshot=name_snap,
        asset_entry_person_jobcode_snapshot=jobcode_snap,
    )


def _make_employee(recordcode, name, jobcode):
    return SimpleNamespace(recordcode=recordcode, employee_name=name, employee_jobcode=jobcode)


# ============================ 接线断言 ============================


class TestMigration0027Structure:
    """0027 迁移结构接线（dependencies / operations）。"""

    def test_dependencies_anchored_to_0026(self):
        assert _migration.Migration.dependencies == [("assetmanagement", "0026_asset_employee_snapshots")]

    def test_operations_exactly_two_addfield_plus_runpython(self):
        ops = _migration.Migration.operations
        assert len(ops) == 3
        assert all(isinstance(op, migrations.AddField) for op in ops[:2])
        assert isinstance(ops[2], migrations.RunPython)
        assert ops[0].name == "asset_entry_person_name_snapshot"
        assert ops[1].name == "asset_entry_person_jobcode_snapshot"

    def test_operations_only_addfield_and_runpython_no_destructive(self):
        """白名单断言：无 RemoveField / RenameField / RemoveIndex（排除任何破坏性操作）。"""
        allowed = (migrations.AddField, migrations.RunPython)
        for op in _migration.Migration.operations:
            assert isinstance(op, allowed), f"unexpected destructive operation: {type(op).__name__}"


# ============================ backfill 行为 ============================


class TestBackfill0027:
    """backfill 派生入库人 2 列快照（独立假基建，不触真实 DB）。"""

    def test_backfill_derives_two_columns_from_current_fk(self):
        employees = [_make_employee("EP-001", "入库人甲", "EP-J1")]
        assets = [_make_asset("EP-001")]
        apps = _make_apps(assets, employees)

        _migration.backfill(apps, None)

        assert assets[0].asset_entry_person_name_snapshot == "入库人甲"
        assert assets[0].asset_entry_person_jobcode_snapshot == "EP-J1"
        mgr = apps.get_model("assetmanagement", "Asset").objects
        assert len(mgr.bulk_update_calls) == 1
        objs, fields = mgr.bulk_update_calls[0]
        assert objs == [assets[0]]
        assert fields == ["asset_entry_person_name_snapshot", "asset_entry_person_jobcode_snapshot"]

    def test_backfill_idempotent_second_pass_zero_updates(self):
        employees = [_make_employee("EP-002", "入库人乙", "EP-J2")]
        assets = [_make_asset("EP-002")]
        apps = _make_apps(assets, employees)

        _migration.backfill(apps, None)
        assert assets[0].asset_entry_person_name_snapshot == "入库人乙"

        # 二遍：快照非空 → 跳过 → bulk_update 仅空列表（零更新）
        _migration.backfill(apps, None)
        mgr = apps.get_model("assetmanagement", "Asset").objects
        assert len(mgr.bulk_update_calls) == 2
        second_objs, _ = mgr.bulk_update_calls[1]
        assert second_objs == []
        assert assets[0].asset_entry_person_name_snapshot == "入库人乙"  # 未被覆盖

    def test_backfill_skips_empty_fk_and_missing_employee(self):
        employees = [_make_employee("EP-003", "入库人丙", "EP-J3")]
        assets = [
            _make_asset(None),  # 空 FK → 跳过
            _make_asset(""),  # 空串 FK → 跳过
            _make_asset("GHOST-999"),  # FK 指向不存在员工 → 跳过
        ]
        apps = _make_apps(assets, employees)

        _migration.backfill(apps, None)

        for a in assets:
            assert a.asset_entry_person_name_snapshot is None
            assert a.asset_entry_person_jobcode_snapshot is None
        mgr = apps.get_model("assetmanagement", "Asset").objects
        assert len(mgr.bulk_update_calls) == 1
        assert mgr.bulk_update_calls[0][0] == []  # 空列表，零行写回

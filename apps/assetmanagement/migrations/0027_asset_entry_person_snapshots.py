# [G1/BF-223] 入库人追溯完整化：Asset 新增入库人姓名/工号 2 列快照 + 存量行回填
# （严格复制 0026_asset_employee_snapshots 范式：历史模型裸 Manager / only / iterator(500) /
#  ORM bulk_update / 幂等仅填空行 / noop 逆向；无删除/改名列或移除索引类操作）

from django.db import migrations, models


def backfill(apps, schema_editor):
    """[G1/BF-223] 存量资产行按当前入库人 FK 派生 2 列快照（幂等：仅填快照为空的行）。

    - 历史模型裸 Manager（apps.get_model）覆盖软删行（含 is_deleted=True 的人员/资产）；
    - 仅填 name_snapshot 为空的行（重跑安全——已有快照不覆盖）；
    - bulk_update 经 ORM（非 QuerySet.update 直写），不触 TestQuerySetUpdateBypass AST 护栏；
    - 空列表 bulk_update 安全（Django 短路返回）。
    """
    Asset = apps.get_model("assetmanagement", "Asset")
    Employee = apps.get_model("usermanagement", "Employee")
    people = {
        e.recordcode: (e.employee_name or "", e.employee_jobcode or "")
        for e in Employee.objects.all().only("recordcode", "employee_name", "employee_jobcode")
    }
    to_update = []
    for asset in Asset.objects.all().iterator(chunk_size=500):
        changed = False
        for fk_att, prefix in (
            ("asset_entry_person_recordcode_id", "asset_entry_person"),
        ):
            rc = getattr(asset, fk_att)
            if rc and not getattr(asset, f"{prefix}_name_snapshot"):
                info = people.get(rc)
                if info:
                    setattr(asset, f"{prefix}_name_snapshot", info[0])
                    setattr(asset, f"{prefix}_jobcode_snapshot", info[1])
                    changed = True
        if changed:
            to_update.append(asset)
    Asset.objects.bulk_update(
        to_update,
        [
            "asset_entry_person_name_snapshot",
            "asset_entry_person_jobcode_snapshot",
        ],
    )


def noop(apps, schema_editor):
    """逆向迁移无操作（快照列随 AddField 逆向自动移除，无需手动清空）。"""


class Migration(migrations.Migration):

    dependencies = [
        ('assetmanagement', '0026_asset_employee_snapshots'),
    ]

    operations = [
        migrations.AddField(
            model_name='asset',
            name='asset_entry_person_name_snapshot',
            field=models.CharField(blank=True, editable=False, help_text='入库人姓名快照(删除员工后仍可追溯,save 派生)', max_length=100, null=True, verbose_name='资产入库人姓名快照'),
        ),
        migrations.AddField(
            model_name='asset',
            name='asset_entry_person_jobcode_snapshot',
            field=models.CharField(blank=True, editable=False, help_text='入库人工号快照(删除员工后仍可追溯,save 派生)', max_length=20, null=True, verbose_name='资产入库人工号快照'),
        ),
        # [G1/BF-223] 存量行快照回填（幂等；AddField 后执行——新列已存在）
        migrations.RunPython(backfill, noop),
    ]
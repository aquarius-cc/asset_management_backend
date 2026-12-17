# [BF-230] 发现人追溯完整化：UnregisteredAsset 新增发现人姓名/工号 2 列快照 + 存量行回填
# （严格复制 apps/assetmanagement/migrations/0027_asset_entry_person_snapshots.py 范式：
# 历史模型裸 Manager / only / iterator(500) / ORM bulk_update / 幂等仅填空行 / noop 逆向；
# 本迁移仅含新增列与数据回填，无任何破坏性结构操作）

from django.db import migrations, models


def backfill(apps, schema_editor):
    """[BF-230] 存量未登记资产行按当前发现人 FK 派生 2 列快照（幂等：仅填快照为空的行）。

    - 历史模型裸 Manager（apps.get_model）覆盖软删行（含 is_deleted=True 的人员/资产）；
    - 仅填 name_snapshot 为空的行（重跑安全——已有快照不覆盖）；
    - bulk_update 经 ORM（非 QuerySet.update 直写），不触 TestQuerySetUpdateBypass AST 护栏；
    - 空列表 bulk_update 安全（Django 短路返回）；
    - FK attname 为 discovery_person_id（存 recordcode 字符串），非描述符 discovery_person。
    """
    UnregisteredAsset = apps.get_model("unregisteredasset", "UnregisteredAsset")
    Employee = apps.get_model("usermanagement", "Employee")
    people = {
        e.recordcode: (e.employee_name or "", e.employee_jobcode or "")
        for e in Employee.objects.all().only("recordcode", "employee_name", "employee_jobcode")
    }
    to_update = []
    for asset in UnregisteredAsset.objects.all().iterator(chunk_size=500):
        rc = getattr(asset, "discovery_person_id")
        if rc and not getattr(asset, "discovery_person_name_snapshot"):
            info = people.get(rc)
            if info:
                setattr(asset, "discovery_person_name_snapshot", info[0])
                setattr(asset, "discovery_person_jobcode_snapshot", info[1])
                to_update.append(asset)
    UnregisteredAsset.objects.bulk_update(
        to_update,
        [
            "discovery_person_name_snapshot",
            "discovery_person_jobcode_snapshot",
        ],
    )


def noop(apps, schema_editor):
    """逆向迁移无操作（快照列随新增列的逆向自动移除，无需手动清空）。"""


class Migration(migrations.Migration):

    dependencies = [
        ('unregisteredasset', '0003_alter_unregisteredasset_options'),
    ]

    operations = [
        migrations.AddField(
            model_name='unregisteredasset',
            name='discovery_person_name_snapshot',
            field=models.CharField(blank=True, editable=False, help_text='发现人姓名快照(删除员工后仍可追溯,save 派生)', max_length=100, null=True, verbose_name='发现人姓名快照'),
        ),
        migrations.AddField(
            model_name='unregisteredasset',
            name='discovery_person_jobcode_snapshot',
            field=models.CharField(blank=True, editable=False, help_text='发现人工号快照(删除员工后仍可追溯,save 派生)', max_length=20, null=True, verbose_name='发现人工号快照'),
        ),
        # [BF-230] 存量行快照回填（幂等；AddField 后执行——新列已存在）
        migrations.RunPython(backfill, noop),
    ]

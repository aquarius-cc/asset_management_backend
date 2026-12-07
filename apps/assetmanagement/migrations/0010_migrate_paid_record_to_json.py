"""
数据迁移脚本:将合同支付记录从文本格式迁移为JSON格式

文本格式示例:
"2024-01-15 10:00:00: 付款 10000 元 - 首付款\n2024-02-20 14:30:00: 付款 5000 元"

JSON格式示例:
{
  "payments": [
    {
      "id": "uuid",
      "date": "2024-01-15",
      "amount": 10000.00,
      "description": "首付款",
      "status": "approved",
      "created_at": "2024-01-15T10:00:00"
    }
  ],
  "total_paid": 15000.00,
  "last_payment_date": "2024-02-20"
}
"""

# TOMBSTONE: 数据已由 0025_backfill_legacy_data 接管,勿在此重加逻辑。
# 历史背景:git 分叉合并期间本迁移 operations 被剥空(见下方 Stripped 注释);
# 原 parse_text_payment_record / migrate_paid_record_forward /
# migrate_paid_record_backward 三函数已随墓碑化删除。0010 为 0019_merge 的
# 传递祖先(链:0009 → 0010_migrate → 0011_remove_contract_total_quantity →
# 0012_update_contract_warranty_period_default → 0013 → 0014 → 0015 → 0016 →
# 0017 → 0018 → 0019_merge),生产库已按空 operations 记录 applied,墓碑化
# 不影响任何库的迁移图;fresh 库 operations 本为空。
# 文本→JSON 转换现由 0025 操作 4(backfill_paid_records)唯一实现,与运行期
# 共用单一 parser/构造(DR-1):utils/payment_record.py +
# apps/assetmanagement/services/payment_record.py。

from django.db import migrations


class Migration(migrations.Migration):
    """
    数据迁移:将合同支付记录从文本格式迁移为JSON格式

    注意:此迁移是数据迁移,不涉及表结构变更
    """

    dependencies = [
        ('assetmanagement', '0009_asset_warranty_manually_modified_and_more'),
    ]

    operations = [
        # Stripped: Branch B ops are no-ops (covered by Branch A + 0020/0021)
    ]

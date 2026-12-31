"""BF-275 repair 域 OpenAPI schema 组件单源。

仅声明 data 载荷（由 envelope_postprocessor 包信封），不手写信封 {code,message,data}。

BF-275 §五 repair 1 端点映射:
- repair_asset_batch_delete: RepairBatchDeleteData {total, success_count, fail_count, success_ids, fail_items}
"""

from drf_spectacular.utils import inline_serializer
from rest_framework import serializers


#: repair_batch_delete 200 data 载荷: {total, success_count, fail_count, success_ids, fail_items}
#: 运行时权威源: core/batch_mixins.py BatchDeleteViewMixin.batch_delete 返回 5 键
#: 与 repair_asset_view.py:92-98 既有示例一致
RepairBatchDeleteData = inline_serializer(
    name="RepairBatchDelete",
    fields={
        "total": serializers.IntegerField(help_text="请求删除总数"),
        "success_count": serializers.IntegerField(help_text="成功删除数"),
        "fail_count": serializers.IntegerField(help_text="失败数"),
        "success_ids": serializers.ListField(
            child=serializers.CharField(),
            help_text="成功删除的记录编码列表",
        ),
        "fail_items": serializers.ListField(
            child=serializers.JSONField(),
            help_text="失败明细列表(每项含 id/error_code/error_message)",
        ),
    },
)

"""
通知序列化器,提供 Notification 模型的序列化功能

类:
  - NotificationSerializer: 通知序列化器(将 notification_type 映射为 type)
  - NotificationQuerySerializer: 通知列表查询参数序列化器(D-7 收口, 布尔词表唯一入口)

调用链:
  本模块被 views.py 依赖
  本模块依赖 models.Notification
"""

from rest_framework import serializers

from apps.notification.models import Notification


class NotificationSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """
    通知序列化器

    用于通知列表的序列化,将 notification_type 映射为 type,
    并确保 created_at 使用 ISO 8601 格式。
    """

    type = serializers.CharField(source="notification_type", read_only=True)
    created_at = serializers.DateTimeField(format="iso-8601", read_only=True)

    class Meta:
        model = Notification
        fields = [
            "id",
            "type",
            "title",
            "message",
            "priority",
            "is_read",
            "related_asset_code",
            "related_url",
            "created_at",
        ]
        read_only_fields = fields


class NotificationQuerySerializer(serializers.Serializer):  # type: ignore[type-arg]
    """通知列表查询参数序列化器(D-7 收口)

    归一化唯一入口 = 本 Serializer(DR-1 + 后端 AGENTS §1.2 分层铁律):
    - is_read 走 DRF BooleanField, 真值表 = t/y/yes/true/on/1 与 f/n/no/false/off/0
      (大小写不敏感); 非法值(如 maybe / null)→ ValidationError → 400 响亮失败,
      不再静默按未读处理(词表漂移风险收口)
    - default=None(而非 allow_null=True): 缺省即"不过滤"; 且 '' / 'null' 落在
      BooleanField.NULL_VALUES 内, allow_null=False 时判 invalid → 400
    - 三个字符串参数 trim_whitespace=False: 保持与既有 QueryDict 取值逐字一致,
      爆炸半径仅限已批准的 is_read 词表变更, 不顺带改空白语义
    """

    is_read = serializers.BooleanField(required=False, default=None)
    notification_type = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)
    priority = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)
    keyword = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)

"""
未登记资产模块共享常量

字段白名单等跨层共享定义的唯一来源(DR-1:业务规则单一实现)。
"""

# 字段白名单:允许更新的字段(Serializer 与 Service 共用,顺序即序列化输出顺序)
# 【第4批·步骤6/轻微项】收敛为 9 字段权威:移除 scenario_type/discovery_date/related_asset
# (创建期契约字段,不可更新——UpdateSerializer 与 services 活白名单本为 9 字段;constants
# 原 12 字段系误标的创建字段表且全仓零引用,DR-1 漂移源)。CreateSerializer 保留 12 创建字段。
UNREGISTERED_UPDATE_ALLOWED_FIELDS = (
    "asset_name",
    "asset_brand",
    "asset_specification",
    "unregistered_asset_type",
    "estimated_value",
    "discovery_location",
    "unregistered_asset_storage",
    "handle_description",
    "attachments",
)

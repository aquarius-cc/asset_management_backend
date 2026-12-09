"""资产管理模块共享常量（DR-1：业务规则单一实现）。"""

# 资产类型更新接口白名单：Serializer 只读补集与 Service 写入集合共用
ASSET_TYPE_UPDATE_ALLOWED_FIELDS = (
    "type_name",
    "type_description",
    "sort_order",
    "is_active",
)

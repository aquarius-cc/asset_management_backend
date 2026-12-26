"""字段级可见性剔除 helper（BF-237 采购单价口径①，DR-1 单源）。

【拍板】2026-12-21 口径①：采购单价（asset_purchase_price 及其派生面 price_display）
仅 system_admin 可见（含 is_superuser）；auditor / dept_manager / asset_admin /
regular_user 四角色在全部读写响应中一律不返回该字段。判定单源
core.permissions.can_view_asset_purchase_price，与前端 usePermission().isAdmin 对称。

【为何是 __init__ 而非 get_fields】DRF 声明字段在父实例化时被 copy.deepcopy 逐实例
重建（rest_framework/serializers.py:1100 + fields.py:625-641 的 __deepcopy__ 以原始
构造参数重跑 __init__），而 Field.context 是委托 root 的 property（fields.py:608-613）
——嵌套子序列化器在自身 __init__ / get_fields() 时点尚未 bind，root 解析为自己，
context 恒空。故嵌套字段必须由**父序列化器**显式剔除（见 strip_nested_purchase_price）。
顶层序列化器无此问题，__init__ 内 self.context 即构造期传入的 context。

【schema 基线机制（BF-237 §五 实证订正，推翻旧「零 diff」假设）】spectacular 生成期
经 drf_spectacular _get_serializer() 主动构造 mock view context（user 非
system_admin）→ 剔除触发 → 字段从基线移除。故接入门控的序列化器其响应组件在重导
基线时收缩，属拍板口径的预期成果（BF-237 账本 :12175-12179 实证）。对「运行时已
剔除但 OAS 响应组件仍声明」的端点（如未登记资产 create/update 响应组件由
serializer_map 推断、与运行时序列化器不同源）属 BF-237 先例同向的静态过声明，
账本留痕。与 M-22 ip_address（BF-182，asset_crud_serializers.py
AssetOperationLogSerializer）同法。

【实例隔离】__deepcopy__ 逐实例重建保证每次父实例化拿到全新子字段实例，类级
_declared_fields 永不被改动——故本 helper 的 pop 只影响当前响应实例，无跨请求污染。
该性质由 core/tests/test_asset_purchase_price_visibility.py 的隔离断言锁定。
"""

from typing import Any

from core.excel_export import FilteredExportMixin
from core.permissions import can_view_asset_purchase_price


#: 采购单价及其派生展示面的字段名（剔除面唯一声明，DR-1）。
#: total_value 刻意不入列——它是聚合响应键而非序列化器字段，
#: 门控走 View 注入布尔 + 恒 0 不删键（见 BF-237 账本 §五-5）。
#: 【BF-251 扩展 2026-12-23】estimated_value 为 asset_purchase_price 审批前同义
#: 字段（unregisteredasset/handlers.py:83 S1 审批直接写入），随口径①一并纳入剔除面。
PURCHASE_PRICE_FIELDS = frozenset({"asset_purchase_price", "price_display", "estimated_value"})


def _should_strip(request: Any) -> bool:
    """有 request 且用户无采购单价可见权 → True。

    request 为 None / 无 user（schema 生成期、离线单测直调）→ False，
    保留声明字段，保 spectacular 基线零 diff 与既有直测不变。
    """
    if request is None:
        return False
    user = getattr(request, "user", None)
    if user is None:
        return False
    return not can_view_asset_purchase_price(user)


def should_strip_purchase_price(request: Any) -> bool:
    """公开门控（BF-238）：供非序列化器层（如 to_representation）复用同一判定（DR-1）。

    与 strip_purchase_price_fields / strip_nested_purchase_price 共享 _should_strip
    单源——角色口径变化只改一处。无 request / 无 user / 已授权 → False（过声明保留）。
    """
    return _should_strip(request)


def strip_purchase_price_from_snapshot(value: Any) -> Any:
    """递归剔除审计快照 dict/list 中的采购单价键（BF-238 读侧门控专用）。

    【与 core.audit_sanitizer.mask_sensitive_snapshot 的差异】后者只递归 Mapping
    不递归 list；操作日志快照实测含 list 形态（BF-238 红测 fixture 实证），故本
    helper 必须补 list 分支。非容器原样返回；幂等（已剔除值再剔结果不变）。

    【为何读侧而非写侧】写侧剔除破坏管理员审计完整性（system_admin 需见真实前后
    价格）；单价刻意不入 OC-3 脱敏登记表 AUDIT_SENSITIVE_FIELD_MASKERS（BF-243/254
    拍板，登记表仅 employee_phone）——masker 仅对非空 str 生效且跑在 _to_json_safe
    （Decimal→str）之前、不递归 list，机制不匹配。读侧按角色门控是 BF-237 口径①
    在日志快照面的延伸，不触碰落库数据。
    """
    if isinstance(value, dict):
        return {k: strip_purchase_price_from_snapshot(v) for k, v in value.items() if k not in PURCHASE_PRICE_FIELDS}
    if isinstance(value, list):
        return [strip_purchase_price_from_snapshot(v) for v in value]
    return value


def strip_purchase_price_fields(serializer_instance: Any) -> None:
    """就地剔除 serializer_instance.fields 中的采购单价字段（原地修改，无返回值）。

    无 request / 无 user / 已授权 → no-op（过声明保留）。
    仅剔除 PURCHASE_PRICE_FIELDS 中实际存在的键，缺键不报错
    （同一 helper 服务 List/Detail/GroupSummary/嵌套四类序列化器，字段集不同）。
    """
    request = serializer_instance.context.get("request")
    if not _should_strip(request):
        return
    for field_name in PURCHASE_PRICE_FIELDS:
        serializer_instance.fields.pop(field_name, None)


def strip_nested_purchase_price(parent_instance: Any, nested_field_name: str) -> None:
    """剔除嵌套子序列化器内的采购单价字段（RecycleAssetDetailSerializer.asset 专用）。

    父序列化器 __init__ 执行时其 fields 已构建并绑定（get_fields 先于子类 __init__
    体完成），故此处可安全取到子实例；子实例自身的 __init__ 看不到 context
    （源码证据见模块 docstring），剔除必须发生在这一层。

    子字段非序列化器形态（无 .fields 属性）时静默跳过——防御未来把 asset
    改为普通字段时不炸响应。
    """
    request = parent_instance.context.get("request")
    if not _should_strip(request):
        return
    nested = parent_instance.fields.get(nested_field_name)
    nested_fields = getattr(nested, "fields", None)
    if nested_fields is None:
        return
    for field_name in PURCHASE_PRICE_FIELDS:
        nested_fields.pop(field_name, None)


class PurchasePriceExportColumnMixin(FilteredExportMixin):
    """导出列按采购单价可见性过滤（BF-237 口径①，AssetViewSet 专用）。

    【BF-262 基类切换】本类基类由 ``ExportExcelMixin`` 改为 ``FilteredExportMixin``
    （后者继承前者，故 ``export_excel`` action / ``get_export_columns`` 钩子 /
    ``export_columns`` 类属性全部原样可用）。切换动机：Asset 导出须按规格 09 §2.1
    消费「当前筛选条件下」的行集，而 ``ExportExcelMixin`` 默认不跑 ``filter_queryset``。
    本 Mixin **只**负责列过滤，取行口径的差异由 AssetViewSet 覆写
    ``_export_base_queryset()`` 承载（BF-262 §三案 (b)）。

    【为何独立成 Mixin 而非内联覆写】导出列直读模型字段（asset_purchase_price），
    不走序列化器，故只改序列化器会被导出 bypass。本 Mixin 覆写父类
    ``ExportExcelMixin.get_export_columns(request)`` 钩子，与 audit_log_views.py:245-249
    的 ip_address 动态剔列同口径。

    【显式继承 FilteredExportMixin】① 语义准确——本类是导出 Mixin 链上的列过滤扩展
    （BF-262 起链条为 FilteredExportMixin → ExportExcelMixin，本类挂在顶端）；
    ② mypy 需要显式基类才能为 ``super().get_export_columns`` 提供类型依据
    （无基类时报 "get_export_columns undefined in superclass"）；③ AssetViewSet
    继承链只列本类、不再重复列 FilteredExportMixin / ExportExcelMixin，MRO 无冗余。

    【必须覆盖 auditor】core/permissions.py 的 _EXPORT_EXCEL_ROLES 含 auditor，
    CanExportExcel 允许其导出资产——只按 regular_user 过滤仍泄漏。

    【类级声明不动】export_columns 类属性保持不变：
    core/tests/test_export_columns_contract.py:32 读类属性做字段可解析护栏，
    过滤只发生在运行时。BF-262 后其余 11 个非 Asset 裸导出端点经各自混入
    FilteredExportMixin 接入筛选，本 Mixin 的列过滤职责与 BF-237 门控不变
    （get_export_columns 默认返回类属性且不解引用 request）。

    【落位 core 而非 apps】AssetViewSet 所在文件已近 DR-5 500 行红线（BR-6 实测
    442/500），故过滤逻辑外置到本模块，ViewSet 仅继承一行。
    """

    def get_export_columns(self, request: Any) -> list[dict[str, Any]]:
        columns = super().get_export_columns(request)
        if can_view_asset_purchase_price(getattr(request, "user", None)):
            return columns
        # BF-251：遍历剔除面单源而非硬编码单字段——当前两侧导出列仅含
        # asset_purchase_price（asset_view.py:104），行为逐字节等价；
        # 遍历常量防未来导出面新增价格字段时漏门控。
        return [col for col in columns if col.get("field") not in PURCHASE_PRICE_FIELDS]

"""资产域 OpenAPI schema 声明包（C 批/5-4）。

模块结构:
- asset_action_schemas.py: 三查询 action（combine_search / search / search_available）
  的共享 @extend_schema 声明常量。参数集从 selectors/combine_search_params 白名单
  单源驱动（DR-1），防文档与运行时漂移（OS-5）。

【为何独立成包】asset_view.py / _asset_search_mixin.py 近 DR-5 行数红线，
schema 声明常量外置，View/Mixin 仅引用一行。
"""

# Changelog

所有重要的项目变更都将记录在此文件中。

项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/) 规范。

格式基于 [Conventional Commits](https://www.conventionalcommits.org/zh-cn/v1.0.0/) 规范。

## \[未发布\] - YYYY-MM-DD

### 新增 (Added)
- 新功能

### 更改 (Changed)
- 功能变更

### 弃用 (Deprecated)
- 即将弃用的功能

### 修复 (Fixed)
- 批次2 后端补漏（G3/G4，BF-223 留痕实修，2026-12-12）：① G3 员工 DELETE 端点 API 层测试补齐——`test_employee_view_api.py` 新增 `TestEmployeeDeleteApi`（5 用例：view→Service 接线锚 / 200 信封软删审计 / 403 门禁 / 404 / 批删 operator 透传），单删 operator 断言对齐 destroy 实际口径 `(auth_username, str(user)`；② G4 批删审计 operator 不对称修复——`employee_view.py:341` `batch_delete_passes_operator` False→True（Mixin 解析并下传 `resolve_operator`）+ `employee_service.py:438` `batch_delete_employee` 签名加 kw-only `operator_jobcode/operator_name`（复刻 department 同构形态）+ `:473` 审计 `log_delete` 补传 operator（对齐单删四参）+ `batch_mixins.py:391` 注释删过期 `(employee = False)`。先红后绿：G4 批删用例红灯 3 次稳定（View 层审计 operator=None / Service 层 TypeError），G3 单删 4 用例绿-first；补丁后 6 用例全绿 + 既有批删回归 24 passed + D-5/rbac 16 passed。来源：docs/Review/遗留需修复问题20261212.md 批次 2；详见活账本 BF-223。
- 部门管理单条删除守卫收口（BF-215）：`DELETE /departments/{code}/` 改经 `DepartmentService.delete_department`
  路由（行锁内 FOR UPDATE 复检 + 员工/子部门双守卫 DEPT_HAS_EMPLOYEES / HAS_CHILD_DEPARTMENTS + AuditLog
  delete 审计），与批量删除共用同一实现；守卫拒绝返回 400 携 `data.error_code`，成功响应契约不变。批量删除
  审计补 operator 透传（`batch_delete_passes_operator` 翻转 True）。来源：
  docs/Review/DeepSeekV4pro-audit-20261207.md S1（残余挂接竞态另立项 BF-216，见 Bug修复活账本）。
- 批次1 功能阻断止血（前端 S1–S4 + 后端 search 启用，2026-12-08）：① NotificationList/GroupedAssetTable 分页 v-model 改单向绑定——EP currentPageBridge 先写回 prop 再 emit current-change，等值守卫恒命中致翻页请求永不发出（前端 09cd0ba）；② UserDetails 绑定账号断监听 @success→@saved + BindAuthUserDialog 双模式改造（from-employee 获绑定入口 + silent 认证账号候选源 + handleBind mode 分流去 authUser 硬依赖）；③ usePagedList.search 清空语义收敛（undefined/省略=清空，默认参数 {}）+ RoleManage/AuthUserManage 调用点显式传 {}；④ auth/role 两端 search 门面参数启用——list_all_users(search)/新增 RoleSelector.list_roles Selector 收敛（DR-3）+ icontains 跨字段 OR + strip 归一 + RoleViewSet.get_queryset action=list 门控（后端 d8dedab/ab15c92）；⑤ entityStoreTypes getList 类型签名与工厂实现对齐（options 双参漂移订正）。前端 .vue 棘轮 47.4/32.8/30.4/48.4 → 51.7/38.5/35.9/52.9（[HALT] 批准；frontend-testing-rules v1.12 含 2026-11-27 漂移补记）。红绿直证：前端 291 files/2987 tests 绿 + 变异 84.83≥80；后端波及面 69/69 + 全量 2716 passed/cov 91.34%；schema 重导出零 diff。权威结论以第二段 CI $GITHUB_STEP_SUMMARY 为准（CT-7）；详见活账本 BF-217。
- 批次2 数据正确性止血（后端 M5/M2/M8 + 前端 M1/M2，2026-12-09）：① M5 创建子级资产类型必然失败——`_resolve_parent_asset_type` 加 isinstance 实例归一分支（DRF to_field 外键 → SlugRelatedField 回传 AssetType 实例，旧 `filter(recordcode=实例)` 字符串化匹配不到；实例→is_deleted 守卫拒软删父、字符串→getattr 归一）；② M2 单员工删除绕过关联守卫——`_ensure_no_related_assets` helper（可注入 related 预计算）+ `delete_employee` 单源（守卫拦截 HAS_RELATED_ASSETS + 审计 + operator 透传）+ view destroy 改造走 Service（对齐批量 batch_delete_employee）；③ M2 人员快照——models/asset.py +4 快照字段（asset_manager/applicant_name/jobcode_snapshot，derive-both：save 命中任一人员 FK 即派生两组共 4 列，SET_NULL 删除员工后责任人追溯不丢失）+ 迁移 0026（4×AddField + RunPython 幂等回填）+ AssetDetailSerializer Meta.fields +4（:133 自动只读，schema 增量重导随批）；④ M8 硬盘单条 PATCH 可跨部门改挂——`_validate_asset_rebind` B2 五步（未提供 FK 放行/清空拒/同资产放行零校验/跨资产 `_resolve_asset(new)` 不可见 ASSET_NOT_FOUND + 拒 ASSET_MISMATCH，对齐 batch_save 口径）+ update 加 `*, user` 必填（11 调用点全补）；⑤ 前端 M1/M2——useFormLinkage transform 保留原始字段 + selectFlag 三态手改清码（M1 数据挂错资产）+ useRecyclePersonLinkage 删 employees[0] 兜底精确写工号（M2 回收人工号覆盖）+ useAssetExtendedInfoCards 快照 fallback（嵌套员工空时姓名/工号兜底）。红绿直证：后端 M5/M2/M8 判别件先红→波及面全绿（pytest 全量 2187 passed + 1 xfailed / cov 86.79%≥80 / 四 Service 90% CI 口径重跑中）；前端三项全绿 + coverage 290/290 文件 2992 用例绿三层棘轮全过。schema 增量重导（4 快照字段只读暴露，非破坏性，[HALT] 停点已确认随批提交）。权威结论以第三段 CI $GITHUB_STEP_SUMMARY 为准（CT-7）；详见活账本 BF-218。

### 移除 (Removed)
- 删除 `apps/assetmanagement/signals.py`（merge-audit 批次 5 / M-08）。该文件原含
  post_save/post_delete 处理器，在 P0-02 修复中因「Service 与信号双重触发 + 隐式调用难追踪」
  被移除，仅遗留纯注释壳（0 逻辑行）作历史记录；现随仓库卫生清理一并删除，历史结论以本条
  为准。状态变更逻辑仍统一由 Service 层显式调用 AssetStateManager，无任何运行时引用变化。

### 安全 (Security)
- 安全相关变更

---

## \[1.0.0\] - 2025-01-01

### 新增 (Added)
- 资产管理核心模块（资产、入库、出库、回收、报废）
- 认证授权模块（JWT 认证、权限控制）
- 用户管理模块（用户、部门、岗位）
- RESTful API 接口
- OpenAPI 自动文档生成
- 数据库审计日志功能

### 功能 (Features)
- 资产全生命周期管理
- 细粒度 RBAC 权限控制
- 行级数据隔离
- 事务安全保证
- 统一响应格式

### 文档 (Documentation)
- 项目架构文档
- API 设计规范
- 安全规范文档
- 测试规范文档
- Git 工作流规范

---

## 版本说明

版本格式：`MAJOR.MINOR.PATCH`

- **MAJOR**: 破坏性兼容变更
- **MINOR**: 新增功能（向后兼容）
- **PATCH**: Bug 修复（向后兼容）

### 分支策略

- `main`: 生产环境代码
- `develop`: 开发主分支
- `feature/*`: 功能开发分支
- `hotfix/*`: 热修复分支

### 提交规范

请使用 Conventional Commits 格式：

```
<type>(<scope>): <subject>

<body>

<footer>
```

类型 (type)：
- `feat`: 新功能
- `fix`: Bug 修复
- `docs`: 文档变更
- `style`: 代码格式（不影响功能）
- `refactor`: 重构
- `perf`: 性能优化
- `test`: 测试相关
- `chore`: 构建/工具变更

---

> 上次更新时间：2025-01-01

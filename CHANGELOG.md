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
- 部门管理单条删除守卫收口（BF-215）：`DELETE /departments/{code}/` 改经 `DepartmentService.delete_department`
  路由（行锁内 FOR UPDATE 复检 + 员工/子部门双守卫 DEPT_HAS_EMPLOYEES / HAS_CHILD_DEPARTMENTS + AuditLog
  delete 审计），与批量删除共用同一实现；守卫拒绝返回 400 携 `data.error_code`，成功响应契约不变。批量删除
  审计补 operator 透传（`batch_delete_passes_operator` 翻转 True）。来源：
  docs/Review/DeepSeekV4pro-audit-20261207.md S1（残余挂接竞态另立项 BF-216，见 Bug修复活账本）。
- 批次1 功能阻断止血（前端 S1–S4 + 后端 search 启用，2026-12-08）：① NotificationList/GroupedAssetTable 分页 v-model 改单向绑定——EP currentPageBridge 先写回 prop 再 emit current-change，等值守卫恒命中致翻页请求永不发出（前端 09cd0ba）；② UserDetails 绑定账号断监听 @success→@saved + BindAuthUserDialog 双模式改造（from-employee 获绑定入口 + silent 认证账号候选源 + handleBind mode 分流去 authUser 硬依赖）；③ usePagedList.search 清空语义收敛（undefined/省略=清空，默认参数 {}）+ RoleManage/AuthUserManage 调用点显式传 {}；④ auth/role 两端 search 门面参数启用——list_all_users(search)/新增 RoleSelector.list_roles Selector 收敛（DR-3）+ icontains 跨字段 OR + strip 归一 + RoleViewSet.get_queryset action=list 门控（后端 d8dedab/ab15c92）；⑤ entityStoreTypes getList 类型签名与工厂实现对齐（options 双参漂移订正）。前端 .vue 棘轮 47.4/32.8/30.4/48.4 → 51.7/38.5/35.9/52.9（[HALT] 批准；frontend-testing-rules v1.12 含 2026-11-27 漂移补记）。红绿直证：前端 291 files/2987 tests 绿 + 变异 84.83≥80；后端波及面 69/69 + 全量 2716 passed/cov 91.34%；schema 重导出零 diff。权威结论以第二段 CI $GITHUB_STEP_SUMMARY 为准（CT-7）；详见活账本 BF-217。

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

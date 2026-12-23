
---

### 📄 文档 2：后端子引擎 `/asset_management_backend/AGENTS.md` (v9.3.5)

# 后端 AI 执行子引擎配置 (Backend Engine)
> 版本：v9.3.5 | 最后更新：2026-12-23
> 职责：Django/DRF 代码生成、ORM 规范、状态机逻辑、后端测试门禁、代码规模与复杂度管控

## §1 核心执行协议

### 1.1 读取优先
- 执行任务前，**必须**读取 `../Rules_Fiels/backend-business-rules.md` 并逐条核对 B1-B10 及 BR-1~BR-7。
- 执行任务前，**必须**读取 `../Rules_Fiels/backend-testing-rules.md` 并逐条核对 T1-T8（含变异测试）。
- **必须**读取根级 `/AGENTS.md` 的 §6（安全）、§7（可观测性）、§8（AI鲁棒性）、§9（AI交互与写作规范），并确保生成的代码和文本输出符合所有相关条款。

### 1.2 架构分层铁律
必须严格遵循五层架构，禁止跨层调用：
1. **Model**：仅定义字段、元数据、基础 `save` 重写。
2. **Selector**：封装所有 `QuerySet` 过滤与预加载 (`select_related`)。
3. **Service**：实现所有业务逻辑与状态流转，**必须**添加 `@transaction.atomic`。
4. **Serializer**：负责数据校验与格式化，**禁止**处理数据库操作。
5. **View**：仅接收请求、调用 Service、返回 Response，使用 `@extend_schema` 生成文档。

### 1.3 硬性代码标准与质量门禁
- **格式化与类型检查**：必须通过 `ruff check .`、`ruff format --check .` 和 `mypy . --strict`。
  **口径注记（v9.3.4 / 批次1 第二段 CI 实证）**：CI 的 `backend-lint` 作业跑**两条 ruff 口径**——
  `ruff check .`（lint）与 `ruff format --check .`（格式化，只检不改）。二者独立：lint 绿不代表
  format 绿（ruff format 对多行表达式有合并偏好，如 Q 链、跨行函数调用）。本地须**两条都跑**；
  事故实证——批次1 第二段 CI（run 48058206109）`ruff format --check .` 红，本地只跑 `ruff check`
  漏 format 口径，两文件（selectors.py Q 链 / test_role_search_support 跨行调用）未格式化（订正 d0fc31f）。
  **复核要求（根级 CT-7）**：执行前须比对 `pip list` 与 `requirements/dev.txt` 声明的
  `mypy` / `django-stubs` / `djangorestframework-stubs` / `types-channels` 版本是否一致。
  不一致时**先 `pip install -r requirements/dev.txt` 对齐再下结论**。本项目曾长期漂移
  （本地 1.15.0 / 5.2.9 / 3.16.9 / 未装 types-channels，声明 2.1.0 / 6.1.0 / 3.18.0 / 已声明），
  本地报 27 条而 CI 实为 **0 条**；据此幻影基线曾差点误改 4 处生产代码
  （`interfaces.py` DI 边界签名 + 3 条 `type: ignore` 删除）。**幻影基线一律不得作为事实引用。**
- **导入顺序**：标准库 → 第三方库 → Django → 本地 apps。
- **敏感操作标注**：涉及删除、批量更新，必须在代码注释中添加 `# [HALT]`。
- **复杂度门禁**：代码完成后，必须运行 `ruff check . --select C90 --config lint.mccabe.max-complexity=10`，若超标则触发 `[HALT]`。
- **测试门禁**：代码完成后，**必须**运行 `pytest --cov=. --cov-fail-under=80`，并单独检查 Service 层覆盖率 ≥ 90%。若未通过，触发 `[HALT]` 并补充测试用例。
- **变异测试**：必须运行 `mutmut run`，通过率须**同时满足**：① ≥ **80% 绝对红线**（硬地板）；② ≥ `mutmut-baseline.json` 记录的基线（相对不回归，防 80~基线区间静默回归）。任一不满足触发 `[HALT]`（参见 T7 v1.7；现行基线 83.25676365492598，CI 实证 run 38224467353）。
- **复用规则索引**：编码前必须检查是否存在可复用的 Selector/Service/Utils，详细复用规范见 `../Rules_Fiels/backend-business-rules.md` 第四节（BR-1 ~ BR-3）。
- **规模规则索引**：函数行数、文件行数、调用链深度等量化红线见 `../Rules_Fiels/backend-business-rules.md` 第四节（BR-4 ~ BR-7）。**行数口径红线（根级 LT-1~LT-3）**：一律「逻辑行」口径，查数用 `python ../scripts/check_file_length_guard.py --print`，**禁止** `wc -l` / `Measure-Object -Line`（误判事故见 BR6 台账与 BF-058）。

## §2 规则索引
| 规范类型 | 文件路径 |
|:---|:---|
| 业务规范 | `../Rules_Fiels/backend-business-rules.md` (B1-B10 + 状态机 + BR-1~BR-7) |
| 测试规范 | `../Rules_Fiels/backend-testing-rules.md` (T1-T8) |

## §3 最终审计票（后端专用）

### 必填项

```markdown
[审计票-后端 - 必填项]
- 读取规范：已读 AGENTS & Rules
- 分层架构：Model/Selector/Service/Serializer/View 职责清晰
- 事务装饰器：已添加 / 无需
- CT-1[√] CT-3[√] CT-5[√]
- DR-1[√] DR-5[√/豁免]
- SC-1[√] SC-3[√]
- 跨端契约：未破坏
- 红线触发：无 / [HALT]已确认
- 建议提交：是 / 否
```

### 自检项

```markdown
[审计票-后端 - 自检项]
- 测试：CT-2[√] CT-4[√] CT-6[√]
- DRY：DR-2~DR-4[√] DR-6[√]
- 安全：SC-2[√] SC-4~SC-8[√]
- 可观测性：OC-1~OC-3[√] OC-4[~] OC-5[~] OC-6[√] OC-7[~]
- AI鲁棒性：AR-1~AR-5[√]
- AI行为：Fact-1[√]（事实基线）
- 写作风格：Style-1~Style-3[√]
- 覆盖率：整体 XX% / Service 层 XX%
```
## §4 子域规则演进协议（后端局部自适应）
本协议仅管理后端专属规范。若变更涉及跨端契约，必须上报根级。

### 4.1 自主变更范围
- 修改 B1-B10 中的后端专属规范（如分页参数名、日志格式）。

- 调整状态机内部流转逻辑（如增加中间状态），前提是不改变对外 API 字段枚举值。

- 修改 Service/Selector 分层约定或 BR-1~BR-7 中的后端量化阈值。

- 调整后端测试细则 T1-T8（如新增测试目录规则、变异测试配置）。

### 4.2 变更执行步骤
1. **差异分析**：对比新需求与 backend-business-rules.md 或 backend-testing-rules.md。

2. **影响评估**：统计受影响的 models.py / services.py / tests/ 数量。

3. **生成补丁**：拟定对目标文件的修改，标记 `[PATCH-BE]`。

4. **[HALT] 审批**：展示补丁内容，等待用户确认。

5. **应用与追溯**：
    - 更新文件头部版本号（如 v1.0 → v1.1）并追加变更日志。

    - 若本次修改涉及 AGENTS.md 自身流程/规则的调整，头部版本号须 +1（如 v9.0.0 → v9.1.0），并在本文件末尾"变更日志"中记录。

### 4.3 冲突上报规则
- 涉及资产枚举键名变更（如 in_store 改 on_shelf）→ 上报根级。

- 涉及 API 响应结构变化 → 上报根级。

- 涉及数据库表结构重命名 → 触发根级红线。

## §5 变更日志
- v9.3.5 (2026-12-23)：**BF-250 三 P3 发现收口（后端子模块代码批，零迁移、零状态机路径改动、零对外响应结构破坏、Service 层零改动）**——① 发现 1：删 5 处失效内联 `@action(permission_classes=...)`（authusermanagement `list_active` / recycle `cancel_recycle`+`reissue` / out_asset `cancel_outasset` / employee_query_actions `global_search`）+ `employee_query_actions.py` 移除无使用点 `permissions` 导入 + 4 处 `get_permissions()` docstring 追加唯一裁决点措辞（M-22-F10 先例）——运行时门槛不变（`resolve_viewset_permissions` 不读 `self.permission_classes`，原声明本就不生效）；② 发现 4：`EmployeeDetailSerializer` Meta 换 19 字段显式白名单（与基线 properties 逐字同序）+ `read_only_fields = fields`（OP-11 先例），6 处注释/文档 `__all__` 字面同步（M-03/BF-165 锚点与 tripwire 断言不动）；③ 发现 5：`asset_view.py` mark_broken/mark_lost 补 `user=request.user`（与 found_and_return 对齐，BEQ-02 `ensure_asset_visible` 校验激活）。测试：新建 `test_viewset_permission_single_source.py`（5 参数化 + 全量扫描双守卫）与 `test_employee_detail_serializer_readonly.py`，`TestMarkBrokenLostRBAC` 加 2 个 spy 透传用例；CT-4 先红后绿（5+8+2 failed → 全绿，定向合集 23 passed）。schema 基线重导与代码生成态逐字节一致（仅 EmployeeDetail 新增 10 处 readOnly，既存陈旧漂移一并消除）。门禁：ruff/format/C90/mypy --strict 251 文件/BR-4/BR-6/重复不变量全绿。**§5.4 不触发沙盒期**——无业务规则条文增删、不新增 CI 护栏（G-10 未落地拍板见 complete-patterns A-80）。登记：BF-250（活账本）、A-80（complete-patterns v2.9.99）、根级 AGENTS.md v3.8.5。
- v9.3.4 (2026-12-08)：**[批次1 订正] §1.3 格式化门禁补 `ruff format --check .` 口径**——CI `backend-lint` 作业实跑**两条独立 ruff 口径**（`ruff check .` lint + `ruff format --check .` 格式化只检不改），原文只载 lint 口径致本地照规则跑 `ruff check` 漏 format。事故实证：批次1 第二段 CI（run 48058206109）format 步骤红——两文件（`authusermanagement/selectors.py` Q 链多行合并偏好 / `usermanagement/tests/test_role_search_support.py` 跨行函数调用）未格式化，纯格式化订正 d0fc31f（全仓 `ruff format --check .` 已验证 exit 0）。顺带订正本文档既有版本戳漂移（索引行 v9.3.2 滞后头部 v9.3.3）。**§5.4 适用性**：本条属门禁口径补全（补齐 CI 既有强制项的文档记载，非新增/收紧——CI 早已跑 format），与 v9.3.1「同步根级/护栏索引」先例同类，不触发沙盒期。
- v9.3.3 (2026-10-12)：同步 `backend-testing-rules.md` T7 v1.7（C批终态，人工审批双重门禁方案）——§1.3 变异测试条目改为双重门禁口径：① 绝对红线 `score ≥ 80.0`（硬地板）；② 相对基线 `score ≥ mutmut-baseline.json` 现值（防滑斜坡，防 80~基线区间静默回归）。顺带修正 v9.3.2 残留的「当前基线 68.6064」漂移——现行基线 83.25676365492598（CI 实证 run 38224467353）。沙盒期已解除（C批补测抬分达 80% 红线，用户审批 2026-10-12）。本次为恢复既定红线，非新增/收紧，不触发新 14 日沙盒期。

- v9.3.2 (2026-10-10)：修复 §1.3 变异测试条目双重漂移（P1-2 口径统一，人工拍板）——① 口径矛盾：原写「通过率 ≥ 80%」与 T7 已定的「相对基线不回归」冲突（绝对红线处沙盒期），改为基线不回归表述；② 编号漂移：原引「参见 T8」，而 T8 是迁移验证，变异测试为 T7，已改正。配套：`backend-testing-rules.md` T7 升 v1.6 补注基线口径（现行 68.6064，70.44 系 WSL 旧口径）。

- v9.3.1 (2026-09-30)：同步根级 v3.6.1，§1.3 规模规则索引补「行数口径红线（LT-1~LT-3）」与护栏查验命令（`python ../scripts/check_file_length_guard.py --print`，禁 `wc -l` / `Measure-Object -Line`）；护栏自测套件见 `../scripts/tests/`（CI `backend-lint` 先证红后证绿）。

- v9.3.0 (2026-09-29)：同步根级v3.6.0，新增CT-7（门禁结论必须以 CI 工具链复核）。§1.3 类型检查门禁补「复核要求」：执行前须 `pip list` 比对 `requirements/dev.txt` 声明版本，不一致先对齐再下结论。事故实证——本地 mypy 1.15.0 / django-stubs 5.2.9 / djangorestframework-stubs 3.16.9 / 未装 types-channels（声明 2.1.0 / 6.1.0 / 3.18.0 / 已声明），本地报 27 条 / 12 文件而 CI 同版本实为 0 条；据此幻影基线差点误改 `apps/assetmanagement/interfaces.py` DI 边界签名 4 处、并误删 `authusermanagement/models.py:142,150` 与 `unregisteredasset/views.py:169` 三条在真实工具链下**仍然有效**的 `type: ignore`，同时误将 `types-python-dateutil` 写入 `dev.txt`（装齐后验证为多余，已还原）。

- v9.2.1 (2026-07-13)：审计票自检项同步根级v3.4.1，增加Fact-1（事实基线）和Style-1~Style-3（写作风格）检查行。

- v9.2.0 (2026-07-13)：同步根级v3.4.0，§1.1读取优先增加根级§9（AI交互与写作规范）引用。

- v9.1.0 (2026-07-07)：同步根级v3.1.0，审计票增加CT-6和OC-7，OC-5标记改为`[~]`。

- v9.0.0 (2026-07-07): 适配根级 v3.0.0，增加安全/可观测性/AI鲁棒性契约引用；审计票扩展；增加变异测试门禁（T8）。

- v8.3.0 (2026-07-07): 新增量化阈值规范（BR-4~BR-7）及对应的复杂度门禁命令（ruff C90）。

- v8.2.0 (2026-07-07): 新增测试门禁与 backend-testing-rules.md 索引；§4 追加自身版本变更追溯规则。

- v8.1.1 (2026-07-07): 初始版本，建立后端五层架构与局部自适应协议。
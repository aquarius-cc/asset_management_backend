"""BF-250 发现 1: ViewSet 权限声明单源守卫。

背景: 覆写 get_permissions() 的 ViewSet 上, @action(permission_classes=...)
内联声明永不生效 —— DRF 的 check_permissions 只读 self.permission_classes /
get_permissions(), 而本仓所有管理面 ViewSet 的 get_permissions() 统一走
core.permissions.resolve_viewset_permissions(不读 self.permission_classes),
内联声明构成「双源误导」。

Step 1.1(本文件当前形态): 仅 5 个参数化目标用例, 按「文件路径 + 方法名」
定位(避免两处 url_path="cancel" 撞名)。补丁前预期 5 failed。
Step 3(补丁绿后追加): 全量扫描常绿守卫(所有 @action 均无内联
permission_classes), 见文件尾部的 test_all_actions_have_no_inline_permission_classes。

判定口径: AST 解析 apps/**/views*.py ∪ apps/**/views/**/*.py 中
@action(...) 装饰器调用的关键字参数, 存在 permission_classes 即违规。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest


BACKEND_ROOT = Path(__file__).resolve().parents[2]
APPS_DIR = BACKEND_ROOT / "apps"

#: Step 1.1 五处失效内联声明的目标定位(文件相对路径, action 方法名)。
#: 运行时门槛与内联声明一致(各 ViewSet get_permissions() 返回同一权限类),
#: 删除内联参数后各端点实际权限不变 —— 本守卫锁定「声明面单源」。
INLINE_DECLARATION_TARGETS: list[tuple[str, str]] = [
    ("authusermanagement/views.py", "list_active"),
    ("assetmanagement/views/recycle_asset_view.py", "cancel_recycle"),
    ("assetmanagement/views/recycle_asset_view.py", "reissue"),
    ("assetmanagement/views/out_asset_view.py", "cancel_outasset"),
    ("usermanagement/views/employee_query_actions.py", "global_search"),
]


def _iter_view_files() -> list[Path]:
    """扫描并集: apps/**/views*.py ∪ apps/**/views/**/*.py(覆盖独立 views.py 与 views/ 目录)。"""
    files: set[Path] = set()
    for path in APPS_DIR.glob("*/views*.py"):
        files.add(path)
    for views_dir in APPS_DIR.glob("*/views"):
        if views_dir.is_dir():
            files.update(views_dir.glob("**/*.py"))
    return sorted(files)


def _inline_action_offenders(tree: ast.AST) -> list[str]:
    """返回带内联 permission_classes 的 @action 方法名列表。"""
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            func = decorator.func
            if not (isinstance(func, ast.Name) and func.id == "action"):
                continue
            if any(kw.arg == "permission_classes" for kw in decorator.keywords):
                offenders.append(node.name)
    return offenders


@pytest.mark.parametrize("rel_path, action_name", INLINE_DECLARATION_TARGETS)
def test_target_action_has_no_inline_permission_classes(rel_path: str, action_name: str) -> None:
    """5 处目标 @action 不得携带内联 permission_classes(权限唯一裁决收敛到 get_permissions())。"""
    file_path = APPS_DIR / rel_path
    assert file_path.is_file(), f"目标文件不存在: {rel_path}"
    tree = ast.parse(file_path.read_text(encoding="utf-8"))
    offenders = _inline_action_offenders(tree)
    assert action_name not in offenders, (
        f"{rel_path}::{action_name} 仍携带内联 @action(permission_classes=...);"
        f" 该声明在覆写 get_permissions() 的 ViewSet 上不生效, 属双源误导, 应删除(BF-250 发现 1)。"
        f" 当前违规 action: {offenders}"
    )


# =====================================================================
# Step 3(BF-250 补丁绿后追加): 全量扫描常绿防回潮守卫。
# 不在 Step 1.1 与 5 个参数化用例同时放入(否则红灯数为 6 而非 5);
# 补丁后加入, 预期直接绿。任何新增内联 @action(permission_classes=...)
# 都会在此报警。G-10 CI 护栏本批未落地(拍板见 BF-250 台账), 本守卫
# 为 pytest 层唯一防回潮机制。
# =====================================================================
def test_all_actions_have_no_inline_permission_classes() -> None:
    """全仓 @action 装饰器均不得携带内联 permission_classes(常绿防回潮)。"""
    offenders: list[str] = []
    action_total = 0
    for file_path in _iter_view_files():
        rel = file_path.relative_to(APPS_DIR).as_posix()
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                func = decorator.func
                if not (isinstance(func, ast.Name) and func.id == "action"):
                    continue
                action_total += 1
                if any(kw.arg == "permission_classes" for kw in decorator.keywords):
                    offenders.append(f"{rel}::{node.name}")
    assert action_total > 0, "扫描未命中任何 @action —— 扫描范围或解析口径失效(fail-closed)"
    assert offenders == [], (
        "以下 @action 携带内联 permission_classes(在覆写 get_permissions() 的 ViewSet 上"
        "不生效, 属双源误导, 权限裁决请写进 get_permissions()): " + ", ".join(offenders)
    )

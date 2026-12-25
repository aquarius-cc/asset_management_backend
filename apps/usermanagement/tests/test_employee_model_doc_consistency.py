"""BF-256 遗留收口: Employee 模型继承关系与文档描述一致性守卫(CT-4)。

背景: All_Fields_details.md 与 资产数据字典.md 的 EmployeeSerializer 小节
长期滞留「Employee 不继承 BaseModel,没有 is_active/created_at/updated_at
字段」的历史失真——真值源 apps/usermanagement/models.py 为
class Employee(BaseModel), 且两文档自身下 4 行的 EmployeeDetailSerializer
条目已列出 created_at/updated_at/is_active, 自相矛盾。

订正口径(BF-256): 区分「模型能力」与「列表序列化器白名单」——Employee
继承 BaseModel(模型具备 recordcode/is_active/is_deleted/created_at/updated_at),
但 EmployeeSerializer 显式白名单仅输出 13 字段, 不含 is_active/created_at/
updated_at(详情见 EmployeeDetailSerializer 19 字段白名单, BF-250 起)。
只把「不继承」改成「继承」而不声明白名单边界, 会诱导维护者把三字段补进
EmployeeSerializer, 直接破坏对外响应契约(§1.3 红线)。

本守卫锁定四项不变量(不依赖数据库):
1. 两份文档 EmployeeSerializer 小节: 旧失真句消失、「继承 BaseModel」声明
   在场、5 个继承字段列出、「不含 is_active/created_at/updated_at」边界
   声明在场;
2. 真值源 models.py: Employee 基类含 BaseModel;
3. employee_serializers.py: EmployeeSerializer Meta.fields 13 字段且与
   LIST_EXCLUDED 三字段 isdisjoint(列表白名单边界);
4. employee_serializers.py: EmployeeDetailSerializer Meta.fields 19 字段
   且包含 LIST_EXCLUDED 三字段(详情白名单能力)。

先红后绿(CT-4): 文档订正前 2 个参数化用例红(旧失真句仍在场)、真值源
用例直接绿; 订正后 3 passed。锚点缺失/重复/文件缺失均 fail-closed。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest


BACKEND_ROOT = Path(__file__).resolve().parents[3]

#: 受守卫的两份字段文档(相对 BACKEND_ROOT)。
DOC_RELATIVE_PATHS = ("docs/All_Fields_details.md", "docs/资产数据字典.md")

#: Employee 经 BaseModel 继承获得的字段(models.py docstring 同列)。
BASE_MODEL_FIELDS = ("recordcode", "is_active", "is_deleted", "created_at", "updated_at")

#: 列表序列化器 EmployeeSerializer 白名单必须排除的 BaseModel 字段。
LIST_EXCLUDED = frozenset({"is_active", "created_at", "updated_at"})

#: 小节截取双锚(两文档标题形态一致: #### EmployeeSerializer → #### EmployeeDetailSerializer)。
SECTION_START_ANCHOR = "#### EmployeeSerializer"
SECTION_END_ANCHOR = "#### EmployeeDetailSerializer"

STALE_CLAIM = "Employee 不继承 BaseModel"
INHERITANCE_CLAIM = "Employee 继承 BaseModel"
WHITELIST_BOUNDARY_CLAIM = "不含 is_active/created_at/updated_at"


def _employee_section(rel_path: str) -> str:
    """截取 EmployeeSerializer 小节; 缺锚/重复锚/文件缺失均 fail-closed。"""
    doc_path = BACKEND_ROOT / rel_path
    if not doc_path.is_file():
        pytest.fail(f"文档缺失: {rel_path}(fail-closed)")
    text = doc_path.read_text(encoding="utf-8")
    if text.count(SECTION_START_ANCHOR) != 1:
        pytest.fail(f"{rel_path} 锚点 {SECTION_START_ANCHOR!r} 缺失或重复(fail-closed)")
    if text.count(SECTION_END_ANCHOR) != 1:
        pytest.fail(f"{rel_path} 锚点 {SECTION_END_ANCHOR!r} 缺失或重复(fail-closed)")
    start = text.index(SECTION_START_ANCHOR) + len(SECTION_START_ANCHOR)
    end = text.index(SECTION_END_ANCHOR, start)
    return text[start:end]


@pytest.mark.parametrize("rel_path", DOC_RELATIVE_PATHS)
def test_employee_doc_matches_base_model_inheritance(rel_path: str) -> None:
    """文档须声明 Employee 继承 BaseModel 且保留列表白名单边界(BF-256 订正口径)。"""
    section = _employee_section(rel_path)
    if STALE_CLAIM in section:
        pytest.fail(f"{rel_path} 仍存在历史失真句: {STALE_CLAIM!r}")
    if INHERITANCE_CLAIM not in section:
        pytest.fail(f"{rel_path} 未声明「{INHERITANCE_CLAIM}」(fail-closed)")
    for field in BASE_MODEL_FIELDS:
        if field not in section:
            pytest.fail(f"{rel_path} 小节未列出继承字段 {field}(fail-closed)")
    if WHITELIST_BOUNDARY_CLAIM not in section:
        pytest.fail(f"{rel_path} 未声明列表白名单边界「{WHITELIST_BOUNDARY_CLAIM}」(fail-closed)")


def _class_def(source: str, name: str) -> ast.ClassDef:
    """按类名取 ClassDef; 缺失/重复即 fail-closed。"""
    nodes = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ClassDef) and n.name == name]
    if len(nodes) != 1:
        pytest.fail(f"类定义 {name!r} 缺失或重复(fail-closed, 命中 {len(nodes)} 处)")
    return nodes[0]


def _meta_fields(cls: ast.ClassDef) -> set[str]:
    """取 Meta.fields 常量列表; 形态变化即 fail-closed。"""
    meta_nodes = [n for n in cls.body if isinstance(n, ast.ClassDef) and n.name == "Meta"]
    if len(meta_nodes) != 1:
        pytest.fail(f"{cls.name} 缺少唯一 Meta(fail-closed)")
    for stmt in meta_nodes[0].body:
        if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "fields" for t in stmt.targets):
            if not isinstance(stmt.value, ast.List):
                pytest.fail(f"{cls.name}.Meta.fields 非显式 list 常量(fail-closed)")
            elements = [elt.value for elt in stmt.value.elts if isinstance(elt, ast.Constant)]
            if len(elements) != len(stmt.value.elts):
                pytest.fail(f"{cls.name}.Meta.fields 含非字面量元素(fail-closed)")
            return {str(elt) for elt in elements}
    pytest.fail(f"{cls.name}.Meta.fields 缺失(fail-closed)")
    return set()  # pragma: no cover — pytest.fail 不返回, 仅为满足返回类型


def test_model_and_serializer_truth_anchors() -> None:
    """真值源锚: 模型继承 BaseModel, 列表/详情序列化器白名单边界不变。"""
    model_src = (BACKEND_ROOT / "apps/usermanagement/models.py").read_text(encoding="utf-8")
    employee = _class_def(model_src, "Employee")
    base_names = {base.id for base in employee.bases if isinstance(base, ast.Name)}
    if "BaseModel" not in base_names:
        pytest.fail(f"Employee 基类不含 BaseModel(实际: {sorted(base_names)}, fail-closed)")

    ser_src = (BACKEND_ROOT / "apps/usermanagement/employee_serializers.py").read_text(encoding="utf-8")
    list_fields = _meta_fields(_class_def(ser_src, "EmployeeSerializer"))
    if not list_fields.isdisjoint(LIST_EXCLUDED):
        pytest.fail(
            f"EmployeeSerializer 白名单混入 {sorted(list_fields & LIST_EXCLUDED)}"
            "(破坏列表响应契约, §1.3 红线, fail-closed)"
        )
    if len(list_fields) != 13:
        pytest.fail(f"EmployeeSerializer 白名单应为 13 字段, 实际 {len(list_fields)}(fail-closed)")

    detail_fields = _meta_fields(_class_def(ser_src, "EmployeeDetailSerializer"))
    if not LIST_EXCLUDED.issubset(detail_fields):
        pytest.fail(
            f"EmployeeDetailSerializer 白名单缺 {sorted(LIST_EXCLUDED - detail_fields)}"
            "(与 19 字段基线不符, fail-closed)"
        )
    if len(detail_fields) != 19:
        pytest.fail(f"EmployeeDetailSerializer 白名单应为 19 字段, 实际 {len(detail_fields)}(fail-closed)")

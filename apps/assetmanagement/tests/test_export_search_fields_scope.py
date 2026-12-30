"""BF-274 批次 A：Contract / Unregistered 补 search_fields 后的「search 收窄」行集语义（DB 级）。

【为何独立成文件】`test_export_filter_scope.py` 锁 BF-262 的「导出 == 当前筛选后可见集」
不变量（12 端点无参等价 + 筛选收窄）；本文件锁 **BF-274 新增能力**：两端点从
「双侧无关键词」变为「SearchFilter 消费 ?search=」后，list 与 export 在同一
``?search=`` 下的行集精确等值，且误键 ``?keyword=`` 仍被静默忽略（与 BF-268
:370-394 误键反例镜像）。

【覆盖点】
1. ``search`` 收窄且 list == export（Contract / Unregistered 各一）；
2. ``keyword`` 误键静默忽略（导出 == 无参全集，非空，判别力与 BF-268 同构）；
3. RBAC 回归：Contract 读门槛 IsSystemAdmin 不因 search_fields 放宽；
   Unregistered 部门行级隔离（B12）在 search 收窄后仍不越权。

【为何直调 get_export_queryset / filter_queryset(get_queryset)】
与 test_export_filter_scope.py 同理：HTTP 层已由 test_p2_04_export* 覆盖权限与
xlsx 形态；本文件锁**行集语义**，直调钩子可精确断言集合等式。真实 DRF Request
构造（不补属性 stub），保持 filter_queryset 真实取参（BF-262 校准项 2）。
"""

from typing import Any

import pytest
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.assetmanagement.tests.factories import ContractFactory
from apps.assetmanagement.views.contract_view import ContractViewSet
from apps.unregisteredasset.models import UnregisteredAsset
from apps.unregisteredasset.views import UnregisteredAssetViewSet
from apps.usermanagement.models import Department, Employee, EmployeeRole
from core.tests import TEST_PASSWORD


pytestmark = pytest.mark.django_db


_phone_seq = iter(range(870000, 879000))


def _make_auth_user(username: str, role: EmployeeRole, department: Department | None = None) -> tuple[Any, Any]:
    """造 AuthUser + 绑定 Employee，返回 (AuthUser, Employee)。

    与 test_export_filter_scope.py 同构（独立副本避免跨文件耦合）；返回 Employee
    是因为 UnregisteredAsset.discovery_person 指向 Employee（非 AuthUser）。
    """
    from apps.authusermanagement.models import AuthUser

    phone = f"138{next(_phone_seq):08d}"
    user = AuthUser.objects.create_user(auth_username=username, password=TEST_PASSWORD, auth_phone=phone)
    employee = Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}员工",
        employee_department=department,
        role=role,
        employee_phone=phone,
    )
    return user, employee


def _viewset_with_query(view_cls: Any, url: str, user: Any, action: str, query: str = "") -> Any:
    """构造绑定真实 Request 的 ViewSet 实例（action 可选 list / export_excel）。"""
    factory_request = APIRequestFactory().get(f"{url}?{query}" if query else url)
    force_authenticate(factory_request, user=user)
    view = view_cls()
    view.action = action
    view.request = Request(factory_request)
    view.kwargs = {}
    return view


def _list_codes(view_cls: Any, url: str, user: Any, code_field: str, query: str = "") -> set[str]:
    """列表口径行集 = filter_queryset(get_queryset())（list() 的取行语义）。"""
    view = _viewset_with_query(view_cls, url, user, "list", query)
    return set(view.filter_queryset(view.get_queryset()).values_list(code_field, flat=True))


def _export_codes(view_cls: Any, url: str, user: Any, code_field: str, query: str = "") -> set[str]:
    """导出口径行集 = get_export_queryset()（FilteredExportMixin 不变量 1）。"""
    view = _viewset_with_query(view_cls, url, user, "export_excel", query)
    return set(view.get_export_queryset().values_list(code_field, flat=True))


def _make_unregistered(code: str, employee: Any, name: str, location: str = "测试地点") -> UnregisteredAsset:
    return UnregisteredAsset.objects.create(
        unregistered_code=code,
        scenario_type="s1_no_record",
        discovery_date="2024-07-01",
        discovery_location=location,
        discovery_person=employee,
        asset_name=name,
    )


# --------------------------------------------------------------------------
# 1. search 收窄且 list == export
# --------------------------------------------------------------------------


def test_contract_search_narrows_list_and_export_equally(db):
    """Contract：?search= 命中子集，且 list 行集 == export 行集（BF-274 搜索能力新增）。"""
    admin, _ = _make_auth_user("bf274-ct-search", EmployeeRole.SYSTEM_ADMIN)
    ContractFactory.create(contract_name="搜索甲合同", contract_code="CT274A")
    ContractFactory.create(contract_name="搜索乙合同", contract_code="CT274B")

    list_hit = _list_codes(ContractViewSet, "/api/v1/contracts/", admin, "contract_code", "search=搜索甲")
    export_hit = _export_codes(ContractViewSet, "/api/v1/contracts/export/", admin, "contract_code", "search=搜索甲")
    list_all = _list_codes(ContractViewSet, "/api/v1/contracts/", admin, "contract_code")
    export_all = _export_codes(ContractViewSet, "/api/v1/contracts/export/", admin, "contract_code")

    # search 收窄：命中集非空且为真子集
    assert list_hit == {"CT274A"}, f"list search 命中集异常: {list_hit}"
    assert export_hit == {"CT274A"}, f"export search 命中集异常: {export_hit}"
    # list == export（对称收口核心断言）
    assert list_hit == export_hit
    # 只收窄不放大
    assert list_hit <= list_all and export_hit <= export_all
    assert len(list_all) == 2 and len(export_all) == 2


def test_unregistered_search_narrows_list_and_export_equally(db):
    """Unregistered：?search= 命中子集，且 list 行集 == export 行集（BF-274 搜索能力新增）。"""
    admin, employee = _make_auth_user("bf274-unr-search", EmployeeRole.SYSTEM_ADMIN)
    _make_unregistered("UNR-274-A", employee, name="搜索甲设备")
    _make_unregistered("UNR-274-B", employee, name="搜索乙设备")

    list_hit = _list_codes(
        UnregisteredAssetViewSet, "/api/v1/unregistered-assets/", admin, "unregistered_code", "search=搜索甲"
    )
    export_hit = _export_codes(
        UnregisteredAssetViewSet, "/api/v1/unregistered-assets/export/", admin, "unregistered_code", "search=搜索甲"
    )
    list_all = _list_codes(UnregisteredAssetViewSet, "/api/v1/unregistered-assets/", admin, "unregistered_code")
    export_all = _export_codes(
        UnregisteredAssetViewSet, "/api/v1/unregistered-assets/export/", admin, "unregistered_code"
    )

    assert list_hit == {"UNR-274-A"}, f"list search 命中集异常: {list_hit}"
    assert export_hit == {"UNR-274-A"}, f"export search 命中集异常: {export_hit}"
    assert list_hit == export_hit
    assert list_hit <= list_all and export_hit <= export_all
    assert len(list_all) == 2 and len(export_all) == 2


# --------------------------------------------------------------------------
# 2. 误键 keyword 静默忽略反例（与 BF-268 :370-394 镜像）
# --------------------------------------------------------------------------


def test_contract_keyword_key_silently_ignored(db):
    """Contract：?keyword=NO-SUCH → 导出 == 无参全集（非空）——keyword 不被 SearchFilter 消费。"""
    admin, _ = _make_auth_user("bf274-ct-kw", EmployeeRole.SYSTEM_ADMIN)
    ContractFactory.create(contract_name="误键甲合同", contract_code="CT274C")
    ContractFactory.create(contract_name="误键乙合同", contract_code="CT274D")

    kw_codes = _export_codes(
        ContractViewSet, "/api/v1/contracts/export/", admin, "contract_code", "keyword=NO-SUCH-NAME-XYZ"
    )
    plain_codes = _export_codes(ContractViewSet, "/api/v1/contracts/export/", admin, "contract_code")

    # 误键被忽略 → 两集合相等且非空（若被消费则 kw_codes 为空集）
    assert kw_codes == plain_codes
    assert len(kw_codes) > 0, "无参全集应非空"


def test_unregistered_keyword_key_silently_ignored(db):
    """Unregistered：?keyword=NO-SUCH → 导出 == 无参全集（非空）——keyword 不被 SearchFilter 消费。"""
    admin, employee = _make_auth_user("bf274-unr-kw", EmployeeRole.SYSTEM_ADMIN)
    _make_unregistered("UNR-274-C", employee, name="误键甲设备")
    _make_unregistered("UNR-274-D", employee, name="误键乙设备")

    kw_codes = _export_codes(
        UnregisteredAssetViewSet,
        "/api/v1/unregistered-assets/export/",
        admin,
        "unregistered_code",
        "keyword=NO-SUCH-NAME-XYZ",
    )
    plain_codes = _export_codes(
        UnregisteredAssetViewSet, "/api/v1/unregistered-assets/export/", admin, "unregistered_code"
    )

    assert kw_codes == plain_codes
    assert len(kw_codes) > 0, "无参全集应非空"


# --------------------------------------------------------------------------
# 3. RBAC 回归：search_fields 不放宽权限 / 不突破行级隔离
# --------------------------------------------------------------------------


def test_contract_search_does_not_bypass_rbac(db):
    """Contract 读门槛 IsSystemAdmin（BF-127/OP-04）不因 search_fields 放宽：dept_manager 403。"""
    manager, _ = _make_auth_user("bf274-ct-rbac", EmployeeRole.DEPT_MANAGER)
    ContractFactory.create(contract_name="权限甲合同", contract_code="CT274E")

    for action, url in (("list", "/api/v1/contracts/"), ("export_excel", "/api/v1/contracts/export/")):
        factory_request = APIRequestFactory().get(f"{url}?search=权限甲")
        force_authenticate(factory_request, user=manager)
        response = ContractViewSet.as_view({"get": action})(factory_request)
        assert response.status_code == 403, f"{action} 对 dept_manager 应 403，实得 {response.status_code}"


def test_unregistered_search_keeps_dept_isolation(db):
    """Unregistered 部门行级隔离（B12）在 search 收窄后仍不越权：跨部门命中不外泄。"""
    dept_own = Department.objects.create(department_code="D274A", department_name="甲部门")
    dept_other = Department.objects.create(department_code="D274B", department_name="乙部门")
    admin, _ = _make_auth_user("bf274-unr-sys", EmployeeRole.SYSTEM_ADMIN)
    owner, owner_emp = _make_auth_user("bf274-unr-owner", EmployeeRole.ASSET_ADMIN, department=dept_own)
    _outsider, outsider_emp = _make_auth_user("bf274-unr-outsider", EmployeeRole.ASSET_ADMIN, department=dept_other)

    _make_unregistered("UNR-274-E", owner_emp, name="隔离甲设备", location="甲地点")
    _make_unregistered("UNR-274-F", outsider_emp, name="隔离乙设备", location="乙地点")

    # system_admin 全量可见两条
    all_codes = _list_codes(
        UnregisteredAssetViewSet, "/api/v1/unregistered-assets/", admin, "unregistered_code", "search=隔离"
    )
    assert all_codes == {"UNR-274-E", "UNR-274-F"}

    # 甲部门 asset_admin：search 命中集不越权，仅本部门发现人提交的行
    own_list = _list_codes(
        UnregisteredAssetViewSet, "/api/v1/unregistered-assets/", owner, "unregistered_code", "search=隔离"
    )
    own_export = _export_codes(
        UnregisteredAssetViewSet, "/api/v1/unregistered-assets/export/", owner, "unregistered_code", "search=隔离"
    )
    assert own_list == {"UNR-274-E"}, f"甲部门 list 越权: {own_list}"
    assert own_export == {"UNR-274-E"}, f"甲部门 export 越权: {own_export}"
    assert own_list == own_export

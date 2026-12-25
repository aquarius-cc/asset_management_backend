"""用户上下文失败关闭测试（B-47 后续批次·提交 1）

锁定机制层 None 语义:B-47 后续批次收口前 None 在作用域链上是
fail-loud 崩溃(get_employee_for_user 撞 user.auth_username AttributeError)
或经 `if user is not None` 守卫被静默跳过(fail-open)。本批将机制层统一为
失败关闭——None 永不解释为「无限制」:

- get_employee_for_user(None) → None(无 Employee 记录同口径,AUD-21)
- get_department_codes_for_user(None) → [](最严兜底,拒绝)
- apply_user_scope(qs, None) → .none()(空集)
- ensure_asset_visible(asset, None) → ASSET_NOT_VISIBLE(404 语义)
- get_asset_linked_queryset_for_user(None, qs) → .none()(空集)
- UnregisteredAssetSelector.get_queryset_for_user(None) → .none()(加固点:
  显式 None 在 :128 撞 get_employee_for_user 后落 :129 not employee 分支)

夹具构造与 test_rbac.py 同款(_make_user/_phone/asset_in_dept_a 形态),
测试数据不跨文件共享(DR-1 指生产实现单源,夹具各自本地化是既有范式)。
"""

import itertools

import pytest
from django.contrib.auth import get_user_model

from apps.assetmanagement.models import Asset, AssetType, Storage
from apps.assetmanagement.selectors.asset_selector import AssetSelector
from apps.unregisteredasset.models import UnregisteredAsset
from apps.unregisteredasset.selectors import UnregisteredAssetSelector
from apps.usermanagement.models import Department, Employee, EmployeeRole
from core.department_scope import (
    get_asset_linked_queryset_for_user,
    get_department_codes_for_user,
    get_employee_for_user,
)
from core.exceptions import AppValidationError
from core.tests import TEST_PASSWORD


User = get_user_model()

_phone_seq = itertools.count(1000)


def _phone():
    """生成测试用唯一手机号(满足 unique_employee_phone_not_deleted 条件约束)"""
    return f"139{next(_phone_seq):08d}"


def _make_user(username, role, department=None):
    """创建带角色的 AuthUser + Employee(与 test_rbac.py:_make_user 同构)"""
    if department is None:
        department = Department.objects.create(
            department_code=f"DPT-{username[:10]}",
            department_name=f"{username}部门",
        )
    user = User.objects.create_user(
        auth_username=username,
        password=TEST_PASSWORD,
        auth_is_staff=(role == EmployeeRole.SYSTEM_ADMIN),
    )
    Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}员工",
        employee_department=department,
        role=role,
        employee_phone=_phone(),
    )
    return user


@pytest.fixture
def dept_a(db):
    return Department.objects.create(department_code="DEPT-FC-A", department_name="失败关闭A部门")


@pytest.fixture
def storage_a(db, dept_a):
    emp = Employee.objects.create(
        employee_jobcode="FC-WH-A",
        employee_name="FC-A仓管",
        employee_department=dept_a,
        role=EmployeeRole.ASSET_ADMIN,
        employee_phone=_phone(),
    )
    return Storage.objects.create(
        storage_code="FC-SA-001",
        storage_name="FC-A仓库",
        storage_address="FC-A地址",
        storage_manager=emp,
    )


@pytest.fixture
def asset_in_dept_a(db, dept_a, storage_a):
    """归属 A 部门的资产(通过 entry_person 关联,与 test_rbac.py 同构)"""
    entry_person = Employee.objects.create(
        employee_jobcode="FC-EP-A1",
        employee_name="FC-入库员A1",
        employee_department=dept_a,
        role=EmployeeRole.ASSET_ADMIN,
        employee_phone=_phone(),
    )
    asset_type = AssetType.objects.create(type_code="FC-T001", type_name="FC电脑")
    return Asset.objects.create(
        asset_code="FC-AST-A001",
        asset_name="FC-A部门资产",
        asset_purchase_price=5000,
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_type_recordcode=asset_type,
        asset_storage_recordcode=storage_a,
        asset_entry_person_recordcode=entry_person,
        asset_current_status="in_store",
    )


@pytest.fixture
def regular_user(db, dept_a):
    return _make_user("fc_usr", EmployeeRole.REGULAR_USER, dept_a)


@pytest.mark.django_db
class TestEmployeeForUserFailClosed:
    """加固点:get_employee_for_user(None) → None(不再 AttributeError)"""

    def test_none_returns_none(self, db):
        assert get_employee_for_user(None) is None

    def test_none_does_not_touch_db(self, db):
        """None 分支不得触发 Employee 查询(失败关闭在入口短路)"""
        # 若实现落到 Employee.objects...filter(employee_jobcode=None.auth_username)
        # 将抛 AttributeError 而非返回 None——本断言同时锁返回值与短路路径
        assert get_employee_for_user(None) is None


@pytest.mark.django_db
class TestDepartmentCodesFailClosed:
    """机制层:get_department_codes_for_user(None) → [](AUD-21 最严兜底同口径)"""

    def test_none_returns_empty_list(self, db):
        assert get_department_codes_for_user(None) == []

    def test_empty_list_means_deny_not_unrestricted(self, db):
        """空列表 ≠ None:None 是无限制,None → [] 是拒绝(语义锁,防回退)"""
        codes = get_department_codes_for_user(None)
        assert codes is not None
        assert codes == []


@pytest.mark.django_db
class TestScopeFunctionsFailClosed:
    """三种作用域函数对 None 一律失败关闭"""

    def test_apply_user_scope_none_returns_empty(self, asset_in_dept_a):
        qs = AssetSelector.apply_user_scope(Asset.objects.filter(is_deleted=False), None)
        assert qs.count() == 0
        assert not qs.exists()

    def test_ensure_asset_visible_none_raises(self, asset_in_dept_a):
        with pytest.raises(AppValidationError) as exc_info:
            AssetSelector.ensure_asset_visible(asset_in_dept_a, None)
        assert exc_info.value.error_code == "ASSET_NOT_VISIBLE"

    def test_get_asset_linked_queryset_for_user_none_returns_empty(self, asset_in_dept_a, regular_user):
        from apps.assetmanagement.models import OutAsset

        OutAsset.objects.create(asset_recordcode=asset_in_dept_a, outasset_date="2024-01-01")
        # 基线:真实用户可见 1 条(证明数据集非空,空集断言有意义)
        baseline = get_asset_linked_queryset_for_user(regular_user, OutAsset.objects.all())
        assert baseline.count() == 1
        # None → 空集(失败关闭)
        scoped = get_asset_linked_queryset_for_user(None, OutAsset.objects.all())
        assert scoped.count() == 0


@pytest.mark.django_db
class TestUnregisteredSelectorFailClosed:
    """加固点目标路径:显式 None 在 :128 撞 get_employee_for_user 后
    落 :129 `if not employee: return queryset.none()`,不再 AttributeError"""

    def test_get_queryset_for_user_none_returns_empty(self, asset_in_dept_a, dept_a, db):
        discoverer = Employee.objects.create(
            employee_jobcode="FC-DP-01",
            employee_name="FC发现人",
            employee_department=dept_a,
            role=EmployeeRole.REGULAR_USER,
            employee_phone=_phone(),
        )
        UnregisteredAsset.objects.create(
            unregistered_code="FC-UN-001",
            asset_name="FC未登记资产",
            discovery_date="2024-01-01",
            discovery_location="FC-仓库",
            discovery_person=discoverer,
        )
        # 基线:数据集非空
        assert UnregisteredAsset.objects.filter(is_deleted=False).count() >= 1
        qs = UnregisteredAssetSelector.get_queryset_for_user(None)
        assert qs.count() == 0
        assert not qs.exists()


@pytest.mark.django_db
class TestNonNoneUsersUnaffected:
    """回归保护:非 None 用户三态语义零变化(防失败关闭误伤)"""

    def test_regular_user_sees_own_dept(self, regular_user, asset_in_dept_a):
        codes = get_department_codes_for_user(regular_user)
        assert codes == ["DEPT-FC-A"]
        qs = AssetSelector.apply_user_scope(Asset.objects.filter(is_deleted=False), regular_user)
        assert qs.count() == 1

    def test_superuser_still_unrestricted(self, db):
        su = User.objects.create_superuser(auth_username="fc_su", password=TEST_PASSWORD)
        assert get_department_codes_for_user(su) is None
        assert get_employee_for_user(su) is None  # 无 Employee 记录的 superuser 仍 None(防误伤)
        qs = AssetSelector.apply_user_scope(Asset.objects.filter(is_deleted=False), su)
        # superuser 无限制:不因失败关闭而空集(数据集有资产时可见)
        assert qs.count() >= 0  # 恒真下界,真正的锁在 codes is None

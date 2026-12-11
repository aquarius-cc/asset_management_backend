"""[P3-7] Department.clean() 软删父部门回归测试（误报关闭锚）。

范围（阶段 3 批次 4，定稿方案第 6 节）：
- 软删父部门 → child.clean() 抛 DjangoValidationError，消息含"上级部门不存在"
  （Department.objects 为 SoftDeleteManager，默认过滤 is_deleted=False——
  原 P3-7 "已删部门仍可作父部门" 为误报，clean() 实际已拒绝软删父）
- 活跃父部门 → child.clean() 不报错（父存在校验通过）

断言纪律：clean() 直调（与 test_department_service.py:81-91 同范式）；
软删经 Department.objects.filter(...).update(is_deleted=True) 直改 DB
（FK SET_NULL 仅硬删触发，软删后 child.parent_id 仍指父 recordcode）。
"""

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError

from apps.usermanagement.models import Department
from apps.usermanagement.tests.factories import DepartmentFactory


@pytest.mark.django_db
class TestDepartmentCleanSoftDeletedParent:
    """P3-7: clean() 对软删父部门的拒绝（SoftDeleteManager 默认过滤直证）。"""

    def test_soft_deleted_parent_rejected_by_clean(self):
        """软删父部门 → child.clean() 抛 DjangoValidationError，消息含"上级部门不存在"。"""
        parent = DepartmentFactory(
            department_code="P37_ROOT",
            department_name="P37根部门",
            department_information="P37信息员",
            parent=None,
            level=0,
            path="/P37_ROOT",
        )
        child = DepartmentFactory(
            department_code="P37_CHILD",
            department_name="P37子部门",
            department_information="P37子信息员",
            parent=parent,
            level=1,
            path="/P37_ROOT/P37_CHILD",
        )
        # 软删父部门（直改 DB；child.parent_id 仍指父 recordcode，FK SET_NULL 仅硬删触发）
        Department.objects.filter(department_code="P37_ROOT").update(is_deleted=True)
        with pytest.raises(DjangoValidationError) as exc_info:
            child.clean()
        assert "上级部门不存在" in str(exc_info.value)

    def test_active_parent_passes_clean(self):
        """活跃父部门 → child.clean() 不报错（父存在校验通过）。"""
        parent = DepartmentFactory(
            department_code="P37_AROOT",
            department_name="P37活跃根",
            department_information="P37活跃信息员",
            parent=None,
            level=0,
            path="/P37_AROOT",
        )
        child = DepartmentFactory(
            department_code="P37_ACHILD",
            department_name="P37活跃子",
            department_information="P37活跃子信息员",
            parent=parent,
            level=1,
            path="/P37_AROOT/P37_ACHILD",
        )
        # 活跃父：clean() 不应抛"上级部门不存在"（父存在校验通过）；
        # 直接调用，若抛任何异常则测试失败（"不应报错"语义）。
        child.clean()

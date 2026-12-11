"""用户管理模块共享常量（DR-1：业务规则单一实现）。"""

# 部门更新接口白名单：Serializer 只读补集与 Service 写入集合共用
DEPARTMENT_UPDATE_ALLOWED_FIELDS = (
    "department_name",
    "department_information",
    "sort_order",
)

# 员工更新接口白名单：EmployeeUpdateSerializer 可写字段同源（DR-1）。
# 受保护字段（role/auth_user/employee_jobcode/recordcode）不在白名单，
# 视图传入即忽略（P3-14：employee_view.py 直写 perform_update 收口）。
EMPLOYEE_UPDATE_ALLOWED_FIELDS = (
    "employee_name",
    "employee_status",
    "employee_department",
    "employee_phone",
    "employee_location",
    "employee_description",
    "sort_order",
)

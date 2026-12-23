"""BF-250 发现 4: EmployeeDetailSerializer 全字段只读守卫。

背景: 原 Meta 用 fields="__all__" 且 read_only_fields 仅覆盖 4 个字段,
role / auth_user / is_deleted / is_active 等敏感字段可写 —— 当前全仓
引用均为响应序列化(无 data= 写路径), 无实际越权, 但一旦误用于写路径
即成提权面(「未上膛的枪」, OP-11 先例口径)。

本测试锁定三项不变量:
1. Meta.fields 为 19 字段显式 list, 与 api-schema-baseline.json EmployeeDetail
   properties 逐字同序(防字段集/顺序漂移破坏响应契约);
2. Meta.read_only_fields == Meta.fields(全字段只读);
3. 写路径防误用: 输入 role/is_deleted/auth_user 等敏感字段后
   is_valid() 通过但 validated_data 为空(全部被 read_only 吞掉)。

先红后绿(CT-4): 补丁前 fields="__all__" 为 str 且敏感字段可写 → 红;
补丁后显式白名单 + 全只读 → 绿。
"""

from __future__ import annotations

import pytest

from apps.usermanagement.employee_serializers import EmployeeDetailSerializer


#: 与 api-schema-baseline.json EmployeeDetail.properties 逐字同序的 19 字段基线。
#: 顺序即响应契约: 任何增删/乱序都会造成 schema 漂移, 本列表为唯一事实源快照。
EXPECTED_DETAIL_FIELDS: list[str] = [
    "id",
    "employee_department_code",
    "employee_department_name",
    "employee_department_level",
    "created_at",
    "updated_at",
    "recordcode",
    "is_active",
    "is_deleted",
    "employee_jobcode",
    "employee_name",
    "role",
    "employee_status",
    "employee_phone",
    "employee_location",
    "employee_description",
    "sort_order",
    "employee_department",
    "auth_user",
]


def test_meta_fields_is_explicit_19_field_list_in_baseline_order() -> None:
    """Meta.fields 必须是 19 字段显式 list(禁 "__all__" str), 与基线逐字同序。"""
    fields = EmployeeDetailSerializer.Meta.fields
    assert isinstance(fields, list), (
        f"Meta.fields 必须为显式 list, 当前为 {type(__import__('builtins').__name__)}: {fields!r};"
        ' fields="__all__"(str) 与 read_only_fields = fields 混用会触发 DRF TypeError(BF-250 风险点 1)。'
    )
    assert fields == EXPECTED_DETAIL_FIELDS, (
        f"Meta.fields 与基线 19 字段序不一致:\n实际: {fields}\n基线: {EXPECTED_DETAIL_FIELDS}"
    )


def test_meta_read_only_fields_covers_all_fields() -> None:
    """Meta.read_only_fields 必须 == Meta.fields(全字段只读, OP-11 兜底口径)。"""
    assert EmployeeDetailSerializer.Meta.read_only_fields == EmployeeDetailSerializer.Meta.fields, (
        "read_only_fields 未覆盖全部 fields —— 敏感字段(role/auth_user/is_deleted 等)"
        " 在误用于写路径时可直写(BF-250 发现 4)。"
    )


def test_all_19_fields_are_read_only_at_instance_level() -> None:
    """实例化后 19 个字段的 field.read_only 必须全部为 True。"""
    serializer = EmployeeDetailSerializer()
    field_names = list(serializer.fields.keys())
    assert field_names == EXPECTED_DETAIL_FIELDS, (
        f"实例字段集与基线不一致:\n实际: {field_names}\n基线: {EXPECTED_DETAIL_FIELDS}"
    )
    writable = [name for name, field in serializer.fields.items() if not field.read_only]
    assert writable == [], f"以下字段仍可写(应全只读): {writable}"


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"role": "system_admin"}, id="role-escalation"),
        pytest.param({"is_deleted": True}, id="force-soft-delete"),
        pytest.param({"is_active": False}, id="disable-account"),
        pytest.param({"auth_user": None}, id="unbind-auth-user"),
        pytest.param(
            {"role": "system_admin", "is_deleted": True, "is_active": False, "auth_user": None},
            id="multi-sensitive-combination",
        ),
    ],
)
def test_write_path_misuse_yields_empty_validated_data(payload: dict) -> None:
    """写路径防误用: 敏感字段输入被全只读吞掉, validated_data 恒空。

    is_valid() 为 True(字段在 Meta.fields 白名单内, 无未知字段 400),
    但 validated_data == {} —— 即便未来误将此序列化器接上 data= 写路径,
    也无法篡改任何字段。
    """
    serializer = EmployeeDetailSerializer(data=payload)
    assert serializer.is_valid(), f"只读字段输入不应触发校验错误: {serializer.errors}"
    assert serializer.validated_data == {}, f"validated_data 非空, 存在可写提权面: {dict(serializer.validated_data)}"

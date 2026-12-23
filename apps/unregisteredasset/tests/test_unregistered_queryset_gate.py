"""【MA-12 同类闸门】UnregisteredAssetViewSet 类属性死闸门治理回归。

约束：类属性 queryset 必须为空集闸门（防止未来旁路误用 self.queryset 绕过
get_queryset()/B12 行级隔离）；get_queryset() 为取行唯一入口，行为不变。
形态对齐 test_employee_queryset_gate.py（APIRequestFactory + superuser）。
"""

from rest_framework.test import APIRequestFactory

from apps.authusermanagement.tests.factories import SuperUserFactory
from apps.unregisteredasset.models import UnregisteredAsset
from apps.unregisteredasset.views import UnregisteredAssetViewSet
from core.tests import TEST_PASSWORD


def test_queryset_gate_and_single_entry(db, unregistered_asset_s1):
    """库内有行时：类属性闸门取不到行（修复前为真实全量 qs，此处先红），
    get_queryset() 仍是真实取行口径（superuser 视角 = 全量，selectors 规则1）。"""
    assert UnregisteredAsset.objects.exists()
    assert not UnregisteredAssetViewSet.queryset.exists()
    superuser = SuperUserFactory.create(
        auth_username="unreg_gate_admin", password=TEST_PASSWORD, auth_phone="13800000002"
    )
    request = APIRequestFactory().get("/")
    request.user = superuser
    view = UnregisteredAssetViewSet(action_map={})
    view.action = "list"
    view.request = request
    assert view.get_queryset().exists()

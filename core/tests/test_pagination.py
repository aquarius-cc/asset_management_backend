"""[阶段6 R4] CustomPageNumberPagination 死码守卫 + 行为保留（CT-4 回归锚）。

断言纪律：
- (a) 死码不回潮：无参请求分页后，DRF Request 上不得出现 _full_path 私有属性；
- (b) 行为保留：删死码后分页仍正确（page/total_pages/next 链接），不依赖 _full_path。
"""

import pytest
from rest_framework.test import APIRequestFactory

from core.pagination import CustomPageNumberPagination


factory = APIRequestFactory()


@pytest.mark.django_db
class TestCustomPageNumberPagination:
    """R4 死码守卫：_full_path 赋值已删除，分页行为不变。"""

    def test_paginate_writes_no_private_full_path(self):
        """(a) 死码不回潮：paginate_queryset 不写任何 _ 私有属性。"""
        from rest_framework.request import Request

        req = Request(factory.get("/api/x/"))
        pag = CustomPageNumberPagination()
        pag.paginate_queryset(list(range(25)), req)
        assert not hasattr(req, "_full_path"), "死码 _full_path 赋值回潮，分页过程不得写私有属性"

    def test_pagination_behavior_preserved_after_dead_code_removal(self):
        """(b) 行为保留：无参请求默认 page=1，total_pages 正确，next 含 page=2。"""
        from rest_framework.request import Request

        req = Request(factory.get("/api/x/"))
        pag = CustomPageNumberPagination()
        pag.paginate_queryset(list(range(25)), req)
        body = pag.get_paginated_response([]).data["data"]
        assert body["page"] == 1
        assert body["total_pages"] == 2
        assert body["next"] and "page=2" in body["next"]

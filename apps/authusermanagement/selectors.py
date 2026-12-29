"""
认证管理查询层

提供用户数据的查询方法
"""

from django.db.models import Q, QuerySet

from apps.authusermanagement.models import AuthUser


class AuthUserSelector:
    """
    认证用户查询选择器

    提供用户数据的查询方法
    """

    @staticmethod
    def get_user_by_username(auth_username: str) -> AuthUser | None:
        """
        通过用户名获取激活用户

        【软删除兼容】只查询 auth_is_active=True 的用户
        原因:auth_username 改为条件唯一后,可能存在同名禁用用户

        Args:
            auth_username: 用户名

        Returns:
            Optional[AuthUser]: 用户实例或None
        """
        try:
            return AuthUser.objects.get(auth_username=auth_username, auth_is_active=True)
        except AuthUser.DoesNotExist:
            return None

    @staticmethod
    def get_user_by_id(auth_id: int) -> AuthUser | None:
        """
        通过用户ID获取用户

        Args:
            auth_id: 用户ID

        Returns:
            Optional[AuthUser]: 用户实例或None
        """
        try:
            return AuthUser.objects.get(auth_id=auth_id)
        except AuthUser.DoesNotExist:
            return None

    @staticmethod
    def get_by_username_including_inactive(auth_username: str) -> AuthUser | None:
        """【BF-260 6-3 残余】按工号取用户（含禁用，保留 .get() 形态——同名多条 MultipleObjectsReturned 上抛是原行为）"""
        try:
            return AuthUser.objects.get(auth_username=auth_username)
        except AuthUser.DoesNotExist:
            return None

    @staticmethod
    def list_active_users() -> QuerySet[AuthUser]:
        """
        获取所有激活用户

        Returns:
            QuerySet[AuthUser]: 激活用户查询集
        """
        return AuthUser.objects.filter(auth_is_active=True)

    @staticmethod
    def list_all_users(search: str | None = None) -> QuerySet[AuthUser]:
        """
        获取所有用户（[批次1/S3 search 启用] 支持关键词过滤）

        [批次1/S3 search 启用] search 门面参数由 views.list 透传（此前 baseline 仅
        声明而运行时从不消费——list() 绕过 filter_queryset 且全 app 无 search_fields）。
        DR-3 收敛：icontains 跨字段 OR，字段集对齐 admin.py 检索面；
        空白/缺失 = 不过滤（strip 归一）。

        Args:
            search: 搜索关键词（可选）

        Returns:
            QuerySet[AuthUser]: 用户查询集
        """
        queryset = AuthUser.objects.all()
        keyword = search.strip() if search else ""
        if keyword:
            queryset = queryset.filter(
                Q(auth_username__icontains=keyword) | Q(email__icontains=keyword) | Q(auth_phone__icontains=keyword)
            )
        return queryset

    @staticmethod
    def get_user_by_email(email: str) -> AuthUser | None:
        """
        通过邮箱获取激活用户

        【软删除兼容】只查询 auth_is_active=True 的用户
        原因:email 改为条件唯一后,可能存在相同邮箱的禁用用户

        Args:
            email: 邮箱地址

        Returns:
            Optional[AuthUser]: 用户实例或None
        """
        try:
            return AuthUser.objects.get(email=email, auth_is_active=True)
        except AuthUser.DoesNotExist:
            return None

    # 【AGENTS 规范 - P2-02】以下 exists 方法供 AuthService.register_user 使用,
    # 避免 Service 层直接调用 AuthUser.objects.filter(...).exists()

    @staticmethod
    def exists_by_username(auth_username: str) -> bool:
        """
        检查用户名是否已被激活用户使用

        【AGENTS 规范 - P2-02】供 AuthService.register_user 使用
        【软删除兼容】只检查 auth_is_active=True 的用户
        原因:禁用的用户名可以重新注册

        Args:
            auth_username: 用户名

        Returns:
            bool: 用户名是否已被激活用户使用
        """
        return AuthUser.objects.filter(auth_username=auth_username, auth_is_active=True).exists()

    @staticmethod
    def exists_by_email(email: str) -> bool:
        """
        检查邮箱是否已被激活用户使用

        【AGENTS 规范 - P2-02】供 AuthService.register_user 使用
        【软删除兼容】只检查 auth_is_active=True 的用户
        原因:禁用的邮箱可以重新注册

        Args:
            email: 邮箱地址

        Returns:
            bool: 邮箱是否已被激活用户使用
        """
        return AuthUser.objects.filter(email=email, auth_is_active=True).exists()

    @staticmethod
    def exists_by_phone(auth_phone: str) -> bool:
        """
        检查手机号是否已被激活用户使用

        【AGENTS 规范 - P2-02】供 AuthService.register_user 使用
        【软删除兼容】只检查 auth_is_active=True 的用户
        原因:禁用的手机号可以重新注册

        Args:
            auth_phone: 手机号

        Returns:
            bool: 手机号是否已被激活用户使用
        """
        return AuthUser.objects.filter(auth_phone=auth_phone, auth_is_active=True).exists()

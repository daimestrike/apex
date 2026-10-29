"""Роли сотрудников. Доступ к каталогу и настройкам выдаётся ролью, а не всем менеджерам (FR11)."""
from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied

MANAGER = "Менеджер"
SENIOR = "Старший менеджер"
CONTENT = "Контент-менеджер"
ADMIN = "Администратор"
ROLES = [MANAGER, SENIOR, CONTENT, ADMIN]


def roles(user):
    if not user.is_authenticated or not user.is_staff:
        return set()
    if user.is_superuser:
        return set(ROLES)
    cached = getattr(user, "_apex_roles", None)
    if cached is None:
        cached = set(user.groups.values_list("name", flat=True))
        user._apex_roles = cached
    return cached


def can_sales(user):
    return bool(roles(user) & {MANAGER, SENIOR, ADMIN})


def can_prices(user):
    """Изменение цен в заказе, возвраты."""
    return bool(roles(user) & {SENIOR, ADMIN})


def can_content(user):
    return bool(roles(user) & {CONTENT, ADMIN})


def can_admin(user):
    return ADMIN in roles(user)


CHECKS = {"staff": lambda u: bool(roles(u)), "sales": can_sales, "prices": can_prices,
          "content": can_content, "admin": can_admin}


def require(check="staff"):
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if not CHECKS[check](request.user):
                raise PermissionDenied("Недостаточно прав для этого раздела")
            return view(request, *args, **kwargs)

        return wrapper

    return decorator


def context(user):
    ctx = {
        "can_sales": can_sales(user), "can_prices": can_prices(user),
        "can_content": can_content(user), "can_admin": can_admin(user),
    }
    if ctx["can_sales"]:
        from crm.dashboard import sidebar_counters

        ctx["counters"] = sidebar_counters()
    return ctx

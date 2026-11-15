from django.utils.functional import SimpleLazyObject


def shop(request):
    # Импорт внутри: контекст-процессор грузится до готовности приложений.
    from core.models import ShopSettings
    from core.services import current_city
    from orders.cart import cart_count
    from customers.services import active_car, get_customer

    customer = get_customer(request)
    if request.path.startswith("/crm/"):
        from crm.permissions import context as crm_context

        return {"shop": ShopSettings.get(), "perms_crm": crm_context(request.user)}
    return {
        "shop": ShopSettings.get(),
        "current_city": current_city(request),
        "cart_count": cart_count(request),
        "active_car": active_car(request),
        "current_customer": customer,
        "unread_notifications": customer.notifications.filter(read_at__isnull=True).count() if customer else 0,
        "city_conflict": request.session.get("city_conflict"),
        "nav_menu": SimpleLazyObject(_nav_menu),
    }


def _nav_menu():
    """Выпадающие меню шапки: разделы каталога и марки. Считается, только если шаблон к нему обратился."""
    from catalog.models import Category, Section
    from cars.selection import picker_brands

    categories = list(Category.objects.filter(is_active=True))
    return {
        "parts": [c for c in categories if c.section == Section.PARTS],
        "bodykit": [c for c in categories if c.section == Section.BODYKIT],
        "brands": list(picker_brands()),
    }

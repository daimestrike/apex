from urllib.parse import urlencode

from django import template

from core.services import format_phone, format_rub

register = template.Library()


@register.filter
def rub(value):
    return format_rub(value)


@register.filter
def rub_input(value):
    """Копейки → рубли для поля формы."""
    if value is None:
        return ""
    rub_, kop = divmod(int(value), 100)
    return f"{rub_}.{kop:02d}" if kop else str(rub_)


@register.filter
def phone(value):
    return format_phone(value)


@register.simple_tag(takes_context=True)
def qs(context, **kwargs):
    """Текущий querystring с заменой параметров: {% qs page=2 %}. Пустое значение удаляет параметр."""
    params = context["request"].GET.copy()
    for key, value in kwargs.items():
        if value in (None, ""):
            params.pop(key, None)
        else:
            params[key] = value
    encoded = params.urlencode()
    return f"?{encoded}" if encoded else "?"


@register.simple_tag
def car_qs(selection, **extra):
    data = selection.params() if selection else {}
    data.update({k: v for k, v in extra.items() if v not in (None, "")})
    return f"?{urlencode(data)}" if data else ""


@register.filter
def get_item(mapping, key):
    try:
        return mapping.get(key)
    except AttributeError:
        return None


@register.filter
def plural(n, forms):
    """{{ n|plural:"товар,товара,товаров" }}"""
    one, few, many = forms.split(",")
    n = abs(int(n or 0))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


@register.filter
def km(value):
    """45000 → «45 000 км» (неразрывные пробелы)."""
    if value in (None, ""):
        return ""
    return f"{int(value):,}".replace(",", "\u00a0") + "\u00a0км"


@register.filter
def compat_class(status):
    return {
        "confirmed": "ok", "universal": "ok", "needs_check": "warn", "not_fit": "bad", "unknown": "muted",
    }.get(status, "muted")


@register.filter
def staff_name(user, empty="—"):
    if user is None:
        return empty
    return user.first_name or user.username


@register.filter
def nbhyphen(value):
    """Неразрывный дефис: «Mercedes-Benz E-Class» не переносится посередине слова."""
    return str(value).replace("-", "‑")

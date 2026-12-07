from django.contrib.sitemaps import Sitemap
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from catalog.models import Category, Product
from core.models import City, DeliveryTariff
from customers.services import get_customer


def _safe_next(request, fallback="/"):
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return nxt
    return fallback


def city_select(request):
    if request.method == "POST":
        try:
            city_id = int(request.POST.get("city"))
        except (TypeError, ValueError):
            city_id = None
        city = City.objects.filter(pk=city_id, is_active=True).first() if city_id else None
        if city:
            request.session["city_id"] = city.pk
            request.session.pop("city_conflict", None)
            customer = get_customer(request)
            if customer and request.POST.get("save_profile"):
                customer.city = city
                customer.save(update_fields=["city"])
        return redirect(_safe_next(request))
    return render(request, "core/city.html", {"cities": City.objects.filter(is_active=True), "next": _safe_next(request)})


@require_POST
def city_resolve(request):
    """Клиент явно выбирает город после входа: город сессии или профиля."""
    conflict = request.session.pop("city_conflict", None)
    if conflict:
        choice = request.POST.get("choice")
        customer = get_customer(request)
        if choice == "session" and customer:
            customer.city_id = conflict["session_id"]
            customer.save(update_fields=["city"])
        elif choice == "profile":
            request.session["city_id"] = conflict["profile_id"]
    return redirect(_safe_next(request))


def about(request):
    return render(request, "core/about.html")


def delivery(request):
    tariffs = DeliveryTariff.objects.filter(is_active=True, city__is_active=True).select_related("city")
    return render(request, "core/delivery.html", {"tariffs": tariffs})


def returns(request):
    return render(request, "core/returns.html")


def _docs_context():
    from datetime import date
    from urllib.parse import urlsplit

    from django.conf import settings

    from core.consent import PD_DOCS_VERSION

    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]
    d = date.fromisoformat(PD_DOCS_VERSION)
    return {"docs_date": f"{d.day} {months[d.month - 1]} {d.year} года",
            "site_host": urlsplit(settings.SITE_URL).hostname or "сайта"}


def privacy(request):
    return render(request, "core/privacy.html", _docs_context())


def pd_consent(request):
    return render(request, "core/pd_consent.html", _docs_context())


def robots(request):
    lines = [
        "User-agent: *",
        "Disallow: /cart/", "Disallow: /checkout/", "Disallow: /account/", "Disallow: /crm/",
        "Disallow: /search/", "Disallow: /order/", "Disallow: /pay/", "Disallow: /*?",
        f"Sitemap: {request.build_absolute_uri(reverse('sitemap'))}",
    ]
    return HttpResponse("\n".join(lines) + "\n", content_type="text/plain")


class ProductSitemap(Sitemap):
    changefreq = "weekly"

    def items(self):
        return Product.objects.published().order_by("pk")

    def lastmod(self, obj):
        return obj.updated


class CategorySitemap(Sitemap):
    changefreq = "weekly"

    def items(self):
        return Category.objects.filter(is_active=True)


class StaticSitemap(Sitemap):
    def items(self):
        return ["home", "parts", "bodykit", "sale", "car_picker", "partners", "about", "delivery", "returns", "privacy", "pd_consent"]

    def location(self, item):
        return reverse(item)


SITEMAPS = {"static": StaticSitemap, "categories": CategorySitemap, "products": ProductSitemap}


def healthz(request):
    """Проверка для мониторинга и балансировщика: приложение отвечает и база доступна. Без сессий и cookies."""
    from django.db import connection
    from django.http import JsonResponse

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:  # noqa: BLE001 — база недоступна — балансировщик снимет сервер с раздачи
        return JsonResponse({"status": "error", "db": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


def handler404(request, exception=None):
    return render(request, "404.html", status=404)

from django.contrib import messages
from django.shortcuts import redirect, render

from cars import selection as car_selection
from cars.models import selectable_versions
from catalog.models import Compatibility, Product
from catalog.services import COMPAT_LABELS, compat_for
from core.consent import record_consent
from core.services import current_city, queue_email, rate_limited, track
from crm import telegram
from crm.forms_public import LeadForm, PartnerForm
from crm.models import Lead, LeadPhoto
from customers.services import get_customer


# Варианты заявки: заголовок страницы, подсказка к задаче и короткое описание для карточки выбора.
LEAD_KINDS = {
    Lead.Kind.SELECTION: {"title": "Подбор с менеджером", "card": "Подберём детали под вашу машину",
                          "lead": "Опишите машину и что хотите изменить — менеджер подберёт детали и пришлёт варианты.",
                          "task": "Например: хочу агрессивный передний бампер и диски R20",
                          "ask": "Что хотите изменить или какую деталь ищете"},
    Lead.Kind.COMPAT: {"title": "Проверка совместимости", "card": "Подойдёт ли деталь к машине",
                       "lead": "Укажите машину — менеджер сверит деталь с вашей комплектацией и ответит, подойдёт ли она.",
                       "task": "Например: есть ли у меня парктроники, нужна ли доработка бампера",
                       "ask": "Что важно проверить"},
    Lead.Kind.PRICE: {"title": "Запрос цены", "card": "Цена и срок под заказ",
                      "lead": "Рассчитаем стоимость и срок поставки — с доставкой до вашего города.",
                      "task": "Например: нужна в цвет кузова, сколько займёт доставка",
                      "ask": "Что рассчитать"},
    Lead.Kind.INSTALL: {"title": "Установка", "card": "Покраска и установка у партнёров",
                        "lead": "Подберём сервис рядом с вами, согласуем покраску, дату и стоимость работ.",
                        "task": "Например: установить обвес и покрасить в цвет кузова",
                        "ask": "Что нужно сделать"},
}


def lead_form(request):
    customer = get_customer(request)
    selection = car_selection.from_request(request)
    sku = request.GET.get("sku", "")
    product = Product.objects.filter(sku=sku).first() if sku else None
    initial = {
        "kind": request.GET.get("kind") if request.GET.get("kind") in Lead.Kind.values else Lead.Kind.SELECTION,
        "sku": sku,
        "source_url": request.META.get("HTTP_REFERER", "")[:500],
        "version": selection.version if selection and selection.is_exact else None,
    }
    # Из пустого поиска: запрос покупателя сразу попадает в описание задачи.
    looked_for = request.GET.get("q", "").strip()[:200]
    if looked_for:
        initial["task"] = f"Ищу: {looked_for}"
    if customer:
        initial.update(name=customer.name, phone=customer.phone, email=customer.email, city=customer.city)
    # Город из шапки сайта, если клиент его уже выбрал.
    initial["city"] = current_city(request) or initial.get("city")
    files = request.FILES.getlist("photos") if request.method == "POST" else []
    form = LeadForm(request.POST or None, request.FILES or None, initial=initial, files_list=files)
    if request.method == "POST" and form.is_valid():
        if rate_limited(request, "lead"):
            messages.error(request, "Слишком много заявок подряд — попробуйте позже или позвоните нам")
            return redirect("lead_form")
        data = form.cleaned_data
        attribution = request.session.get("attribution", {})
        product = Product.objects.filter(sku=data.get("sku")).first() if data.get("sku") else None
        lead = Lead.objects.create(
            kind=data["kind"], customer=customer, name=data["name"], phone=data["phone"], email=data.get("email", ""),
            city=data.get("city"), version=data.get("version"), car_text=data.get("car_text", ""), task=data["task"],
            desired_date=data.get("desired_date", ""), product=product, sku=data.get("sku", ""),
            source_url=data.get("source_url", ""), utm_source=attribution.get("utm_source", ""),
            utm_campaign=attribution.get("utm_campaign", ""), landing_url=attribution.get("landing_url", ""),
        )
        record_consent(request, lead, "lead")
        for f in files:
            LeadPhoto.objects.create(lead=lead, image=f)
        telegram.notify_lead(lead)
        track(request, "lead_created", sku=lead.sku, lead_id=lead.pk, kind=lead.kind)
        queue_email(lead.email, f"Заявка #{lead.pk} принята", "Мы получили вашу заявку и скоро свяжемся.",
                    related=f"lead:{lead.pk}")
        return render(request, "crm/public/lead_done.html", {"lead": lead})
    if request.method == "POST":
        # После ошибки подборщик показывает машину из отправленной формы, а не из сессии.
        version = form.cleaned_data.get("version") if hasattr(form, "cleaned_data") else None
        selection = car_selection.from_params({"ver": version.pk}, public=False) if version else None
    # На странице — только опубликованный товар: по артикулу в адресе не должен открываться черновик.
    shown = Product.objects.published().filter(pk=product.pk).prefetch_related("images", "compatibility").first() if product else None
    compat = compat_for(shown, selection) if shown else None
    fits = []
    if shown:
        fits = list(selectable_versions().filter(
            compatibility__product=shown, compatibility__status__in=Compatibility.LISTED,
        ).select_related("body__model__brand").distinct()[:6])
    return render(request, "crm/public/lead_form.html", {
        "form": form, "product": shown, "selection": selection, "brands": car_selection.picker_brands(),
        "compat": compat, "compat_label": COMPAT_LABELS.get(compat["status"]) if compat else "", "fits": fits,
        "kinds": [{"value": value, **LEAD_KINDS[value]} for value in Lead.Kind.values],
        "kind": LEAD_KINDS.get(form["kind"].value(), LEAD_KINDS[Lead.Kind.SELECTION]), "kind_value": form["kind"].value(),
        "hide_car_chip": True,
    })


def partners(request):
    form = PartnerForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if rate_limited(request, "partner"):
            messages.error(request, "Слишком много заявок подряд — попробуйте позже")
            return redirect("partners")
        app = form.save(commit=False)
        app.customer = get_customer(request)
        app.save()
        record_consent(request, app, "partner")
        telegram.notify_partner(app)
        queue_email(app.email, "Заявка на сотрудничество принята",
                    "Спасибо! Менеджер рассмотрит заявку и свяжется с вами.", related=f"partner:{app.pk}")
        track(request, "partner_application")
        return render(request, "crm/public/partner_done.html", {"app": app})
    return render(request, "crm/public/partners.html", {"form": form})

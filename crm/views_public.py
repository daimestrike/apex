from django.contrib import messages
from django.core.cache import cache
from django.shortcuts import redirect, render

from cars import selection as car_selection
from catalog.models import Product
from core.services import queue_email, track, visitor_id
from crm.forms_public import LeadForm, PartnerForm
from crm.models import Lead, LeadPhoto
from customers.services import get_customer


def _rate_limited(request, key, limit=5, window=600):
    """Ограничение частоты форм: не больше limit отправок за окно с одного посетителя."""
    cache_key = f"rl:{key}:{visitor_id(request)}"
    count = cache.get(cache_key, 0)
    if count >= limit:
        return True
    cache.set(cache_key, count + 1, window)
    return False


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
    if customer:
        initial.update(name=customer.name, phone=customer.phone, email=customer.email, city=customer.city)
    files = request.FILES.getlist("photos") if request.method == "POST" else []
    form = LeadForm(request.POST or None, request.FILES or None, initial=initial, files_list=files)
    if request.method == "POST" and form.is_valid():
        if _rate_limited(request, "lead"):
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
        for f in files:
            LeadPhoto.objects.create(lead=lead, image=f)
        track(request, "lead_created", sku=lead.sku, lead_id=lead.pk, kind=lead.kind)
        queue_email(lead.email, f"Заявка #{lead.pk} принята", "Мы получили вашу заявку и скоро свяжемся.",
                    related=f"lead:{lead.pk}")
        return render(request, "crm/public/lead_done.html", {"lead": lead})
    return render(request, "crm/public/lead_form.html", {
        "form": form, "product": product, "selection": selection, "brands": car_selection.picker_brands(),
    })


def partners(request):
    form = PartnerForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if _rate_limited(request, "partner"):
            messages.error(request, "Слишком много заявок подряд — попробуйте позже")
            return redirect("partners")
        app = form.save(commit=False)
        app.customer = get_customer(request)
        app.save()
        queue_email(app.email, "Заявка на сотрудничество принята",
                    "Спасибо! Менеджер рассмотрит заявку и свяжется с вами.", related=f"partner:{app.pk}")
        track(request, "partner_application")
        return render(request, "crm/public/partner_done.html", {"app": app})
    return render(request, "crm/public/partners.html", {"form": form})

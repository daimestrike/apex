"""Проекты тюнинга в гаражах клиентов: что люди собирают под свои машины, но ещё не заказали."""
from django.contrib import messages
from django.db.models import Max, Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from core.services import audit
from crm.dashboard import CLOSED_LEADS
from crm.models import Lead
from crm.permissions import require
from customers.garage import project_brief, project_lead
from customers.models import GarageCar, ProjectItem


def projects_queryset():
    return (GarageCar.objects.filter(project__isnull=False).distinct()
            .select_related("customer", "version__body__model__brand")
            .annotate(last_added=Max("project__added"))
            .prefetch_related(
                Prefetch("project", queryset=ProjectItem.objects.select_related("product")),
                Prefetch("leads", queryset=Lead.objects.exclude(status__in=CLOSED_LEADS).select_related("assignee")
                         .order_by("-created"), to_attr="open_leads"),
            ))


def client_garage(customer):
    """Машины клиента для карточки в CRM: проект, открытое обращение по нему и последние записи истории."""
    cars = (customer.cars.select_related("version__body__model__brand")
            .prefetch_related(
                Prefetch("project", queryset=ProjectItem.objects.select_related("product")),
                Prefetch("leads", queryset=Lead.objects.exclude(status__in=CLOSED_LEADS).order_by("-created"),
                         to_attr="open_leads"),
                "log",
            ))
    return [{"car": car, "brief": project_brief(car), "lead": car.open_leads[0] if car.open_leads else None,
             "log": list(car.log.all())[:3]} for car in cars]


@require("sales")
def projects(request):
    qs = projects_queryset()
    q = request.GET.get("q", "").strip()
    if q:
        digits = "".join(ch for ch in q if ch.isdigit())
        match = Q(customer__name__icontains=q) | Q(customer__email__icontains=q) | Q(version__body__code__icontains=q)
        if len(digits) >= 4:
            match |= Q(customer__phone__contains=digits[-10:])
        qs = qs.filter(match)
    rows = []
    for car in qs.order_by("-last_added")[:200]:
        rows.append({"car": car, "brief": project_brief(car), "lead": car.open_leads[0] if car.open_leads else None})
    state = request.GET.get("state", "")
    counts = {"all": len(rows), "free": sum(1 for r in rows if not r["lead"])}
    if state == "free":
        rows = [r for r in rows if not r["lead"]]
    elif state == "lead":
        rows = [r for r in rows if r["lead"]]
    if request.GET.get("sort") == "total":
        rows.sort(key=lambda r: r["brief"]["total"], reverse=True)
    return render(request, "crm/projects.html", {
        "rows": rows, "q": q, "state": state, "sort": request.GET.get("sort", ""), "counts": counts,
        "pipeline_total": sum(r["brief"]["total"] for r in rows),
    })


@require("sales")
@require_POST
def project_to_lead(request, pk):
    """Менеджер сам берёт проект в работу: обращение на себя, этап «Подбор и уточнение»."""
    car = get_object_or_404(GarageCar.objects.select_related("customer", "version__body__model__brand"), pk=pk)
    if not car.project.exists():
        messages.error(request, "Проект уже пуст — клиент отправил его в корзину или очистил.")
        return redirect("crm:projects")
    lead = car.leads.exclude(status__in=CLOSED_LEADS).order_by("-created").first()
    if lead:
        messages.info(request, f"По этому проекту уже есть обращение #{lead.pk}")
        return redirect("crm:lead", pk=lead.pk)
    lead, _ = project_lead(car, car.customer.phone, actor=request.user)
    lead.assignee = request.user
    lead.status = Lead.Status.IN_PROGRESS
    lead.next_action_note = "Связаться с клиентом по проекту"
    lead.save(update_fields=["assignee", "status", "next_action_note", "updated"])
    audit(lead, "claimed", "Менеджер взял проект из гаража в работу", request.user)
    messages.success(request, f"Обращение #{lead.pk} по проекту {car.title} — на вас")
    return redirect("crm:lead", pk=lead.pk)

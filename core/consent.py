"""Согласие на обработку персональных данных (152-ФЗ, ст. 9).

Согласие даётся отдельной галочкой, не отмеченной заранее, и оформлено отдельным документом от политики.
Факт согласия записывается в журнал действий: какая форма, редакция документов, IP и браузер.
"""
from django import forms

from core.services import audit

# Редакция политики и текста согласия. Меняйте при правке документов — в журнале будет видно,
# с какой редакцией согласился человек.
PD_DOCS_VERSION = "2026-11-22"

PURPOSES = {
    "order": "оформление заказа",
    "lead": "заявка менеджеру",
    "partner": "заявка на сотрудничество",
    "register": "регистрация",
}


def consent_field():
    return forms.BooleanField(
        label="Даю согласие на обработку персональных данных",
        required=True,
        error_messages={"required": "Без согласия на обработку персональных данных мы не сможем принять данные"},
    )


def client_ip(request):
    return (request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR") or "")[:45]


def record_consent(request, obj, purpose):
    return audit(
        obj, "pd_consent", f"Согласие на обработку персональных данных: {PURPOSES.get(purpose, purpose)}",
        actor=getattr(request, "user", None), purpose=purpose, version=PD_DOCS_VERSION,
        ip=client_ip(request), user_agent=request.META.get("HTTP_USER_AGENT", "")[:200],
    )

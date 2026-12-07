"""Клиент узнаёт о смене этапа заявки сразу — где бы менеджер её ни поменял
(карточка, «Взять себе», заказ из заявки, проект из гаража)."""
from django.db import transaction
from django.db.models.signals import post_init, post_save
from django.dispatch import receiver

from .models import Lead


@receiver(post_init, sender=Lead)
def _remember_status(sender, instance, **kwargs):
    instance._initial_status = instance.status


@receiver(post_save, sender=Lead)
def _status_changed(sender, instance, created, **kwargs):
    previous = getattr(instance, "_initial_status", None)
    instance._initial_status = instance.status
    if created or previous == instance.status or not instance.customer_id:
        return
    from customers.services import notify_lead_status

    transaction.on_commit(lambda: notify_lead_status(instance))

"""Снять резерв с заказов, у которых истёк срок предложения, и вернуть их менеджеру на переподтверждение.

Воркер send_outbox --loop делает это сам раз в минуту; команда — для cron или ручного запуска:
python manage.py expire_offers
"""
from django.core.management.base import BaseCommand

from orders.services import expire_offers


class Command(BaseCommand):
    help = "Истёкшие неоплаченные предложения: снять резерв, вернуть заказ менеджеру, уведомить клиента"

    def handle(self, *args, **options):
        expired = expire_offers()
        self.stdout.write(f"Истекли предложения, резерв снят: {expired}")

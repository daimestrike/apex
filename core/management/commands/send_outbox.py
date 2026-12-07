"""Отправка писем из очереди с повторами.

Запуск разово (cron раз в минуту): python manage.py send_outbox
Постоянный процесс (systemd):        python manage.py send_outbox --loop

Заодно воркер снимает резерв с заказов, у которых истёк срок предложения (orders.services.expire_offers) —
не чаще раза в минуту. Отдельно это делает команда expire_offers.
"""
import signal
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from core.services import send_due
from orders.services import expire_offers


class Command(BaseCommand):
    help = "Отправляет письма из очереди, у которых подошёл срок; сбои повторяются с паузами"

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true", help="Работать постоянно")
        parser.add_argument("--interval", type=int, default=20, help="Пауза между проходами, секунд")
        parser.add_argument("--limit", type=int, default=50, help="Писем за один проход")

    def handle(self, *args, loop=False, interval=20, limit=50, **options):
        stop = {"now": False}
        signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
        last_expiry = 0.0
        while True:
            close_old_connections()
            if time.monotonic() - last_expiry >= 60:
                last_expiry = time.monotonic()
                try:
                    expired = expire_offers()
                except Exception as exc:  # noqa: BLE001 — сбой в заказах не должен останавливать отправку писем
                    self.stderr.write(f"Не удалось обработать истёкшие предложения: {exc}")
                else:
                    if expired:
                        self.stdout.write(f"Истекли предложения, резерв снят: {expired}")
            sent = send_due(limit=limit)
            if sent:
                self.stdout.write(f"Отправлено писем: {sent}")
            if not loop or stop["now"]:
                return
            for _ in range(interval):
                if stop["now"]:
                    return
                time.sleep(1)

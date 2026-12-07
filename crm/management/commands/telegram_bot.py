"""Бот уведомлений: принимает команды /start <код> и /stop (long polling, без вебхука).

Запуск постоянным процессом (systemd): python manage.py telegram_bot
Отправку уведомлений делает очередь (send_outbox), этот процесс только подключает и отключает чаты.
"""
import signal
import sys
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from crm import telegram


class Command(BaseCommand):
    help = "Принимает команды бота Telegram: подключение и отключение чатов для уведомлений"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Один проход getUpdates и выход")

    def handle(self, *args, once=False, **options):
        if not telegram.enabled():
            raise CommandError("APEX_TELEGRAM_BOT_TOKEN не задан")
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # не ждать конца долгого опроса
        me = telegram.api("getMe")
        self.stdout.write(f"Бот @{me['username']} запущен")
        telegram.api("deleteWebhook")
        offset = None
        while True:
            try:
                poll = 0 if once else 50
                params = {"offset": offset} if offset else {}
                updates = telegram.api("getUpdates", http_timeout=poll + 20, timeout=poll,
                                       allowed_updates=["message", "my_chat_member"], **params)
            except telegram.TelegramError as exc:
                self.stderr.write(str(exc))
                telegram.record_health(False, exc)
                time.sleep(5)
                continue
            telegram.record_health(True)
            close_old_connections()
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    reply = telegram.handle_update(update)
                    chat = (update.get("message") or {}).get("chat")
                    if reply and chat:
                        telegram.api("sendMessage", chat_id=chat["id"], text=reply)
                except Exception as exc:  # noqa: BLE001 — одно плохое сообщение не останавливает бота
                    self.stderr.write(f"Обновление {update.get('update_id')}: {type(exc).__name__}: {exc}")
            if once:
                return

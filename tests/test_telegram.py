"""Уведомления сотрудникам в Telegram: подключение чата через бота, сообщения о заказах и обращениях без ПДн."""
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import Outbox
from crm import telegram
from crm.models import Lead, TelegramChat
from crm.permissions import CONTENT, MANAGER
from orders.models import Order
from tests.test_acceptance import Base

TG = {"TELEGRAM_BOT_TOKEN": "123:test", "TELEGRAM_BOT_USERNAME": "apex_style_bot",
      "TELEGRAM_API_BASE": "https://relay.test/tg", "SITE_URL": "https://apex-style.ru"}


def update(text, chat_id=555, chat_type="private", **chat):
    return {"update_id": 1, "message": {"text": text, "chat": {"id": chat_id, "type": chat_type, **chat}}}


@override_settings(**TG)
class TelegramTests(Base):
    def setUp(self):
        super().setUp()
        self.manager = self.user("m@apex.local", groups=[MANAGER], staff=True)
        self.manager.first_name = "Мария"
        self.manager.save()

    def telegram_outbox(self):
        return Outbox.objects.filter(channel="telegram")

    def checkout(self):
        p = self.product("TG-1", versions=[self.g30_pre])
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 2})
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("checkout"), {
                "name": "Иван Секретов", "phone": "8 918 123-45-67", "email": "ivan@example.ru", "city": self.city.pk,
                "delivery_method": "pickup", "idempotency_key": "tg-1", "pd_consent": "on"})
        return Order.objects.get()

    # --- подключение --------------------------------------------------------------

    def test_start_with_valid_code_connects_chat(self):
        code = telegram.link_code(self.manager)
        self.assertLessEqual(len(code), 64)
        self.assertRegex(code, r"^[A-Za-z0-9_-]+$")
        reply = telegram.handle_update(update(f"/start {code}", first_name="Мария"))
        self.assertIn("Готово", reply)
        chat = TelegramChat.objects.get(chat_id=555)
        self.assertEqual((chat.user, chat.title, chat.is_active), (self.manager, "Мария", True))

    def test_group_start_with_bot_mention(self):
        code = telegram.link_code(self.manager)
        telegram.handle_update(update(f"/start@apex_style_bot {code}", chat_id=-100, chat_type="supergroup",
                                      title="Продажи APEX"))
        chat = TelegramChat.objects.get(chat_id=-100)
        self.assertEqual((chat.kind, chat.title), ("supergroup", "Продажи APEX"))

    def test_bad_or_foreign_codes_do_not_connect(self):
        content = self.user("c@apex.local", groups=[CONTENT], staff=True)
        for text in ("/start", "/start abc", "/start 1-2-3", f"/start {telegram.link_code(content)}",
                     f"/start {telegram.link_code(self.manager)}x"):
            self.assertEqual(telegram.handle_update(update(text)), telegram.HELLO, text)
        self.assertFalse(TelegramChat.objects.exists())

    def test_stop_and_kick_disconnect(self):
        telegram.handle_update(update(f"/start {telegram.link_code(self.manager)}"))
        self.assertIn("отключены", telegram.handle_update(update("/stop")))
        self.assertFalse(TelegramChat.objects.get(chat_id=555).is_active)
        telegram.handle_update(update(f"/start {telegram.link_code(self.manager)}"))
        telegram.handle_update({"update_id": 2, "my_chat_member": {"chat": {"id": 555},
                                                                    "new_chat_member": {"status": "kicked"}}})
        self.assertFalse(TelegramChat.objects.get(chat_id=555).is_active)

    # --- уведомления --------------------------------------------------------------

    def test_new_order_is_sent_without_personal_data(self):
        TelegramChat.objects.create(chat_id=555, user=self.manager)
        TelegramChat.objects.create(chat_id=777, is_active=False)
        with mock.patch("crm.telegram.api") as api:
            order = self.checkout()
        message = self.telegram_outbox().get()
        self.assertEqual((message.to, message.status), ("555", Outbox.Status.SENT))
        method, params = api.call_args.args[0], api.call_args.kwargs
        self.assertEqual(method, "sendMessage")
        self.assertEqual(params["chat_id"], 555)
        text = params["text"]
        self.assertIn(f"Новый заказ {order.number}", text)
        self.assertIn("Товар TG-1 × 2", text)
        self.assertIn("Краснодар · Самовывоз", text)
        for secret in ("Иван", "Секретов", "918", "ivan@example.ru"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, message.body)
        self.assertEqual(params["reply_markup"]["inline_keyboard"][0][0]["url"],
                         f"https://apex-style.ru/crm/orders/{order.pk}/")

    def test_new_lead_is_sent_without_phone(self):
        TelegramChat.objects.create(chat_id=555, user=self.manager)
        with mock.patch("crm.telegram.api"), self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("lead_form"), {"kind": "selection", "name": "Пётр", "phone": "+79185554433",
                                                    "car_text": "BMW X5", "task": "Подбор", "pd_consent": "on"})
        lead = Lead.objects.get()
        body = json.loads(self.telegram_outbox().get().body)
        self.assertIn(f"Новое обращение #{lead.pk}", body["text"])
        self.assertIn("BMW X5", body["text"])
        self.assertNotIn("Пётр", body["text"])
        self.assertNotIn("5554433", body["text"])

    @override_settings(TELEGRAM_BOT_TOKEN="")
    def test_nothing_is_queued_without_token(self):
        TelegramChat.objects.create(chat_id=555, user=self.manager)
        self.checkout()
        self.assertFalse(self.telegram_outbox().exists())

    def test_blocked_bot_fails_at_once_and_disconnects(self):
        chat = TelegramChat.objects.create(chat_id=555, user=self.manager)
        with mock.patch("crm.telegram.api", side_effect=telegram.TelegramError("Telegram 403: blocked", permanent=True)):
            self.checkout()
        message = self.telegram_outbox().get()
        self.assertEqual((message.status, message.attempts), (Outbox.Status.FAILED, 1))
        chat.refresh_from_db()
        self.assertFalse(chat.is_active)

    def test_network_error_is_retried(self):
        TelegramChat.objects.create(chat_id=555, user=self.manager)
        with mock.patch("crm.telegram.api", side_effect=telegram.TelegramError("Telegram недоступен: timeout")):
            self.checkout()
        message = self.telegram_outbox().get()
        self.assertEqual(message.status, Outbox.Status.PENDING)
        self.assertIsNotNone(message.next_attempt_at)
        self.assertTrue(TelegramChat.objects.get().is_active)

    # --- страница в CRM -----------------------------------------------------------

    def test_crm_page_links_and_test_message(self):
        self.client.force_login(self.manager)
        other = self.user("o@apex.local", groups=[MANAGER], staff=True)
        mine = TelegramChat.objects.create(chat_id=555, user=self.manager, title="Мой чат")
        theirs = TelegramChat.objects.create(chat_id=666, user=other, title="Чужой чат")
        r = self.client.get(reverse("crm:telegram"))
        self.assertContains(r, "https://t.me/apex_style_bot?start=")
        self.assertContains(r, "https://t.me/apex_style_bot?startgroup=")
        self.assertContains(r, "Мой чат")
        self.assertNotContains(r, "Чужой чат")
        self.client.post(reverse("crm:telegram"), {"action": "test"})
        self.assertEqual(list(self.telegram_outbox().values_list("to", flat=True)), ["555"])
        self.assertEqual(self.client.post(reverse("crm:telegram"), {"action": "off", "id": theirs.pk}).status_code, 404)
        self.client.post(reverse("crm:telegram"), {"action": "off", "id": mine.pk})
        mine.refresh_from_db()
        self.assertFalse(mine.is_active)

    def test_content_manager_has_no_access(self):
        self.client.force_login(self.user("c@apex.local", groups=[CONTENT], staff=True))
        self.assertEqual(self.client.get(reverse("crm:telegram")).status_code, 403)

    # --- чаты, добавленные администратором по ID ---------------------------------------

    def test_admin_adds_chat_by_id_and_it_activates_on_start(self):
        admin = self.user("a@apex.local", staff=True)
        admin.is_superuser = True
        admin.save()
        self.client.force_login(admin)
        self.client.post(reverse("crm:telegram"), {"action": "add", "chat_id": " 320556174 "})
        chat = TelegramChat.objects.get(chat_id=320556174)
        self.assertEqual((chat.is_active, chat.confirmed, chat.user), (True, False, admin))
        self.assertContains(self.client.get(reverse("crm:telegram")), "Ждёт «Старт» в боте")
        # пока в чате не нажали «Старт», сообщения туда не ставятся — Telegram их всё равно не примет
        self.assertEqual(telegram.queue("тест"), [])
        reply = telegram.handle_update(update("/start", chat_id=320556174, first_name="Олег"))
        self.assertIn("Готово", reply)
        chat.refresh_from_db()
        self.assertEqual((chat.confirmed, chat.title), (True, "Олег"))
        self.assertEqual([m.to for m in telegram.queue("тест")], ["320556174"])

    def test_bad_id_and_non_admin_cannot_add(self):
        self.client.force_login(self.manager)
        self.client.post(reverse("crm:telegram"), {"action": "add", "chat_id": "320556174"})
        self.assertFalse(TelegramChat.objects.exists())
        admin = self.user("a@apex.local", staff=True)
        admin.is_superuser = True
        admin.save()
        self.client.force_login(admin)
        for bad in ("abc", "12", "@user"):
            self.client.post(reverse("crm:telegram"), {"action": "add", "chat_id": bad})
        self.assertFalse(TelegramChat.objects.exists())

    def test_unknown_chat_start_without_code_is_not_connected(self):
        self.assertEqual(telegram.handle_update(update("/start", chat_id=999)), telegram.HELLO)
        self.assertFalse(TelegramChat.objects.exists())


    # --- связь с Telegram ----------------------------------------------------------

    def test_lost_connection_is_shown_in_crm(self):
        status = Path(tempfile.mkdtemp()) / "telegram-status.json"
        with override_settings(TELEGRAM_STATUS_FILE=status):
            self.assertIsNone(telegram.health())  # файла ещё нет — бот не запускался, тревоги нет
            start = timezone.now() - timedelta(hours=2)
            telegram.record_health(False, "Telegram недоступен: SSLCertVerificationError", now=start)
            telegram.record_health(False, "Telegram недоступен: SSLCertVerificationError", now=start + timedelta(hours=1))
            down = telegram.health()
            self.assertEqual(down["since"], start)  # отсчёт от первого сбоя, а не от последнего
            self.client.force_login(self.manager)
            self.assertContains(self.client.get(reverse("crm:dashboard")), "Telegram-бот без связи")
            self.assertContains(self.client.get(reverse("crm:telegram")), "SSLCertVerificationError")
            telegram.record_health(True)
            self.assertIsNone(telegram.health())
            self.assertNotContains(self.client.get(reverse("crm:dashboard")), "Telegram-бот без связи")

    def test_short_glitch_is_not_an_alarm(self):
        status = Path(tempfile.mkdtemp()) / "telegram-status.json"
        with override_settings(TELEGRAM_STATUS_FILE=status):
            telegram.record_health(False, "timeout", now=timezone.now() - timedelta(minutes=3))
            self.assertIsNone(telegram.health())

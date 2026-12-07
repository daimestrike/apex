"""Удаление аккаунта из iOS-приложения (App Store 5.1.1(v)) и сборка APNs-сообщений."""
import importlib.util
import json
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from api import push
from api.models import AuthToken, PushDevice
from cars.models import Body, BodyVersion, Brand, CarModel, Restyling
from core.models import AuditLog, City, Outbox
from crm.models import Lead
from customers.models import Address, Customer, GarageCar, Notification
from customers.services import DELETED_CUSTOMER_NAME, notify_order


class AccountDeleteTests(TestCase):
    def setUp(self):
        self.city, _ = City.objects.get_or_create(name="Краснодар", defaults={"region": "Краснодарский край"})
        brand, _ = Brand.objects.get_or_create(slug="bmw", defaults={"name": "BMW"})
        model, _ = CarModel.objects.get_or_create(brand=brand, name="5 Series")
        body, _ = Body.objects.get_or_create(model=model, code="G30", defaults={"year_from": 2017, "year_to": 2023})
        self.version, _ = BodyVersion.objects.get_or_create(
            body=body, restyling=Restyling.REST, defaults={"code": "bmw-5-g30-rest", "year_from": 2020, "year_to": 2023},
        )
        User = get_user_model()
        self.user = User.objects.create_user(username="driver@apex.local", email="driver@apex.local",
                                             password="password123")
        self.customer = Customer.objects.create(user=self.user, name="Алексей", email="driver@apex.local",
                                                phone="+79181112233", city=self.city, email_confirmed=True)
        GarageCar.objects.create(customer=self.customer, version=self.version, name="Ночная G30", is_primary=True)
        Address.objects.create(customer=self.customer, city=self.city, address="ул. Красная, 1")
        Notification.objects.create(customer=self.customer, kind="order", event_key="x", title="Тест")
        PushDevice.objects.create(customer=self.customer, user=self.user, token="cafe01")
        self.lead = Lead.objects.create(customer=self.customer, name="Алексей", phone="+79181112233",
                                        email="driver@apex.local", task="Подбор обвеса")
        self.token = AuthToken.issue(self.user, "iPhone")

    def _delete(self, password):
        return self.client.post("/api/v1/auth/delete/", data=json.dumps({"password": password}),
                                content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {self.token}")

    def test_wrong_password_keeps_account(self):
        resp = self._delete("nope")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "wrong_password")
        self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())

    def test_requires_auth(self):
        resp = self.client.post("/api/v1/auth/delete/", data="{}", content_type="application/json")
        self.assertEqual(resp.status_code, 401)

    def test_delete_removes_personal_data_and_login(self):
        resp = self._delete("password123")
        self.assertEqual(resp.status_code, 200)

        self.assertFalse(get_user_model().objects.filter(pk=self.user.pk).exists())
        self.assertFalse(AuthToken.objects.exists())
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.user)
        self.assertEqual(self.customer.name, DELETED_CUSTOMER_NAME)
        self.assertEqual((self.customer.phone, self.customer.email), ("", ""))
        self.assertFalse(self.customer.cars.exists())
        self.assertFalse(self.customer.addresses.exists())
        self.assertFalse(self.customer.notifications.exists())
        self.assertFalse(PushDevice.objects.exists())
        self.lead.refresh_from_db()
        self.assertEqual((self.lead.name, self.lead.phone, self.lead.email), (DELETED_CUSTOMER_NAME, "", ""))
        self.assertTrue(AuditLog.objects.filter(action="account_deleted").exists())

        # Старый токен больше не работает, а email можно зарегистрировать заново.
        resp = self.client.get("/api/v1/profile/", HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(get_user_model().objects.filter(username="driver@apex.local").exists())

    def test_staff_cannot_delete_themselves_from_app(self):
        self.user.is_staff = True
        self.user.save()
        resp = self._delete("password123")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "staff_account")


class PushPayloadTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name="Алексей", email="a@apex.local")
        PushDevice.objects.create(customer=self.customer, token="beef01", sandbox=False, bundle_id="ru.apexstyle.app")

    def test_queue_push_carries_badge_and_payload(self):
        Notification.objects.create(customer=self.customer, kind="order", event_key="e1", title="Один")
        push.queue_push(self.customer, "Заказ принят", "Текст", data={"type": "order", "order_number": "A-1"})
        msg = Outbox.objects.get(channel="push")
        body = json.loads(msg.body)
        self.assertEqual(body["badge"], 1)
        self.assertEqual(body["data"]["order_number"], "A-1")

    @override_settings(APNS_KEY_PATH="/k.p8", APNS_KEY_ID="KEY", APNS_TEAM_ID="TEAM")
    def test_send_builds_aps_and_uses_production_host(self):
        push.queue_push(self.customer, "Заказ принят", "Текст", data={"type": "order", "order_number": "A-1"})
        msg = Outbox.objects.get(channel="push")
        with mock.patch.object(push, "_send_apns_http2") as send:
            push.send(msg)
        token, payload = send.call_args.args[:2]
        self.assertEqual(token, "beef01")
        self.assertEqual(payload["aps"]["alert"], {"title": "Заказ принят", "body": "Текст"})
        self.assertEqual(payload["aps"]["badge"], 0)
        self.assertEqual(payload["order_number"], "A-1")

    @skipUnless(importlib.util.find_spec("httpx"), "httpx ставится из requirements-prod.txt")
    def test_dead_token_deactivates_device(self):
        response = mock.Mock(status_code=400, text="", json=lambda: {"reason": "BadDeviceToken"})
        client = mock.MagicMock()
        client.__enter__.return_value.post.return_value = response
        with mock.patch("httpx.Client", return_value=client), \
                mock.patch.object(push, "_provider_token", return_value="jwt"), \
                self.assertRaises(push.PushError) as ctx:
            push._send_apns_http2("beef01", {"aps": {}}, "/k.p8", "KEY", "TEAM", "ru.apexstyle.app")
        self.assertTrue(ctx.exception.permanent)
        self.assertFalse(PushDevice.objects.get(token="beef01").is_active)
        url = client.__enter__.return_value.post.call_args.args[0]
        self.assertTrue(url.startswith("https://api.push.apple.com/"))

    def test_order_notification_is_pushed(self):
        order = mock.Mock(customer=self.customer, pk=7, number="A-7")
        with mock.patch("customers.services.Notification.objects.create",
                        return_value=mock.Mock(pk=99)):
            notify_order(order, "Заказ A-7 подтверждён", "Можно оплачивать")
        body = json.loads(Outbox.objects.get(channel="push").body)
        self.assertEqual(body["data"], {"type": "order", "order_number": "A-7", "notification_id": 99})

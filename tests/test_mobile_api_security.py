"""Безопасность мобильного API: захват гостевых заказов, согласие на ПДн, подбор пароля, токены, push-устройства."""
import json

from django.core.cache import cache
from django.urls import reverse

from api.models import AuthToken, PushDevice
from core.models import AuditLog, Outbox
from crm.models import Lead
from customers.models import Customer
from orders.models import Order
from tests.test_acceptance import Base

PASSWORD = "Strong-pass-2026"


class MobileApiSecurityTests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()  # счётчики ограничения частоты не должны переходить из теста в тест

    def post(self, url, payload, token=None, **extra):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.post(url, json.dumps(payload), content_type="application/json", **headers, **extra)

    def register(self, email="new@example.ru", **extra):
        data = {"email": email, "password": PASSWORD, "name": "Олег", "pd_consent": True, **extra}
        return self.post("/api/v1/auth/register/", data)

    def test_register_with_foreign_email_does_not_open_guest_orders(self):
        victim = Customer.objects.create(name="Жертва", phone="+79181234567", email="victim@example.ru")
        order = self.make_order(self.product("SEC-1"), customer=victim)
        Order.objects.filter(pk=order.pk).update(email="victim@example.ru")
        r = self.register("victim@example.ru")
        self.assertEqual(r.status_code, 201)
        customer = Customer.objects.get(user__username="victim@example.ru")
        self.assertFalse(customer.email_confirmed)
        self.assertTrue(Outbox.objects.filter(to="victim@example.ru", subject__contains="Подтвердите").exists())
        self.client.login(username="victim@example.ru", password=PASSWORD)
        self.assertNotContains(self.client.get(reverse("account")), "Нашли 1")
        self.client.post(reverse("link_guest_orders"))
        order.refresh_from_db()
        self.assertEqual(order.customer, victim)

    def test_register_requires_consent_and_strong_password(self):
        r = self.register(pd_consent=False)
        self.assertEqual((r.status_code, r.json().get("code")), (400, "pd_consent_required"))
        self.assertEqual(self.register(password="12345678").status_code, 400)  # слишком простой
        self.assertEqual(self.register().status_code, 201)
        customer = Customer.objects.get(email="new@example.ru")
        self.assertTrue(AuditLog.objects.filter(action="pd_consent", object_type="customer",
                                                object_id=str(customer.pk), data__purpose="register").exists())

    def test_lead_requires_consent_and_is_rate_limited(self):
        data = {"name": "Пётр", "phone": "+79185554433", "task": "Подбор"}
        self.assertEqual(self.post("/api/v1/leads/", data).status_code, 400)
        self.assertFalse(Lead.objects.exists())
        codes = [self.post("/api/v1/leads/", {**data, "pd_consent": True}).status_code for _ in range(7)]
        self.assertEqual(codes[:5], [201] * 5)
        self.assertEqual(codes[5:], [429, 429])
        lead = Lead.objects.first()
        self.assertTrue(AuditLog.objects.filter(action="pd_consent", object_type="lead", object_id=str(lead.pk)).exists())

    def test_partner_requires_consent(self):
        data = {"name": "Анна", "phone": "+79185554433", "company": "Студия", "city": "Краснодар"}
        self.assertEqual(self.post("/api/v1/partners/", data).status_code, 400)
        self.assertEqual(self.post("/api/v1/partners/", {**data, "pd_consent": True}).status_code, 201)

    def test_login_bruteforce_is_blocked(self):
        self.register()
        codes = [self.post("/api/v1/auth/login/", {"email": "new@example.ru", "password": f"x{i}"}).status_code
                 for i in range(11)]
        self.assertEqual(codes[:10], [400] * 10)
        self.assertEqual(codes[10], 429)
        # даже верный пароль не помогает, пока действует блокировка
        self.assertEqual(self.post("/api/v1/auth/login/", {"email": "new@example.ru", "password": PASSWORD}).status_code, 429)

    def test_token_is_stored_hashed_and_dies_after_password_change(self):
        token = self.register().json()["token"]
        self.assertFalse(AuthToken.objects.filter(token=token).exists())
        self.assertEqual(self.client.get("/api/v1/profile/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 200)
        user = Customer.objects.get(email="new@example.ru").user
        user.set_password("Another-pass-2027")
        user.save()
        self.assertEqual(self.client.get("/api/v1/profile/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 401)
        self.assertFalse(AuthToken.objects.exists())

    def test_site_session_does_not_authenticate_api(self):
        self.register()
        self.client.login(username="new@example.ru", password=PASSWORD)
        self.assertEqual(self.client.get("/api/v1/profile/").status_code, 401)

    def test_push_device_of_customer_cannot_be_taken_or_disabled_anonymously(self):
        token = self.register().json()["token"]
        self.post("/api/v1/push/register/", {"token": "devtoken-1"}, token=token)
        owner = Customer.objects.get(email="new@example.ru")
        self.post("/api/v1/push/register/", {"token": "devtoken-1"})
        self.post("/api/v1/push/unregister/", {"token": "devtoken-1"})
        device = PushDevice.objects.get(token="devtoken-1")
        self.assertEqual((device.customer, device.is_active), (owner, True))
        self.post("/api/v1/push/unregister/", {"token": "devtoken-1"}, token=token)
        device.refresh_from_db()
        self.assertFalse(device.is_active)

    def test_garbage_ids_are_400_not_500(self):
        token = self.register().json()["token"]
        r = self.post("/api/v1/cart/items/", {"product_id": "abc", "qty": "x"}, token=token)
        self.assertEqual(r.status_code, 400)
        r = self.post("/api/v1/leads/", {"name": "П", "phone": "+79185554433", "task": "t", "pd_consent": True,
                                         "version_id": "abc"})
        self.assertEqual(r.status_code, 400)

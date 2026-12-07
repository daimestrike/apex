"""Согласие на обработку персональных данных: документы на сайте, обязательная галочка в формах, запись в журнал."""
from django.contrib.auth import get_user_model
from django.urls import reverse

from core.consent import PD_DOCS_VERSION
from core.models import AuditLog, ShopSettings
from crm.models import Lead, PartnerApplication
from customers.models import Customer
from orders.models import Order
from tests.test_acceptance import Base


class PdConsentTests(Base):
    def consents(self, object_type):
        return AuditLog.objects.filter(action="pd_consent", object_type=object_type)

    def checkout(self, **extra):
        p = self.product("PD-1", versions=[self.g30_pre])
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1})
        data = {"name": "Иван", "phone": "8 918 123-45-67", "city": self.city.pk, "delivery_method": "pickup",
                "idempotency_key": "pd-1"}
        data.update(extra)
        return self.client.post(reverse("checkout"), data, HTTP_X_REAL_IP="203.0.113.7", HTTP_USER_AGENT="TestUA")

    def test_documents_are_published_with_operator_details(self):
        shop = ShopSettings.get()
        shop.requisites = "ООО «Тест», ИНН 2300000000, ОГРН 1022300000000"
        shop.email = "pd@example.ru"
        shop.save()
        for name, title in (("privacy", "Политика обработки персональных данных"),
                            ("pd_consent", "Согласие на обработку персональных данных")):
            r = self.client.get(reverse(name))
            self.assertContains(r, f"<h1>{title}</h1>", html=False)
            self.assertContains(r, "ООО «Тест», ИНН 2300000000")
            self.assertContains(r, "pd@example.ru")
            self.assertContains(r, "22 ноября 2026 года")
        home = self.client.get(reverse("home"))
        self.assertContains(home, f'href="{reverse("privacy")}"')
        self.assertContains(home, f'href="{reverse("pd_consent")}"')
        sitemap = self.client.get(reverse("sitemap")).content.decode()
        self.assertIn(reverse("privacy"), sitemap)

    def test_pages_do_not_load_fonts_from_google(self):
        for url in (reverse("home"), reverse("privacy")):
            self.assertNotContains(self.client.get(url), "fonts.googleapis.com")

    def test_checkout_without_consent_creates_no_order(self):
        r = self.checkout()
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Без согласия на обработку персональных данных")
        self.assertFalse(Order.objects.exists())
        self.assertContains(r, 'name="pd_consent"')
        self.assertNotContains(r, 'name="pd_consent" id="id_pd_consent" required checked')

    def test_checkout_with_consent_records_it(self):
        self.checkout(pd_consent="on")
        order = Order.objects.get()
        entry = self.consents("order").get(object_id=str(order.pk))
        self.assertEqual(entry.data["version"], PD_DOCS_VERSION)
        self.assertEqual(entry.data["purpose"], "order")
        self.assertEqual(entry.data["ip"], "203.0.113.7")
        self.assertEqual(entry.data["user_agent"], "TestUA")

    def test_lead_form_requires_consent(self):
        data = {"kind": "selection", "name": "Пётр", "phone": "+79185554433", "car_text": "BMW X5", "task": "Подбор"}
        r = self.client.post(reverse("lead_form"), data)
        self.assertContains(r, "Без согласия на обработку персональных данных")
        self.assertFalse(Lead.objects.exists())
        self.client.post(reverse("lead_form"), {**data, "pd_consent": "on"})
        lead = Lead.objects.get()
        self.assertTrue(self.consents("lead").filter(object_id=str(lead.pk), data__purpose="lead").exists())

    def test_partner_form_requires_consent(self):
        data = {"name": "Анна", "phone": "+79185554433", "email": "a@example.ru", "city": "Краснодар",
                "company": "Студия", "business_type": "studio", "comment": ""}
        r = self.client.post(reverse("partners"), data)
        self.assertContains(r, "Без согласия на обработку персональных данных")
        self.assertFalse(PartnerApplication.objects.exists())
        self.client.post(reverse("partners"), {**data, "pd_consent": "on"})
        app = PartnerApplication.objects.get()
        self.assertTrue(self.consents("partnerapplication").filter(object_id=str(app.pk)).exists())

    def test_register_requires_consent(self):
        data = {"name": "Олег", "email": "oleg@example.ru", "password1": "Strong-pass-2026",
                "password2": "Strong-pass-2026"}
        r = self.client.post(reverse("register"), data)
        self.assertContains(r, "Без согласия на обработку персональных данных")
        self.assertFalse(get_user_model().objects.filter(username="oleg@example.ru").exists())
        self.client.post(reverse("register"), {**data, "pd_consent": "on"})
        customer = Customer.objects.get(email="oleg@example.ru")
        self.assertTrue(self.consents("customer").filter(object_id=str(customer.pk), data__purpose="register").exists())

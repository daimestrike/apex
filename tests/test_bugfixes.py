"""Регрессионные тесты на исправленные баги безопасности, логики, CRM и API."""
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from api.models import AuthToken
from cars.models import Body, BodyVersion, Brand, CarModel, Restyling, Visibility
from catalog.models import Category, Compatibility, Product, Publication, SaleEntry, SaleMode, Section
from core.models import City, DeliveryMethod
from crm import telegram
from crm.services import merge_customers
from customers.models import Customer, GarageCar, Notification
from orders import cart as cart_service
from orders.models import Order, OrderStatus, PaymentStatus, PaymentTerms
from orders.payments import PaymentError, process_webhook, sign


class BugfixesTests(TestCase):
    def setUp(self):
        self.city = City.objects.create(name="Краснодар", is_active=True)
        self.cat_parts = Category.objects.create(name="Капоты", slug="kapoty", section=Section.PARTS, is_active=True)
        self.cat_bodykit = Category.objects.create(name="Комплекты обвеса", slug="komplekty-obvesa", section=Section.BODYKIT, is_active=True)
        self.product = Product.objects.create(
            sku="BUG-1",
            name="Капот карбон",
            slug="kapot-karbon-bug-1",
            section=Section.PARTS,
            category=self.cat_parts,
            sale_mode=SaleMode.IN_STOCK,
            stock=5,
            price=100_000,
            publication=Publication.PUBLISHED,
        )
        self.User = get_user_model()

    def _make_customer(self, email, name="Клиент"):
        user = self.User.objects.create_user(username=email, email=email, password="StrongPassword123!")
        customer = Customer.objects.create(user=user, name=name, email=email, phone="+79001112233", city=self.city)
        token = AuthToken.issue(user)
        return user, customer, token

    def test_idempotency_key_cannot_leak_another_customers_order(self):
        _, cust_a, _ = self._make_customer("a@example.ru", "Иван")
        _, _, tok_b = self._make_customer("b@example.ru", "Пётр")
        order_a = Order.objects.create(
            idempotency_key="shared-secret-key",
            customer=cust_a,
            name=cust_a.name,
            phone=cust_a.phone,
            email=cust_a.email,
            city=self.city,
            city_name=self.city.name,
            delivery_method=DeliveryMethod.PICKUP,
        )
        self.client.post(
            "/api/v1/cart/items/",
            data=json.dumps({"product_id": self.product.pk, "qty": 1}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok_b}",
        )
        r = self.client.post(
            "/api/v1/checkout/",
            data=json.dumps({
                "name": "Пётр",
                "phone": "+79002223344",
                "city_id": self.city.pk,
                "delivery_method": DeliveryMethod.PICKUP,
                "pd_consent": True,
                "idempotency_key": order_a.idempotency_key,
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok_b}",
        )
        self.assertEqual(r.status_code, 400)
        self.assertNotIn(order_a.number, r.content.decode())

    def test_product_jsonld_escapes_script_tag(self):
        p = Product.objects.create(
            sku="XSS-1",
            name='Спойлер </script><script>alert(1)</script>',
            slug="spojler-xss-1",
            section=Section.PARTS,
            category=self.cat_parts,
            sale_mode=SaleMode.IN_STOCK,
            stock=2,
            price=50_000,
            publication=Publication.PUBLISHED,
        )
        r = self.client.get(p.get_absolute_url())
        self.assertEqual(r.status_code, 200)
        body = r.content.decode()
        self.assertNotIn("</script><script>alert(1)</script>", body)
        self.assertIn("\\u003c/script\\u003e", body)

    def test_confirm_resend_requires_post(self):
        user, _, _ = self._make_customer("resend@example.ru")
        self.client.force_login(user)
        r_get = self.client.get(reverse("confirm_resend"))
        self.assertEqual(r_get.status_code, 405)
        r_post = self.client.post(reverse("confirm_resend"))
        self.assertEqual(r_post.status_code, 302)

    def test_account_order_shows_online_payment_button(self):
        user, customer, _ = self._make_customer("pay@example.ru")
        order = Order.objects.create(
            idempotency_key="pay-btn-1",
            customer=customer,
            name=customer.name,
            phone=customer.phone,
            email=customer.email,
            city=self.city,
            city_name=self.city.name,
            delivery_method=DeliveryMethod.PICKUP,
            status=OrderStatus.CONFIRMED,
            payment_status=PaymentStatus.AWAITING,
            payment_terms=PaymentTerms.PREPAY,
            delivery_cost=0,
            delivery_is_final=True,
            items_total=100_000,
        )
        self.client.force_login(user)
        r = self.client.get(reverse("account_order", args=[order.number]))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["online_payment"])
        self.assertContains(r, reverse("order_pay", args=[order.number]))

    def test_cart_update_blocks_increasing_out_of_stock_item(self):
        c = Client()
        c.post(reverse("cart_add", args=[self.product.pk]), {"qty": 1})
        self.product.stock = 0
        self.product.save(update_fields=["stock"])
        from orders.models import CartItem

        item = CartItem.objects.get(product=self.product)
        c.post(reverse("cart_update", args=[item.pk]), {"qty": 10})
        item.refresh_from_db()
        self.assertEqual(item.qty, 1)

    def test_merge_customers_deduplicates_notifications(self):
        staff = self.User.objects.create_user(username="staff@example.ru", password="StrongPassword123!", is_staff=True)
        _, target, _ = self._make_customer("target@example.ru")
        source = Customer.objects.create(name="Дубль", phone="+79009998877", city=self.city)
        Notification.objects.create(customer=target, title="Новинка", event_key="ev-1")
        Notification.objects.create(customer=source, title="Новинка", event_key="ev-1")
        Notification.objects.create(customer=source, title="Другая", event_key="ev-2")
        merge_customers(target, source, staff)
        self.assertEqual(target.notifications.count(), 2)
        self.assertEqual(source.merged_into_id, target.pk)

    def test_api_requests_do_not_create_sessions(self):
        Session.objects.all().delete()
        r = self.client.get("/api/v1/bootstrap/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Session.objects.count(), 0)

    def test_sale_page_includes_bodykit_category_chips(self):
        bk = Product.objects.create(
            sku="BK-SALE-1",
            name="Обвес M-Performance",
            slug="obves-bk-sale-1",
            section=Section.BODYKIT,
            category=self.cat_bodykit,
            sale_mode=SaleMode.ON_ORDER,
            price=250_000,
            publication=Publication.PUBLISHED,
        )
        SaleEntry.objects.create(product=bk, sale_price=199_000, is_published=True, starts_at=timezone.now())
        r = self.client.get(reverse("sale"))
        self.assertEqual(r.status_code, 200)
        self.assertIn(self.cat_bodykit, r.context["categories"])

    def test_crm_duplicate_car_model_does_not_500(self):
        staff = self.User.objects.create_user(
            username="content@example.ru", password="StrongPassword123!", is_staff=True, is_superuser=True
        )
        brand = Brand.objects.create(name="BMW Test", slug="bmw-test", status=Visibility.PUBLISHED)
        CarModel.objects.create(brand=brand, name="5 Series", status=Visibility.PUBLISHED)
        self.client.force_login(staff)
        r = self.client.post(
            reverse("crm:car_brand", args=[brand.pk]),
            {"form": "model", "model-name": "5 Series", "model-sort": 0},
        )
        self.assertEqual(r.status_code, 200)

    def test_api_validation_and_order_pay_return_url(self):
        _, _, tok = self._make_customer("api@example.ru")
        brand = Brand.objects.create(name="Audi Test", slug="audi-test", status=Visibility.PUBLISHED)
        model = CarModel.objects.create(brand=brand, name="RS6", status=Visibility.PUBLISHED)
        body = Body.objects.create(model=model, code="C8", status=Visibility.PUBLISHED)
        ver = BodyVersion.objects.create(body=body, restyling=Restyling.PRE, code="audi-rs6-c8-pre", status=Visibility.PUBLISHED)

        r = self.client.post(
            "/api/v1/garage/cars/",
            data=json.dumps({"version_id": ver.pk, "year": -2020}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok}",
        )
        self.assertEqual(r.status_code, 400)

        unpriced = Product.objects.create(
            sku="NOPRICE-1",
            name="Деталь по запросу",
            slug="detal-noprice-1",
            section=Section.PARTS,
            category=self.cat_parts,
            sale_mode=SaleMode.ON_ORDER,
            price=None,
            publication=Publication.PUBLISHED,
        )
        r = self.client.post(
            "/api/v1/cart/items/",
            data=json.dumps({"product_id": unpriced.pk, "qty": 1}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok}",
        )
        self.assertEqual(r.status_code, 400)

        self.client.post(
            "/api/v1/cart/items/",
            data=json.dumps({"product_id": self.product.pk, "qty": 1}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok}",
        )
        r = self.client.post(
            "/api/v1/checkout/",
            data=json.dumps({
                "name": "Иван",
                "phone": "+79001112233",
                "city_id": self.city.pk,
                "delivery_method": DeliveryMethod.COURIER,
                "address": "",
                "pd_consent": True,
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok}",
        )
        self.assertEqual(r.status_code, 400)

    def test_webhook_disabled_when_payment_provider_none(self):
        body = json.dumps({"event_id": "e1", "type": "payment.succeeded", "external_id": "x", "amount": 100}).encode()
        with override_settings(PAYMENT_PROVIDER="none"), self.assertRaises(PaymentError):
            process_webhook(body, sign(body))

    def test_api_project_toggle_returns_full_garage_payload_and_catalog_all_cars(self):
        _, customer, tok = self._make_customer("ios@example.ru")
        brand = Brand.objects.create(name="Porsche Test", slug="porsche-test", status=Visibility.PUBLISHED)
        model = CarModel.objects.create(brand=brand, name="911", status=Visibility.PUBLISHED)
        body = Body.objects.create(model=model, code="992", status=Visibility.PUBLISHED)
        ver = BodyVersion.objects.create(body=body, restyling=Restyling.PRE, code="porsche-911-992-pre", status=Visibility.PUBLISHED)

        car = GarageCar.objects.create(customer=customer, version=ver, is_primary=True)
        other_product = Product.objects.create(
            sku="OTHER-1",
            name="Универсальный спойлер",
            slug="other-1",
            section=Section.PARTS,
            category=self.cat_parts,
            sale_mode=SaleMode.IN_STOCK,
            stock=3,
            price=20_000,
            publication=Publication.PUBLISHED,
        )
        Compatibility.objects.create(product=self.product, version=ver, status="confirmed")

        r = self.client.post(
            f"/api/v1/garage/cars/{car.pk}/project/{self.product.pk}/",
            data=json.dumps({"action": "toggle"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok}",
        )
        self.assertEqual(r.status_code, 200)
        payload = r.json()
        self.assertTrue(payload["in_project"])
        self.assertIs(payload["garage"]["is_guest"], False)
        self.assertEqual(len(payload["garage"]["cars"]), 1)

        r_all = self.client.get("/api/v1/catalog/", HTTP_AUTHORIZATION=f"Bearer {tok}")
        self.assertEqual(r_all.status_code, 200)
        skus = {p["sku"] for p in r_all.json()["products"]}
        self.assertIn(other_product.sku, skus)

    def test_cart_enforces_stock_limit_across_different_versions(self):
        brand = Brand.objects.create(name="MB Test", slug="mb-test", status=Visibility.PUBLISHED)
        model = CarModel.objects.create(brand=brand, name="E-Class", status=Visibility.PUBLISHED)
        body = Body.objects.create(model=model, code="W213", status=Visibility.PUBLISHED)
        ver = BodyVersion.objects.create(body=body, restyling=Restyling.PRE, code="mb-e-w213-pre", status=Visibility.PUBLISHED)
        self.product.stock = 2
        self.product.save(update_fields=["stock"])

        req = self.client.get("/").wsgi_request
        _, added1 = cart_service.add_item(req, self.product, 2, version=None)
        _, added2 = cart_service.add_item(req, self.product, 2, version=ver)
        self.assertEqual(added1, 2)
        self.assertEqual(added2, 0)

    def test_crm_telegram_malformed_id_does_not_500_and_non_dead_400_is_not_permanent(self):
        staff = self.User.objects.create_user(
            username="tgadmin@example.ru", password="StrongPassword123!", is_staff=True, is_superuser=True
        )
        self.client.force_login(staff)
        for bad in ("--12345", "¹²³⁴⁵"):
            r = self.client.post(reverse("crm:telegram"), {"action": "add", "chat_id": bad})
            self.assertEqual(r.status_code, 302)

        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps({
            "ok": False, "error_code": 400, "description": "Bad Request: message is too long"
        }).encode()
        with mock.patch("urllib.request.urlopen", return_value=resp), self.assertRaises(telegram.TelegramError) as ctx:
            telegram.api("sendMessage", {"chat_id": 1, "text": "x"})
        self.assertFalse(ctx.exception.permanent)

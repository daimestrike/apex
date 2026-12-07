"""Тесты мобильного REST API v1 (/api/v1/) и push-уведомлений для iOS-приложения APEX."""
import json

from django.contrib.auth import get_user_model
from django.test import TestCase

from api.models import GarageTuningPreset, PushDevice
from cars.models import Body, BodyVersion, Brand, CarModel, Restyling
from catalog.models import Category, Compatibility, CompatStatus, Product, Publication, SaleMode, Section, Slot
from core.models import City, DeliveryMethod, DeliveryTariff, Outbox
from customers.models import Customer, GarageCar


class MobileApiTests(TestCase):
    def setUp(self):
        self.city, _ = City.objects.get_or_create(name="Краснодар", defaults={"region": "Краснодарский край"})
        DeliveryTariff.objects.update_or_create(
            city=self.city, method=DeliveryMethod.PICKUP, defaults={"base_cost": 0, "is_final": True, "is_active": True}
        )
        self.brand, _ = Brand.objects.get_or_create(slug="bmw", defaults={"name": "BMW"})
        self.car_model, _ = CarModel.objects.get_or_create(brand=self.brand, name="5 Series")
        self.body, _ = Body.objects.get_or_create(
            model=self.car_model, code="G30", defaults={"year_from": 2017, "year_to": 2023}
        )
        self.version, _ = BodyVersion.objects.get_or_create(
            body=self.body, restyling=Restyling.REST,
            defaults={"code": "bmw-5-g30-rest", "year_from": 2020, "year_to": 2023},
        )
        self.cat_aero = Category.objects.create(
            section=Section.PARTS, slot=Slot.AERO, name="Спойлеры", slug="spoilers"
        )
        self.product = Product.objects.create(
            section=Section.PARTS, category=self.cat_aero, name="Карбоновый спойлер CS",
            slug="carbon-spoiler-cs", sku="BMW-G30-SP01", sale_mode=SaleMode.IN_STOCK,
            publication=Publication.PUBLISHED, price=2_900_000, stock=5,
        )
        Compatibility.objects.create(product=self.product, version=self.version, status=CompatStatus.CONFIRMED)

        User = get_user_model()
        self.user = User.objects.create_user(username="driver@apex.local", email="driver@apex.local", password="password123")
        self.customer = Customer.objects.create(
            user=self.user, name="Алексей", email="driver@apex.local", phone="+79181112233",
            city=self.city, email_confirmed=True,
        )
        self.car = GarageCar.objects.create(
            customer=self.customer, version=self.version, name="Ночная G30", year=2021, is_primary=True
        )

    def _post_json(self, url, payload, token=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.post(url, data=json.dumps(payload), content_type="application/json", **headers)

    def _patch_json(self, url, payload, token=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.patch(url, data=json.dumps(payload), content_type="application/json", **headers)

    def _get(self, url, token=None):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.get(url, **headers)

    def test_full_ios_flow(self):
        # 1. Guest bootstrap
        resp = self._get("/api/v1/bootstrap/")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["authenticated"])

        # 2. Login
        resp = self._post_json("/api/v1/auth/login/", {
            "email": "driver@apex.local", "password": "password123", "device_name": "iPhone 18 Pro"
        })
        self.assertEqual(resp.status_code, 200)
        token = resp.json()["token"]
        self.assertTrue(token)

        # 3. Garage state + 3D tuning preset sync
        resp = self._get("/api/v1/garage/", token=token)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["car"]["id"], self.car.pk)
        self.assertEqual(data["car"]["version"]["archetype"], "sedan")
        self.assertEqual(len(data["shelf"]), 1)

        resp = self._patch_json(f"/api/v1/garage/cars/{self.car.pk}/tuning/", {
            "paint_hex": "#FF1744",
            "finish": "chameleon",
            "spoiler_style": "time_attack",
            "bodykit_style": "widebody",
            "underglow_enabled": True,
            "underglow_hex": "#00E5FF",
            "stance_drop": 0.85,
            "music_station": "underground",
        }, token=token)
        self.assertEqual(resp.status_code, 200)
        preset = GarageTuningPreset.objects.get(car=self.car)
        self.assertEqual(preset.paint_hex, "#FF1744")
        self.assertEqual(preset.spoiler_style, "time_attack")
        self.assertAlmostEqual(preset.stance_drop, 0.85, places=2)

        # 4. Add product to garage project -> move to cart -> checkout
        resp = self._post_json(f"/api/v1/garage/cars/{self.car.pk}/project/{self.product.pk}/", {"action": "add"}, token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["in_project"])

        resp = self._post_json(f"/api/v1/garage/cars/{self.car.pk}/project/to-cart/", {}, token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["added_qty"], 1)

        resp = self._get("/api/v1/cart/", token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["items_count"], 1)

        resp = self._post_json("/api/v1/checkout/", {
            "delivery_method": DeliveryMethod.PICKUP,
            "comment": "Заберу сам",
            "pd_consent": True,
        }, token=token)
        self.assertEqual(resp.status_code, 201)
        order_number = resp.json()["order"]["number"]

        # 5. Orders list & detail
        resp = self._get(f"/api/v1/orders/{order_number}/", token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["order"]["items"]), 1)

        # 6. Push device registration & test push notification
        resp = self._post_json("/api/v1/push/register/", {
            "token": "deadbeef1234567890abcdef", "sandbox": True, "app_version": "1.0"
        }, token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(PushDevice.objects.filter(customer=self.customer, is_active=True).exists())

        resp = self._post_json("/api/v1/push/test/", {}, token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["queued_devices"], 1)
        self.assertTrue(Outbox.objects.filter(channel="push", to="deadbeef1234567890abcdef").exists())

        # 7. Lead creation (Заявка)
        resp = self._post_json("/api/v1/leads/", {
            "kind": "install",
            "task": "Покраска и установка карбонового обвеса",
            "desired_date": "На следующей неделе",
            "pd_consent": True,
        }, token=token)
        self.assertEqual(resp.status_code, 201)

        resp = self._get("/api/v1/leads/", token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["leads"]), 1)

        # 8. Notifications center & mark read
        resp = self._get("/api/v1/notifications/", token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(resp.json()["unread_count"], 2)
        resp = self._post_json("/api/v1/notifications/read-all/", {}, token=token)
        self.assertEqual(resp.status_code, 200)
        resp = self._get("/api/v1/notifications/", token=token)
        self.assertEqual(resp.json()["unread_count"], 0)

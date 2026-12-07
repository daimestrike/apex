"""Проверки по критериям приёмки из требований (разделы 9 и 16)."""
import io
import json
import shutil
import tempfile
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import ProtectedError, Sum
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from cars.models import Body, BodyVersion, Brand, CarModel, Restyling, Visibility
from cars.selection import CarSelection
from catalog.models import (
    Category, Compatibility, Product, ProductDependency, ProductImage, Publication, SaleMode, Section, Slot,
)
from catalog.services import compat_for, emit_product_events, filter_by_car, snapshot, storefront_products
from core.models import City, DeliveryMethod, DeliveryPayer, DeliveryTariff
from core.services import format_rub, normalize_phone, quote_delivery
from crm.permissions import CONTENT, MANAGER
from crm.services import apply_import, parse_csv, parse_upload
from customers.models import Customer, DiscountRule, GarageCar, LoyaltyEntry, Notification, ProjectItem
from customers.services import loyalty_state
from orders import services
from orders.models import Cart, CartItem, MockProviderPayment, Order, OrderItem, OrderStatus, Payment, PaymentStatus
from orders.payments import PaymentError, apply_event, process_webhook, sign, start_payment

MEDIA = tempfile.mkdtemp()


def png(name="p.png"):
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "red").save(buf, "PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


def clear_reference_data():
    BodyVersion.objects.all().delete()
    Body.objects.all().delete()
    CarModel.objects.all().delete()
    Brand.objects.all().delete()
    Category.objects.all().delete()


def data_migration(name):
    import importlib

    return importlib.import_module(name)


@override_settings(MEDIA_ROOT=MEDIA)
class Base(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        # Data-миграции заполняют справочник и категории (cars 0003, catalog 0003). Здесь тесты строят свои данные
        # с нуля, поэтому справочное наполнение убираем — откатится вместе с транзакцией теста.
        clear_reference_data()
        self.brand = Brand.objects.create(name="BMW", slug="bmw")
        self.model = CarModel.objects.create(brand=self.brand, name="5 Series")
        self.f10 = Body.objects.create(model=self.model, code="F10", year_from=2010, year_to=2017)
        self.g30 = Body.objects.create(model=self.model, code="G30", year_from=2017, year_to=2023)
        self.f10_pre = BodyVersion.objects.create(body=self.f10, restyling=Restyling.PRE, code="bmw-f10-pre")
        self.g30_pre = BodyVersion.objects.create(body=self.g30, restyling=Restyling.PRE, code="bmw-g30-pre")
        self.g30_rest = BodyVersion.objects.create(body=self.g30, restyling=Restyling.REST, code="bmw-g30-rest")
        self.cat = Category.objects.create(name="Оптика", slug="optika")
        self.kit_cat = Category.objects.create(name="Обвесы", slug="obves", section=Section.BODYKIT)
        self.city = City.objects.create(name="Краснодар")
        DeliveryTariff.objects.create(city=self.city, method=DeliveryMethod.PICKUP, base_cost=0, is_final=True)
        DeliveryTariff.objects.create(city=self.city, method=DeliveryMethod.TERMINAL, base_cost=150000, is_final=False,
                                      payer=DeliveryPayer.CARRIER, max_weight_kg=20, max_length_cm=120)

    def product(self, sku="SKU-1", versions=(), price=10000_00, stock=5, publish=True, **kw):
        p = Product.objects.create(sku=sku, name=f"Товар {sku}", slug=sku.lower(), category=kw.pop("category", self.cat),
                                   price=price, stock=stock, pack_weight_g=1000, pack_length_cm=50,
                                   lead_time=kw.pop("lead_time", "10 дней"), **kw)
        ProductImage.objects.create(product=p, image=png(), is_cover=True)
        for v in versions:
            Compatibility.objects.create(product=p, version=v)
        if publish:
            p.publication = Publication.PUBLISHED
            p.save()
        return p

    def user(self, email="buyer@test.local", groups=(), staff=False):
        u = get_user_model().objects.create_user(username=email, email=email, password="pass-12345", is_staff=staff)
        for g in groups:
            u.groups.add(Group.objects.get_or_create(name=g)[0])
        Customer.objects.create(user=u, name="Покупатель", email=email, phone="+79180000000")
        return u

    def make_order(self, product, qty=1, price=None, customer=None):
        customer = customer or Customer.objects.create(name="Гость", phone="+79181111111")
        order = Order.objects.create(customer=customer, name="Гость", phone=customer.phone, city=self.city,
                                     delivery_method=DeliveryMethod.PICKUP, delivery_cost=0, delivery_is_final=True)
        unit = price if price is not None else product.price
        OrderItem.objects.create(order=order, product=product, sku=product.sku, name=product.name, unit="шт",
                                 sale_mode=product.sale_mode, qty=qty, base_price=unit, unit_price=unit,
                                 line_total=unit * qty, compat_status="confirmed")
        services.recalc(order)
        return order


class CompatibilityTests(Base):
    def test_car_filter_shows_only_linked_skus(self):
        fits = self.product("FIT", versions=[self.g30_rest])
        other = self.product("OTHER", versions=[self.f10_pre])
        self.product("NOLINK", versions=[])
        sel = CarSelection(self.brand, self.model, self.g30, self.g30_rest)
        skus = set(filter_by_car(storefront_products(), sel).values_list("sku", flat=True))
        self.assertEqual(skus, {"FIT"})
        self.assertEqual(compat_for(fits, sel)["status"], "confirmed")
        # Нет данных — не совместимость.
        self.assertEqual(compat_for(other, sel)["status"], "unknown")

    def test_switching_car_drops_previous_matches(self):
        self.product("G30ONLY", versions=[self.g30_pre])
        sel_f10 = CarSelection(self.brand, self.model, self.f10, self.f10_pre)
        self.assertFalse(filter_by_car(storefront_products(), sel_f10).exists())

    def test_product_without_photo_can_be_published_and_shows_placeholder(self):
        p = self.product("NOPHOTO", versions=[self.g30_pre], publish=False)
        p.images.all().delete()
        self.assertFalse(p.images.exists())
        self.assertEqual(p.publish_errors(), [])
        p.publication = Publication.PUBLISHED
        p.save()
        response = self.client.get(p.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Фото скоро появится")

    def test_home_popular_tops_up_with_fresh_products(self):
        self.product("FEAT", versions=[self.g30_pre], is_featured=True)
        self.product("PLAIN", versions=[self.g30_pre])
        response = self.client.get("/")
        skus = [p.sku for p in response.context["picks"]]
        self.assertEqual(skus[0], "FEAT")
        self.assertIn("PLAIN", skus)

    def test_empty_section_without_filters_says_coming_soon(self):
        response = self.client.get(reverse("sale"))
        self.assertContains(response, "Сейчас нет товаров со скидкой")
        self.assertNotContains(response, "Попробуйте убрать часть фильтров")

    def test_bodykit_cannot_be_published_in_stock(self):
        kit = self.product("KIT", versions=[self.g30_pre], section=Section.BODYKIT, category=self.kit_cat,
                           sale_mode=SaleMode.IN_STOCK, publish=False)
        self.assertIn("Боди кит продаётся только под заказ", kit.publish_errors())

    def test_publication_requires_body_link(self):
        p = self.product("NOCOMPAT", publish=False)
        self.assertTrue(any("кузову" in e for e in p.publish_errors()))

    def test_search_ru_lat_and_body_code(self):
        from catalog.models import SearchSynonym
        from catalog.services import search

        SearchSynonym.objects.create(term="бмв", replacement="bmw")
        self.product("LAMP-77", versions=[self.g30_pre])
        qs = storefront_products()
        for q in ("BMW", "бмв", "LAMP-77", "G30"):
            self.assertTrue(search(qs, q).exists(), q)
        self.assertFalse(search(qs, "нетакого").exists())

    def test_search_finds_body_by_any_of_its_codes(self):
        from catalog.services import search

        merc = Brand.objects.create(name="Mercedes Benz", slug="mercedes-benz")
        a_class = CarModel.objects.create(brand=merc, name="A-Class", aliases="а-класс")
        body = Body.objects.create(model=a_class, code="W177 / V177")
        version = BodyVersion.objects.create(body=body, restyling=Restyling.PRE, code="mercedes-a-w177-pre")
        self.product("A-LIP", versions=[version])
        qs = storefront_products()
        for q in ("W177", "v177", "а-класс"):
            self.assertTrue(search(qs, q).exists(), q)
        self.assertFalse(search(qs, "177").exists())


class CarDirectoryTests(Base):
    def test_used_version_cannot_be_deleted(self):
        self.product("USED", versions=[self.g30_pre])
        with self.assertRaises(ProtectedError):
            self.g30_pre.delete()

    def test_hidden_brand_removed_from_picker_but_garage_survives(self):
        u = self.user()
        GarageCar.objects.create(customer=u.customer, version=self.g30_pre)
        self.brand.status = Visibility.HIDDEN
        self.brand.save()
        resp = self.client.get(reverse("api_cars") + "?level=model&parent=bmw")
        self.assertEqual(resp.json()["items"], [])
        self.assertEqual(u.customer.cars.count(), 1)
        # Включение родителя не публикует скрытых потомков.
        self.g30_rest.status = Visibility.HIDDEN
        self.g30_rest.save()
        self.brand.status = Visibility.PUBLISHED
        self.brand.save()
        self.assertFalse(BodyVersion.objects.get(pk=self.g30_rest.pk).is_selectable())

    def test_garage_holds_five_cars_including_same_model(self):
        u = self.user()
        self.client.login(username=u.username, password="pass-12345")
        for v in [self.f10_pre, self.g30_pre, self.g30_rest, self.f10_pre, self.g30_pre]:
            r = self.client.post(reverse("garage_add"), {"version": v.pk, "notify": "on"})
            self.assertEqual(r.status_code, 302)
        self.assertEqual(u.customer.cars.count(), 5)
        self.assertEqual(u.customer.cars.filter(is_primary=True).count(), 1)

    def test_garage_hero_shows_selected_car_and_only_its_products(self):
        u = self.user()
        g30 = GarageCar.objects.create(customer=u.customer, version=self.g30_rest, name="Каждый день", is_primary=True)
        GarageCar.objects.create(customer=u.customer, version=self.f10_pre, name="Старая")
        self.product("FITS", versions=[self.g30_rest])
        self.product("KIT", versions=[self.g30_rest], category=self.kit_cat, section=Section.BODYKIT,
                     sale_mode=SaleMode.ON_ORDER)
        self.product("F10-ONLY", versions=[self.f10_pre])
        self.client.login(username=u.username, password="pass-12345")
        resp = self.client.get(reverse("garage_select", args=[g30.pk]))
        self.assertRedirects(resp, reverse("garage"))
        resp = self.client.get(reverse("garage"))
        show = resp.context["showcase"]
        self.assertEqual((show.total, show.parts, show.bodykit), (2, 1, 1))
        self.assertEqual({p.sku for p in show.picks}, {"FITS", "KIT"})
        self.assertTrue(all(p.compat["status"] == "confirmed" for p in show.picks))
        self.assertContains(resp, "g-hero")
        self.assertNotContains(resp, "Товар F10-ONLY")
        # Стрелки переключают на соседнюю машину, меню разделов фильтрует детали этой машины.
        self.assertEqual(resp.context["next_car"].version, self.f10_pre)
        self.assertEqual({p.sku for p in resp.context["shelf"]}, {"FITS", "KIT"})
        kit_tab = self.client.get(reverse("garage") + f"?cat={self.kit_cat.slug}")
        self.assertEqual([p.sku for p in kit_tab.context["shelf"]], ["KIT"])
        self.assertEqual(resp.context["ordered_qty"], 0)
        # На главной тот же hero для выбранной машины и быстрый выбор других машин из гаража.
        home = self.client.get(reverse("home"))
        self.assertContains(home, "car-hero")
        self.assertEqual(home.context["garage_car"], g30)
        self.assertContains(home, reverse("garage_select", args=[g30.pk]) + "?to=home")


class HomeHeroTests(Base):
    def test_landing_uses_real_photo_without_requiring_demo_render(self):
        self.g30_rest.photo = png("real-g30.png")
        self.g30_rest.photo_credit = "Фото: Автор · CC BY-SA 4.0"
        self.g30_rest.photo_url = "https://commons.wikimedia.org/wiki/File:Example.jpg"
        self.g30_rest.save()
        response = self.client.get(reverse("home"))
        self.assertEqual(response.context["hero_versions"], [self.g30_rest])
        # Настоящее фото — в «Популярных моделях», с авторством и ссылкой на источник.
        self.assertContains(response, self.g30_rest.photo.url)
        self.assertContains(response, "Автор · CC BY-SA 4.0")
        self.assertContains(response, self.g30_rest.photo_url)
        self.assertContains(response, 'href="/car/"')  # «Подбор по авто» в шапке
        self.assertContains(response, 'class="xhero"')
        self.assertContains(response, 'fetchpriority="high"', count=1)

    def test_hidden_or_archived_branch_never_appears_in_landing(self):
        self.g30_pre.photo = png("hidden-g30.png")
        self.g30_pre.save()
        for node in (self.brand, self.model, self.g30, self.g30_pre):
            for status in (Visibility.HIDDEN, Visibility.ARCHIVED):
                with self.subTest(node=type(node).__name__, status=status):
                    node.status = status
                    node.save()
                    response = self.client.get(reverse("home"))
                    self.assertEqual(response.context["hero_versions"], [])
                    self.assertNotContains(response, self.g30_pre.photo.url)
            node.status = Visibility.PUBLISHED
            node.save()

    def test_missing_photos_keep_picker_and_primary_action_available(self):
        self.g30_pre.image = png("demo-render.png")
        self.g30_pre.save()
        response = self.client.get(reverse("home"))
        self.assertContains(response, 'class="xhero"')  # первый экран не зависит от фото кузовов
        self.assertContains(response, 'href="/car/"')  # «Подбор по авто» в шапке
        self.assertContains(response, 'id="picker"')
        self.assertNotContains(response, self.g30_pre.image.url)

    def test_selected_car_prefers_customer_photo_then_directory_photo(self):
        self.g30_rest.image = png("demo-render.png")
        self.g30_rest.photo = png("real-directory.png")
        self.g30_rest.photo_credit = "Автор фото кузова"
        self.g30_rest.save()
        user = self.user()
        car = GarageCar.objects.create(customer=user.customer, version=self.g30_rest, is_primary=True)
        self.client.force_login(user)
        self.client.get(reverse("garage_select", args=[car.pk]))
        response = self.client.get(reverse("home"))
        self.assertContains(response, self.g30_rest.photo.url)
        self.assertContains(response, self.g30_rest.photo_credit)
        self.assertNotContains(response, 'class="stage__mirror"')
        car.photo = png("my-own-car.png")
        car.save()
        response = self.client.get(reverse("home"))
        self.assertContains(response, car.photo.url)
        self.assertNotContains(response, self.g30_rest.photo.url)


class GarageProjectTests(Base):
    """Проект тюнинга машины в гараже: зоны, прокачка, обязательные детали и отправка в корзину."""

    def setUp(self):
        super().setUp()
        self.cat.slot = Slot.LIGHTS
        self.cat.save()
        self.kit_cat.slot = Slot.KIT
        self.kit_cat.save()
        self.u = self.user()
        self.car = GarageCar.objects.create(customer=self.u.customer, version=self.g30_rest, is_primary=True)
        self.client.login(username=self.u.username, password="pass-12345")
        self.lights = self.product("LIGHTS", versions=[self.g30_rest])
        self.kit = self.product("KIT", versions=[self.g30_rest], category=self.kit_cat, section=Section.BODYKIT,
                                sale_mode=SaleMode.ON_ORDER, lead_time="30–45 дней")
        self.f10_only = self.product("F10", versions=[self.f10_pre])

    def toggle(self, product, **data):
        return self.client.post(reverse("project_toggle", args=[self.car.pk, product.pk]), data)

    def test_only_compatible_parts_go_to_project(self):
        self.toggle(self.lights)
        self.toggle(self.f10_only)
        self.assertEqual(list(self.car.project.values_list("product__sku", flat=True)), ["LIGHTS"])
        self.toggle(self.lights, action="remove")
        self.assertFalse(self.car.project.exists())

    def test_strangers_cannot_touch_project(self):
        other = self.user("other@test.local")
        self.client.login(username=other.username, password="pass-12345")
        self.assertEqual(self.toggle(self.lights).status_code, 404)

    def test_garage_shows_zones_tuning_and_project_totals(self):
        self.toggle(self.lights)
        self.toggle(self.kit)
        state = self.client.get(reverse("garage")).context
        self.assertEqual({s.slot: s.state for s in state["slots"]}, {"lights": "project", "kit": "project"})
        self.assertEqual(state["tune"]["pct"], 100)
        project = state["project"]
        self.assertEqual(project.total, self.lights.price + self.kit.price)
        self.assertFalse(project.all_in_stock)
        self.assertEqual(project.eta_days, 45)

    def test_vehicle_presentation_preserves_photo_credit_and_category_selection(self):
        self.g30_rest.photo = png("g30.png")
        self.g30_rest.photo_spots = {"lights": [88, 47]}
        self.g30_rest.photo_credit = "Фото: Автор, CC BY-SA 4.0"
        self.g30_rest.save()
        self.product("KIT2", versions=[self.g30_rest], category=self.kit_cat, section=Section.BODYKIT)
        resp = self.client.get(reverse("garage"))
        self.assertEqual({s.slot: (s.x, s.y) for s in resp.context["slots"]}, {"lights": (88, 47), "kit": (None, None)})
        self.assertContains(resp, self.g30_rest.photo.url)
        self.assertContains(resp, "Фото: Автор, CC BY-SA 4.0")
        self.assertNotContains(resp, 'class="hotspot ')  # чистый кадр; подбор перенесён в разделы ниже
        self.assertContains(resp, 'aria-label="Разделы тюнинга"')

    def test_required_part_is_suggested(self):
        ProductDependency.objects.create(product=self.lights, depends_on=self.kit, kind=ProductDependency.Kind.REQUIRED)
        self.toggle(self.lights)
        missing = self.client.get(reverse("garage")).context["project"].missing
        self.assertEqual([d.depends_on.sku for d in missing], ["KIT"])

    def test_project_goes_to_cart_with_the_car_and_clears(self):
        self.toggle(self.lights)
        self.toggle(self.kit)
        resp = self.client.post(reverse("project_to_cart", args=[self.car.pk]))
        self.assertRedirects(resp, reverse("cart"))
        cart = self.client.get(reverse("cart"))
        self.assertContains(cart, "Товар LIGHTS")
        self.assertContains(cart, "Товар KIT")
        from orders.models import CartItem
        self.assertEqual(set(CartItem.objects.values_list("version", flat=True)), {self.g30_rest.pk})
        self.assertFalse(ProjectItem.objects.filter(car=self.car).exists())


class NotificationTests(Base):
    def test_publish_notifies_only_compatible_owner_once(self):
        owner = self.user("owner@test.local")
        GarageCar.objects.create(customer=owner.customer, version=self.g30_pre, name="Первая")
        GarageCar.objects.create(customer=owner.customer, version=self.g30_rest, name="Вторая")
        stranger = self.user("stranger@test.local")
        GarageCar.objects.create(customer=stranger.customer, version=self.f10_pre)

        p = self.product("NEW", versions=[self.g30_pre, self.g30_rest], publish=False)
        before = snapshot(p)
        p.publication = Publication.PUBLISHED
        p.save()
        emit_product_events(p, before)
        emit_product_events(p, before)  # повтор обработки события
        notes = Notification.objects.filter(customer=owner.customer)
        self.assertEqual(notes.count(), 1)
        self.assertIn("Первая", notes[0].cars)
        self.assertIn("Вторая", notes[0].cars)
        self.assertFalse(Notification.objects.filter(customer=stranger.customer).exists())

        # Изменение только текста не запускает рассылку.
        before = snapshot(p)
        p.description = "Новый текст"
        p.save()
        emit_product_events(p, before)
        self.assertEqual(Notification.objects.count(), 1)

    def test_back_in_stock(self):
        owner = self.user()
        GarageCar.objects.create(customer=owner.customer, version=self.g30_pre)
        p = self.product("STOCK", versions=[self.g30_pre], stock=1)
        before = {"publication": Publication.PUBLISHED, "available": 0, "sale_mode": SaleMode.IN_STOCK}
        emit_product_events(p, before)
        self.assertTrue(Notification.objects.filter(kind="stock").exists())

    def test_disabled_subscription_excluded(self):
        owner = self.user()
        GarageCar.objects.create(customer=owner.customer, version=self.g30_pre, notify=False)
        p = self.product("MUTED", versions=[self.g30_pre], publish=False)
        before = snapshot(p)
        p.publication = Publication.PUBLISHED
        p.save()
        emit_product_events(p, before)
        self.assertFalse(Notification.objects.exists())


class LoyaltyTests(Base):
    def setUp(self):
        super().setUp()
        rule = DiscountRule.get()
        rule.is_active, rule.percent = True, Decimal("5")
        rule.save()
        self.customer = Customer.objects.create(name="VIP", phone="+79182222222")

    def _turnover(self, kopecks):
        LoyaltyEntry.objects.filter(customer=self.customer).delete()
        LoyaltyEntry.objects.create(customer=self.customer, kind="manual", amount=kopecks, reason="тест")
        return loyalty_state(self.customer).percent

    def test_threshold_is_inclusive(self):
        self.assertEqual(self._turnover(99_999_999), 0)
        self.assertEqual(self._turnover(100_000_000), Decimal("5"))
        self.assertEqual(self._turnover(100_000_001), Decimal("5"))

    def test_inactive_rule_promises_nothing(self):
        rule = DiscountRule.get()
        rule.is_active = False
        rule.save()
        self.assertEqual(self._turnover(200_000_000), 0)

    def test_accrual_only_after_fulfilled_and_paid_without_delivery(self):
        p = self.product("LOY", versions=[self.g30_pre], price=500_000_00, stock=3)
        order = self.make_order(p, qty=2, customer=self.customer)
        order.delivery_cost = 300_00
        order.save()
        services.confirm_order(order, None)
        order.refresh_from_db()
        # Частичная оплата без исполнения — не накопление.
        payment = Payment.objects.create(order=order, provider="mock", external_id="x1", amount=order.payable_amount,
                                         offer_version=order.offer_version)
        apply_event("e1", "payment.succeeded", "x1", payment.amount, {})
        apply_event("e1", "payment.succeeded", "x1", payment.amount, {})  # повтор уведомления
        self.assertEqual(Payment.objects.filter(status="succeeded").count(), 1)
        self.assertEqual(loyalty_state(self.customer).turnover, 0)
        services.set_status(order, OrderStatus.READY, None)
        services.set_status(order, OrderStatus.FULFILLED, None)
        # Доставка (300 ₽) не входит в оборот.
        self.assertEqual(loyalty_state(self.customer).turnover, 1_000_000_00)
        self.assertEqual(loyalty_state(self.customer).percent, Decimal("5"))
        # Частичный возврат уменьшает оборот на возвращённые позиции.
        order.refresh_from_db()
        item = order.items.first()
        services.refund(order, {item.pk: 1}, "брак", None)
        self.assertEqual(loyalty_state(self.customer).turnover, 500_000_00)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PARTIAL_REFUND)
        p.refresh_from_db()
        self.assertEqual((p.stock, p.reserved), (1, 0))

    def test_discount_never_negative_and_excludes_sale(self):
        from catalog.models import SaleEntry
        from orders.cart import price_product

        p = self.product("SALE", versions=[self.g30_pre], price=1000_00)
        SaleEntry.objects.create(product=p, sale_price=800_00)
        priced = price_product(Product.objects.get(pk=p.pk), Decimal("5"), DiscountRule.get())
        self.assertEqual(priced.unit_price, 800_00)  # по умолчанию не суммируется с распродажей
        priced = price_product(Product.objects.get(pk=p.pk), Decimal("100"), DiscountRule.get())
        self.assertGreaterEqual(priced.unit_price, 0)


class OrderFlowTests(Base):
    def _checkout(self, key="k1", **extra):
        data = {"name": "Иван", "phone": "8 918 123-45-67", "city": self.city.pk, "delivery_method": "pickup",
                "idempotency_key": key, "pd_consent": "on"}
        data.update(extra)
        return self.client.post(reverse("checkout"), data)

    def test_double_submit_creates_one_order(self):
        p = self.product("ONE", versions=[self.g30_pre])
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1})
        self._checkout()
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1})
        self._checkout()
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Order.objects.get().phone, "+79181234567")

    def test_invalid_phone_rejected(self):
        p = self.product("PH", versions=[self.g30_pre])
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1})
        r = self._checkout(phone="12345")
        self.assertContains(r, "российский номер")
        self.assertFalse(Order.objects.exists())

    def test_price_change_requires_consent(self):
        p = self.product("PRC", versions=[self.g30_pre], price=1000_00)
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1})
        Product.objects.filter(pk=p.pk).update(price=1200_00)
        r = self._checkout()
        self.assertContains(r, "Цена изменилась")
        self.assertFalse(Order.objects.exists())
        self._checkout(key="k2", accept_prices="on")
        self.assertEqual(Order.objects.get().items_total, 1200_00)

    def test_zero_price_cannot_be_bought(self):
        p = self.product("NOPRICE", versions=[self.g30_pre], price=None)
        r = self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1})
        self.assertIn("kind=price", r["Location"])

    def test_order_number_alone_gives_no_access(self):
        order = self.make_order(self.product("ACC", versions=[self.g30_pre]))
        self.assertEqual(self.client.get(reverse("order_detail", args=[order.number])).status_code, 404)
        self.assertEqual(self.client.get(order.get_absolute_url()).status_code, 200)

    def test_last_unit_cannot_be_sold_twice(self):
        p = self.product("LAST", versions=[self.g30_pre], stock=1)
        a, b = self.make_order(p), self.make_order(p)
        services.confirm_order(a, None)
        with self.assertRaises(services.OrderError):
            services.confirm_order(b, None)
        services.cancel_order(a, None, "клиент передумал")
        p.refresh_from_db()
        self.assertEqual(p.reserved, 0)

    def test_unknown_delivery_blocks_payment(self):
        p = self.product("DLV", versions=[self.g30_pre])
        order = self.make_order(p)
        order.delivery_cost, order.delivery_is_final = None, False
        order.save()
        self.assertFalse(order.is_total_final)
        with self.assertRaises(services.OrderError):
            services.confirm_order(order, None)

    def test_bulky_item_gets_no_parcel_tariff(self):
        bulky = self.product("BULKY", versions=[self.g30_pre])
        bulky.pack_length_cm = 200
        quote = quote_delivery(self.city, DeliveryMethod.TERMINAL, [(bulky, 1)])
        self.assertIsNone(quote.cost)
        small = self.product("SMALL", versions=[self.g30_pre])
        quote = quote_delivery(self.city, DeliveryMethod.TERMINAL, [(small, 1)])
        self.assertEqual(quote.cost, 150000)
        self.assertFalse(quote.is_final)
        self.assertEqual(quote.to_shop, 0)  # платится перевозчику, а не магазину

    def test_incompatible_item_creates_lead(self):
        from crm.models import Lead

        p = self.product("NOFIT", versions=[self.f10_pre])
        session = self.client.session
        session["car"] = CarSelection(self.brand, self.model, self.g30, self.g30_pre).to_session()
        session.save()
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1})
        self._checkout(version=self.g30_pre.pk)
        order = Order.objects.get()
        self.assertEqual(order.items.get().compat_status, "unknown")
        self.assertTrue(Lead.objects.filter(kind="compat", orders=order).exists())


class PaymentTests(Base):
    def setUp(self):
        super().setUp()
        self.order = self.make_order(self.product("PAY", versions=[self.g30_pre]))
        services.confirm_order(self.order, None)
        self.order.refresh_from_db()

    def test_payment_amount_comes_from_server(self):
        start_payment(self.order, "/")
        payment = self.order.payments.get()
        self.assertEqual(payment.amount, self.order.payable_amount)

    def test_bad_signature_and_mismatch(self):
        start_payment(self.order, "/")
        payment = self.order.payments.get()
        body = json.dumps({"event_id": "a", "type": "payment.succeeded", "external_id": payment.external_id,
                           "amount": payment.amount}).encode()
        with self.assertRaises(PaymentError):
            process_webhook(body, "forged")
        tampered = json.dumps({"event_id": "b", "type": "payment.succeeded", "external_id": payment.external_id,
                               "amount": 1}).encode()
        self.assertEqual(process_webhook(tampered, sign(tampered)), "amount mismatch")
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, PaymentStatus.AWAITING)

    def test_webhook_rejects_malformed_payload_without_500(self):
        for body in (b"not json", b"[]", b"{}", b'{"event_id": "x"}'):
            with self.subTest(body=body), self.assertRaises(PaymentError):
                process_webhook(body, sign(body))
        body = b"[]"
        response = self.client.post(reverse("payment_webhook"), data=body, content_type="application/json",
                                    HTTP_X_SIGNATURE=sign(body))
        self.assertEqual(response.status_code, 400)

    def test_return_from_payment_page_does_not_mark_paid(self):
        url = start_payment(self.order, "/")
        self.client.get(self.order.get_absolute_url() + "&payment=return")
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, PaymentStatus.AWAITING)
        # Провайдер подтвердил — статус меняется.
        self.client.post(url, {"result": "success"})
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, PaymentStatus.PAID)

    def test_failed_payment_allows_retry_without_new_order(self):
        url = start_payment(self.order, "/")
        self.client.post(url, {"result": "fail"})
        url2 = start_payment(self.order, "/")
        self.assertNotEqual(url, url2)
        self.assertEqual(Order.objects.count(), 1)


class StoreLogicTests(Base):
    """Корзина по остатку, истечение предложения, поздняя оплата, безопасный редирект."""

    def test_cart_never_holds_more_than_stock(self):
        p = self.product("STK", versions=[self.g30_pre], stock=7)
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 5})
        r = self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 5}, follow=True)
        self.assertEqual(CartItem.objects.get(product=p).qty, 7)
        self.assertContains(r, "в наличии только 7, в корзине 7")
        item = CartItem.objects.get(product=p)
        self.client.post(reverse("cart_update", args=[item.pk]), {"qty": 20})
        self.assertEqual(CartItem.objects.get(pk=item.pk).qty, 7)

    def test_empty_quantity_does_not_remove_item_and_enter_updates(self):
        p = self.product("EMP", versions=[self.g30_pre])
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 2})
        item = CartItem.objects.get(product=p)
        self.client.post(reverse("cart_update", args=[item.pk]), {"qty": ""})
        self.assertEqual(CartItem.objects.get(pk=item.pk).qty, 2)
        # первая кнопка формы (по ней срабатывает Enter) — не «Удалить»
        html = self.client.get(reverse("cart")).content.decode()
        form = html[html.index(reverse("cart_update", args=[item.pk])):]
        self.assertLess(form.index("Обновить"), form.index('name="remove"'))

    def test_sold_out_item_is_not_added(self):
        p = self.product("OUT", versions=[self.g30_pre], stock=0)
        r = self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1}, follow=True)
        self.assertContains(r, "закончился на складе")
        self.assertFalse(CartItem.objects.exists())

    def test_on_order_item_is_not_limited_by_stock(self):
        p = self.product("ORD", versions=[self.g30_pre], stock=0, sale_mode=SaleMode.ON_ORDER)
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 3})
        self.assertEqual(CartItem.objects.get(product=p).qty, 3)

    def test_add_to_cart_never_redirects_off_site(self):
        p = self.product("NXT", versions=[self.g30_pre])
        r = self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1, "next": "https://evil.example/"})
        self.assertEqual(r["Location"], reverse("cart"))
        r = self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1, "next": "/parts/"})
        self.assertEqual(r["Location"], "/parts/")

    def test_expired_offer_releases_reserve_and_returns_to_manager(self):
        from datetime import timedelta

        from django.utils import timezone

        p = self.product("EXP", versions=[self.g30_pre], stock=1)
        order = services.confirm_order(self.make_order(p), None)
        start_payment(order, "/")  # клиент открыл оплату, но не заплатил
        Order.objects.filter(pk=order.pk).update(confirmed_until=timezone.now() - timedelta(minutes=1))
        self.assertEqual(services.expire_offers(), 1)
        order.refresh_from_db()
        p.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.reserved), ("checking", "not_issued", False))
        self.assertEqual(p.reserved, 0)
        self.assertEqual(order.offer_version, 2)
        self.assertTrue(order.next_action_note.startswith("Срок предложения истёк"))
        self.assertFalse(order.payments.filter(status="pending").exists())
        self.assertTrue(order.customer.notifications.filter(title__contains="истёк").exists())
        self.assertEqual(services.expire_offers(), 0)  # повтор ничего не делает

    def test_paid_but_unnotified_order_is_not_expired(self):
        from datetime import timedelta

        from django.utils import timezone

        order = services.confirm_order(self.make_order(self.product("RCN", versions=[self.g30_pre])), None)
        start_payment(order, "/")
        payment = order.payments.get()
        MockProviderPayment.objects.filter(external_id=payment.external_id).update(status="succeeded")  # уведомление потерялось
        Order.objects.filter(pk=order.pk).update(confirmed_until=timezone.now() - timedelta(minutes=1))
        self.assertEqual(services.expire_offers(), 0)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("confirmed", "paid"))

    def test_payment_for_cancelled_order_is_flagged_for_refund(self):
        from crm import dashboard

        order = services.confirm_order(self.make_order(self.product("LATE", versions=[self.g30_pre])), None)
        url = start_payment(order, "/")
        services.cancel_order(order, None, "клиент передумал")
        self.client.post(url, {"result": "success"})  # провайдер всё равно провёл оплату
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertIn("отменённому заказу", order.next_action_note)
        labels = [a["label"] for a in dashboard.attention()]
        self.assertIn("отменённых заказов с оплатой — нужен возврат", labels)

    def test_regular_payment_creates_no_manager_task(self):
        order = services.confirm_order(self.make_order(self.product("OKPAY", versions=[self.g30_pre])), None)
        self.client.post(start_payment(order, "/"), {"result": "success"})
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.next_action_note), (PaymentStatus.PAID, ""))


class MoneyIntegrityTests(Base):
    """Деньги после правок заказа, возвраты, вес посылки, оборот скидки, корзина при входе."""

    def setUp(self):
        super().setUp()
        from crm.permissions import SENIOR

        self.senior = self.user("senior@test.local", groups=[SENIOR], staff=True)

    def _paid_order(self, price=1000_00, qty=1, stock=5):
        order = services.confirm_order(self.make_order(self.product("PD", versions=[self.g30_pre], price=price,
                                                                    stock=stock), qty=qty), None)
        self.client.post(start_payment(order, "/"), {"result": "success"})
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        return order

    def _crm(self, order, **data):
        self.client.force_login(self.senior)
        return self.client.post(reverse("crm:order", args=[order.pk]), data)

    def test_raising_price_of_paid_order_requires_extra_payment(self):
        order = self._paid_order()
        item = order.items.get()
        self._crm(order, action="item", item=item.pk, unit_price="1500", qty=1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PARTIAL)
        services.confirm_order(order, None)
        order.refresh_from_db()
        self.assertTrue(order.can_pay)  # клиент доплачивает разницу
        with self.assertRaises(services.OrderError):
            services.set_status(order, OrderStatus.READY, None)  # без доплаты не отгружаем

    def test_lowering_price_of_paid_order_flags_overpayment(self):
        order = self._paid_order()
        self._crm(order, action="item", item=order.items.get().pk, unit_price="800", qty=1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertIn("Переплата 200", order.next_action_note)

    def test_refund_cannot_exceed_money_received(self):
        order = services.confirm_order(self.make_order(self.product("PART", versions=[self.g30_pre]), qty=2), None)
        services.mark_paid_manual(order, None, 1000_00, "cash")  # из 20 000 ₽ получено 1 000 ₽
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PARTIAL)
        with self.assertRaises(services.OrderError):
            services.refund(order, {order.items.get().pk: 1}, "брак", None)

    def test_negative_money_is_formatted_with_correct_kopecks(self):
        self.assertEqual(format_rub(-1234550), "-12\u00a0345,50\u00a0₽")
        self.assertEqual(format_rub(-1), "-0,01\u00a0₽")
        self.assertEqual(format_rub(1234550), "12\u00a0345,50\u00a0₽")

    def test_unknown_status_from_crm_is_rejected_without_crash(self):
        order = services.confirm_order(self.make_order(self.product("BAD", versions=[self.g30_pre])), None)
        response = self._crm(order, action="status", status="not-a-status", reason="")
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.CONFIRMED)
        self.assertContains(self.client.get(response["Location"]), "Неизвестный статус заказа")

    def test_tariff_weight_limit_applies_to_whole_parcel(self):
        part = self.product("HEAVY", versions=[self.g30_pre])
        part.pack_weight_g = 3000  # 3 кг, лимит тарифа 20 кг
        self.assertEqual(quote_delivery(self.city, DeliveryMethod.TERMINAL, [(part, 2)]).cost, 150000)
        quote = quote_delivery(self.city, DeliveryMethod.TERMINAL, [(part, 10)])
        self.assertIsNone(quote.cost)
        self.assertIn("рассчитает менеджер", quote.note)

    def test_items_refunded_before_fulfilment_do_not_count_for_loyalty(self):
        order = self._paid_order(qty=2)
        services.refund(order, {order.items.get().pk: 1}, "клиент отказался от одной", self.senior)
        order = services.set_status(order, OrderStatus.PICKING, None)
        order = services.set_status(order, OrderStatus.READY, None)
        services.set_status(order, OrderStatus.FULFILLED, None)
        self.assertEqual(LoyaltyEntry.objects.filter(order=order).aggregate(s=Sum("amount"))["s"], 1000_00)

    def test_refunded_before_shipment_units_stay_in_stock(self):
        p = self.product("PART3", versions=[self.g30_pre], stock=5)
        order = services.confirm_order(self.make_order(p, qty=2), None)
        self.client.post(start_payment(order, "/"), {"result": "success"})
        order.refresh_from_db()
        services.refund(order, {order.items.get().pk: 1}, "брак", self.senior)
        services.set_status(order, OrderStatus.PICKING, None)
        services.set_status(order, OrderStatus.READY, None)
        services.set_status(order, OrderStatus.FULFILLED, None)
        p.refresh_from_db()
        self.assertEqual((p.stock, p.reserved), (4, 0))  # вернули одну штуку, а не две

    def test_saved_cart_follows_customer_across_logins(self):
        u = self.user("cart@test.local")
        p = self.product("KEEP", versions=[self.g30_pre])
        self.client.login(username=u.username, password="pass-12345")  # города в сессии нет
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 2})
        self.client.logout()
        self.assertFalse(self.client.get(reverse("cart")).context["summary"].lines)
        self.client.login(username=u.username, password="pass-12345")
        lines = self.client.get(reverse("cart")).context["summary"].lines
        self.assertEqual([(line.product.sku, line.qty) for line in lines], [("KEEP", 2)])

    def test_guest_cart_is_kept_on_login(self):
        u = self.user("guest2@test.local")
        p = self.product("GUEST", versions=[self.g30_pre])
        self.client.post(reverse("cart_add", args=[p.pk]), {"qty": 1})
        self.client.login(username=u.username, password="pass-12345")
        self.assertEqual(Cart.objects.get(items__product=p).customer.user, u)


class ImportAndRolesTests(Base):
    def test_import_preview_errors_and_no_duplicates(self):
        csv_text = (
            "sku;name;category;price;sale_mode;compat\n"
            "IMP-1;Фара;optika;1000;в наличии;bmw-g30-pre\n"
            "IMP-2;Без категории;;500;в наличии;\n"
            "IMP-3;Плохой режим;optika;500;третий;\n"
        )
        parsed = parse_csv(csv_text)
        errors = {r["line"]: r["errors"] for r in parsed["rows"]}
        self.assertEqual(errors[2], [])
        self.assertTrue(errors[3])
        self.assertTrue(errors[4])
        self.assertFalse(Product.objects.filter(sku="IMP-1").exists())  # предпросмотр не пишет в базу
        apply_import(parsed, None)
        apply_import(parse_csv(csv_text), None)
        self.assertEqual(Product.objects.filter(sku="IMP-1").count(), 1)
        # Колонки нет в файле — значение не обнуляется.
        apply_import(parse_csv("sku;price\nIMP-1;2000\n"), None)
        p = Product.objects.get(sku="IMP-1")
        self.assertEqual((p.price, p.name), (200000, "Фара"))

    def xlsx_upload(self, headers, *rows):
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "Товары"
        ws.append(headers)
        for row in rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        return SimpleUploadedFile("cards.xlsx", buf.getvalue())

    def test_import_xlsx_template_with_russian_headers(self):
        headers = ["SKU *", "Название *", "Категория *", "Цена, ₽", "Старая цена, ₽", "Остаток", "Требуется окраска",
                   "SEO title", "Состав поставки", "Вес места брутто, г", "Ширина места, см",
                   "Совместимость (коды через ;)", "Статус совместимости", "Код фабрики"]
        upload = self.xlsx_upload(
            headers,
            ["X-1", "Фара", "Оптика", 7700, 8000, 5, "да", "Фара BMW", "Фара — 1 шт.\nКрепёж", 2500, 30,
             "bmw-g30-pre; bmw-g30-rest", "Требует проверки", "ZST-1"],
            ["X-2", "Длинные", "optika", 100, None, 1, "может быть", "x" * 161, None, None, None, "bmw-nope", None, None],
            [None, None, None, None, None, None, None, None, None, None, None, None, None, None],  # пустая строка
        )
        parsed = parse_upload(upload)
        self.assertEqual(parsed["unknown_columns"], ["Код фабрики"])
        self.assertEqual(len(parsed["rows"]), 2)
        ok, bad = parsed["rows"]
        self.assertEqual(ok["errors"], [])
        self.assertEqual(len(bad["errors"]), 3)  # окраска, длина SEO title, неизвестный кузов
        apply_import(parsed, None)
        p = Product.objects.get(sku="X-1")
        self.assertEqual((p.category, p.price, p.old_price, p.stock), (self.cat, 770000, 800000, 5))
        self.assertTrue(p.needs_painting)
        self.assertEqual((p.seo_title, p.kit_contents, p.pack_weight_g, p.pack_width_cm),
                         ("Фара BMW", "Фара — 1 шт.\nКрепёж", 2500, 30))
        self.assertEqual(set(p.compatibility.values_list("status", flat=True)), {"needs_check"})
        self.assertEqual(p.compatibility.count(), 2)
        self.assertFalse(Product.objects.filter(sku="X-2").exists())

    def test_import_page_accepts_xlsx(self):
        u = self.user("content2@test.local", groups=[CONTENT], staff=True)
        self.client.login(username=u.username, password="pass-12345")
        upload = self.xlsx_upload(["SKU", "Название", "Категория"], ["X-3", "Фара", "Оптика"])
        resp = self.client.post(reverse("crm:import"), {"file": upload, "empty_mode": "ignore"})
        self.assertContains(resp, "Применить 1 строк")

    def test_content_manager_has_no_order_access(self):
        u = self.user("content@test.local", groups=[CONTENT], staff=True)
        self.client.login(username=u.username, password="pass-12345")
        self.assertEqual(self.client.get(reverse("crm:orders")).status_code, 403)
        self.assertEqual(self.client.get(reverse("crm:products")).status_code, 200)

    def test_manager_cannot_change_prices(self):
        u = self.user("mgr@test.local", groups=[MANAGER], staff=True)
        self.client.login(username=u.username, password="pass-12345")
        order = self.make_order(self.product("MGR", versions=[self.g30_pre]))
        item = order.items.get()
        self.client.post(reverse("crm:order", args=[order.pk]), {"action": "item", "item": item.pk,
                                                                 "unit_price": "1", "qty": 1})
        item.refresh_from_db()
        self.assertEqual(item.unit_price, 10000_00)

    def test_corrupted_upload_rejected(self):
        from django.core.exceptions import ValidationError
        from core.services import validate_image

        with self.assertRaises(ValidationError):
            validate_image(SimpleUploadedFile("fake.jpg", b"not an image", content_type="image/jpeg"))

    def test_phone_normalization(self):
        self.assertEqual(normalize_phone("8 (918) 123-45-67"), "+79181234567")
        self.assertEqual(normalize_phone("9181234567"), "+79181234567")
        self.assertIsNone(normalize_phone("12345"))


class LeadFormTests(Base):
    def test_lead_with_photos_keeps_context(self):
        from crm.models import Lead

        r = self.client.post(reverse("lead_form") + "?kind=install", {
            "kind": "install", "name": "Пётр", "phone": "+7 918 555-44-33", "car_text": "BMW X5 2020",
            "task": "Установить обвес", "sku": "SKU-X", "photos": [png("a.png"), png("b.png")], "pd_consent": "on",
        })
        self.assertEqual(r.status_code, 200)
        lead = Lead.objects.get()
        self.assertEqual((lead.kind, lead.sku, lead.photos.count()), ("install", "SKU-X", 2))

    def test_bad_attachment_rejected(self):
        from crm.models import Lead

        self.client.post(reverse("lead_form"), {
            "kind": "selection", "name": "Пётр", "phone": "+79185554433", "car_text": "x", "task": "y", "pd_consent": "on",
            "photos": [SimpleUploadedFile("fake.jpg", b"not an image", content_type="image/jpeg")],
        })
        self.assertFalse(Lead.objects.exists())


    def test_form_page_kinds_product_card_and_compat_for_selected_car(self):
        spoiler = self.product("APX-1", versions=[self.g30_rest], price=17900_00)
        draft = self.product("APX-DRAFT", publish=False)
        url = reverse("lead_form")
        r = self.client.get(url, {"kind": "compat", "sku": spoiler.sku})
        self.assertContains(r, '<h1 class="display-title" data-lf-title>Проверка совместимости</h1>', html=False)
        self.assertContains(r, 'value="compat" checked')
        self.assertContains(r, 'name="kind"', count=4)
        self.assertContains(r, spoiler.name)
        self.assertContains(r, "BMW 5 Series G30 рестайлинг")  # «Подходит по каталогу»
        self.assertNotContains(r, "lf-compat")  # машина не выбрана — сравнивать не с чем
        self.assertNotContains(self.client.get(url, {"sku": draft.sku}), draft.name)

        self.client.get(reverse("select_car"), {"ver": self.g30_rest.pk})
        r = self.client.get(url, {"kind": "compat", "sku": spoiler.sku})
        self.assertContains(r, "lf-compat is-confirmed")
        self.client.get(reverse("select_car"), {"ver": self.f10_pre.pk})
        self.assertContains(self.client.get(url, {"kind": "compat", "sku": spoiler.sku}), "lf-compat is-unknown")  # о F10 данных нет — проверит менеджер

    def test_invalid_post_shows_the_car_from_the_form_not_the_session(self):
        self.client.get(reverse("select_car"), {"ver": self.g30_rest.pk})
        r = self.client.post(reverse("lead_form"), {"kind": "install", "name": "", "phone": "", "task": ""})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.context["selection"])
        self.assertContains(r, "Выберите автомобиль в подборщике или опишите его")
        self.assertContains(r, 'value="install" checked')
        self.assertNotContains(r, 'data-kind-only="install" hidden')  # дата установки видна для «Установки»
        r = self.client.post(reverse("lead_form"), {"kind": "selection", "version": self.f10_pre.pk, "task": ""})
        self.assertEqual(r.context["selection"].version, self.f10_pre)


class CrmWorkspaceTests(Base):
    """Сводка, поиск и фильтры CRM: задачи сотрудника, показатели, просрочки."""

    def setUp(self):
        super().setUp()
        self.mgr = self.user("mgr@test.local", groups=[MANAGER], staff=True)
        self.client.login(username=self.mgr.username, password="pass-12345")
        self.lamp = self.product("LAMP", versions=[self.g30_rest], price=50000_00)

    def test_customer_cannot_be_merged_with_itself(self):
        from crm.services import merge_customers

        customer = Customer.objects.create(name="X", phone="+79180000002")
        with self.assertRaises(ValueError):
            merge_customers(customer, customer, self.mgr)
        customer.refresh_from_db()
        self.assertIsNone(customer.merged_into_id)

    def test_dashboard_shows_my_tasks_kpi_and_overdue(self):
        from datetime import timedelta

        from django.utils import timezone

        from crm.models import Lead

        other = self.user("other@test.local", groups=[MANAGER], staff=True)
        mine = self.make_order(self.lamp)
        mine.manager, mine.next_action_at, mine.next_action_note = self.mgr, timezone.now() - timedelta(hours=1), "Перезвонить"
        mine.payment_status = PaymentStatus.PAID
        mine.save()
        foreign = self.make_order(self.lamp)
        foreign.manager, foreign.next_action_at = other, timezone.now() - timedelta(hours=1)
        foreign.save()
        Lead.objects.create(name="Новый", phone="+79180000001", task="Подбор")
        ctx = self.client.get(reverse("crm:dashboard")).context
        tasks = ctx["tasks"]
        self.assertEqual([t.title for t in tasks if t.kind == "order"], [f"Заказ {mine.number}"])  # чужой заказ не в моих задачах
        self.assertTrue(tasks[0].overdue)
        self.assertTrue(any(t.kind == "lead" for t in tasks))  # новое обращение без ответственного — тоже задача
        self.assertEqual(ctx["kpi"]["revenue"], 50000_00)
        self.assertEqual(ctx["kpi"]["avg"], 50000_00)
        overdue = next(a for a in ctx["attention"] if "просроч" in a["label"])
        self.assertEqual(overdue["n"], 2)
        listed = self.client.get(reverse("crm:orders") + "?overdue=1").context["page"]
        self.assertEqual({o.pk for o in listed}, {mine.pk, foreign.pk})

    def test_search_jumps_to_exact_order_and_finds_by_phone(self):
        order = self.make_order(self.lamp)
        self.assertRedirects(self.client.get(reverse("crm:search"), {"q": order.number}), reverse("crm:order", args=[order.pk]))
        resp = self.client.get(reverse("crm:search"), {"q": "8 918 111-11-11"})
        self.assertEqual([o.pk for o in resp.context["orders"]], [order.pk])
        self.assertEqual(self.client.get(reverse("crm:search"), {"q": "нетакого"}).context["total"], 0)

    def test_order_card_shows_progress_and_content_role_sees_only_catalog(self):
        order = self.make_order(self.lamp)
        steps = self.client.get(reverse("crm:order", args=[order.pk])).context["steps"]
        self.assertEqual([s["state"] for s in steps][:2], ["current", "todo"])
        content = self.user("content@test.local", groups=[CONTENT], staff=True)
        self.client.login(username=content.username, password="pass-12345")
        resp = self.client.get(reverse("crm:dashboard"))
        self.assertNotIn("tasks", resp.context)
        self.assertEqual(self.client.get(reverse("crm:search"), {"q": order.number}).status_code, 200)  # без доступа к заказам — без перехода

class HomeHeroFlowTests(Base):
    def test_home_picker_returns_to_home_with_selected_car(self):
        response = self.client.get(reverse("select_car"), {"ver": self.g30_rest.pk, "to": "home"})
        self.assertRedirects(response, reverse("home"))
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Каталог настроен под этот автомобиль.")
        self.assertContains(page, "Смотреть детали")
        self.assertNotContains(page, "Вдохновение /")

    def test_reset_returns_home_to_vehicle_selection(self):
        self.client.get(reverse("select_car"), {"ver": self.g30_rest.pk, "to": "home"})
        self.assertRedirects(self.client.get(reverse("home"), {"car": "reset"}), reverse("home"))
        page = self.client.get(reverse("home"))
        self.assertIsNone(page.context["selection"])
        self.assertContains(page, 'id="picker"')
        self.assertNotContains(page, "Каталог настроен под этот автомобиль.")

    def test_brand_only_selection_requests_vehicle_details(self):
        self.client.get(reverse("select_car"), {"brand": self.g30_rest.brand.slug, "to": "home"})
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Уточнить автомобиль")
        self.assertNotContains(page, "Каталог настроен под этот автомобиль.")

class HomeSaleSelectionTests(Base):
    def test_home_sale_respects_selected_vehicle_and_stays_general_without_one(self):
        from catalog.models import SaleEntry
        matching = self.product("SALE-MATCH", versions=[self.g30_rest], price=1000_00)
        other = self.product("SALE-OTHER", versions=[self.f10_pre], price=1000_00)
        for product in (matching, other):
            SaleEntry.objects.create(product=product, sale_price=800_00)
        general = self.client.get(reverse("home"))
        self.assertEqual({p.pk for p in general.context["sale_products"]}, {matching.pk, other.pk})
        self.client.get(reverse("select_car"), {"ver": self.g30_rest.pk, "to": "home"})
        selected = self.client.get(reverse("home"))
        self.assertEqual([p.pk for p in selected.context["sale_products"]], [matching.pk])
        self.assertEqual(selected.context["sale_products"][0].compat["status"], "confirmed")


@override_settings(MEDIA_ROOT=MEDIA)
class ClientDirectoryMigrationTests(TestCase):
    """Модели и категории клиента (ноябрь 2026) приходят data-миграциями и не дублируются при повторе."""

    CARS = "cars.migrations.0003_client_models_2026_11"
    CATS = "catalog.migrations.0003_client_categories_2026_11"

    def run_again(self):
        from django.apps import apps

        data_migration(self.CARS).forwards(apps, None)
        data_migration(self.CATS).forwards(apps, None)

    def counts(self):
        return (Brand.objects.count(), CarModel.objects.count(), Body.objects.count(), BodyVersion.objects.count(),
                Category.objects.count())

    def test_directory_and_categories_are_loaded_and_rerun_adds_nothing(self):
        nd = BodyVersion.objects.get(body__model__brand__slug="mazda", body__model__name="MX-5", body__code="ND")
        self.assertEqual((nd.restyling, nd.year_from, nd.year_to), (Restyling.SINGLE, 2015, None))
        self.assertTrue(Body.objects.filter(model__name="C-Class Coupe", code="C204", versions__restyling=Restyling.REST)
                        .exists())
        self.assertEqual(Category.objects.get(slug="spojlery").section, Section.PARTS)
        before = self.counts()
        self.run_again()
        self.assertEqual(self.counts(), before)

    def test_existing_body_is_matched_by_any_code_and_only_missing_versions_added(self):
        c_class = CarModel.objects.get(brand__slug="mercedes-benz", name="C-Class")
        BodyVersion.objects.filter(body__model=c_class, body__code="W204 / S204").delete()
        Body.objects.filter(model=c_class, code="W204 / S204").delete()
        legacy = Body.objects.create(model=c_class, code="W204 / C204", title="III поколение", year_from=2007, year_to=2015)
        pre = BodyVersion.objects.create(body=legacy, restyling=Restyling.PRE, code="legacy-w204-pre",
                                         year_from=2007, year_to=2011)
        self.run_again()
        w204 = [b for b in Body.objects.filter(model=c_class) if "W204" in b.code]
        self.assertEqual(w204, [legacy])
        legacy.refresh_from_db()
        self.assertEqual(legacy.code, "W204 / C204")  # существующую запись не трогаем
        self.assertEqual(BodyVersion.objects.get(pk=pre.pk).code, "legacy-w204-pre")
        self.assertEqual(set(legacy.versions.values_list("restyling", flat=True)), {Restyling.PRE, Restyling.REST})

    def test_seed_lookup_reuses_body_with_compound_code(self):
        from cars.models import find_body

        g5 = CarModel.objects.get(brand__slug="bmw", name="5 Series")
        self.assertEqual(find_body(g5, "F10").code, "F10 / F11")
        self.assertEqual(find_body(g5, "G30").code, "G30 / G31")
        self.assertIsNone(find_body(g5, "E60"))

    def test_client_photos_years_and_brand_names_are_applied_once(self):
        from django.apps import apps

        photos = "cars.migrations.0004_client_photos_2026_11"
        self.assertEqual(Brand.objects.get(slug="mercedes-benz").name, "Mercedes-Benz")
        self.assertEqual(Brand.objects.get(slug="skoda").name, "Škoda")
        a_rest = BodyVersion.objects.get(body__model__name="A-Class", body__code="W177 / V177", restyling=Restyling.REST)
        self.assertEqual((a_rest.year_from, a_rest.year_to), (2023, None))
        self.assertTrue(a_rest.photo.name.startswith("bodies/photos/mercedes-a-class-w177-v177-rest"))
        self.assertIn("wheels", a_rest.photo_spots)
        self.assertEqual(BodyVersion.objects.exclude(photo="").count(), 62)

        # фото, загруженное в CRM, повторный запуск не перезаписывает
        a_rest.photo = png("crm-own.png")
        a_rest.save()
        own = a_rest.photo.name
        data_migration(photos).forwards(apps, None)
        self.assertEqual(BodyVersion.objects.get(pk=a_rest.pk).photo.name, own)
        self.assertEqual(Brand.objects.filter(slug="mercedes-benz").count(), 1)

    def test_version_without_image_works_in_picker_selection_and_garage(self):
        BodyVersion.objects.filter(code="mazda-mx-5-nd-single").update(photo="", photo_spots={})
        nd = BodyVersion.objects.get(code="mazda-mx-5-nd-single")
        self.assertFalse(nd.image or nd.photo)
        models = self.client.get(reverse("api_cars"), {"level": "model", "parent": "mazda"}).json()["items"]
        self.assertEqual([m["name"] for m in models], ["MX-5"])
        bodies = self.client.get(reverse("api_cars"), {"level": "body", "parent": nd.body.model_id}).json()["items"]
        self.assertEqual([b["id"] for b in bodies], [nd.body_id])
        vers = self.client.get(reverse("api_cars"), {"level": "ver", "parent": nd.body_id}).json()["items"]
        self.assertEqual([(v["id"], v["image"]) for v in vers], [(nd.pk, None)])

        self.assertEqual(self.client.get(reverse("select_car"), {"ver": nd.pk, "to": "home"}).status_code, 302)
        home = self.client.get(reverse("home"))
        self.assertEqual(home.status_code, 200)
        selection = home.context["selection"]
        self.assertEqual(selection.version, nd)
        self.assertIsNone(selection.image)
        self.assertIsNone(selection.photo)
        self.assertNotContains(home, "/media/bodies/")
        self.assertContains(self.client.get(reverse("select_car"), {"ver": nd.pk}, follow=True), "MX-5")

        user = get_user_model().objects.create_user(username="nd@test.local", email="nd@test.local", password="pass-12345")
        customer = Customer.objects.create(user=user, name="Покупатель", email=user.email, phone="+79180000001")
        GarageCar.objects.create(customer=customer, version=nd, is_primary=True)
        self.client.login(username=user.username, password="pass-12345")
        garage = self.client.get(reverse("garage"))
        self.assertEqual(garage.status_code, 200)
        self.assertNotContains(garage, "garage-photo__render")

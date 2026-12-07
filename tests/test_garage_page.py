"""Гараж в кабинете: выбор машины не ломает подбор, машина добавляется через /car/, проект считается как корзина."""
from django.urls import reverse

from catalog.models import SaleMode
from customers.models import GarageCar, ProjectItem
from orders.models import CartItem

from .test_acceptance import Base


class GarageLogicTests(Base):
    def setUp(self):
        super().setUp()
        self.u = self.user()
        self.client.login(username=self.u.username, password="pass-12345")
        self.g30 = GarageCar.objects.create(customer=self.u.customer, version=self.g30_rest, is_primary=True)
        self.f10 = GarageCar.objects.create(customer=self.u.customer, version=self.f10_pre)

    def test_garage_does_not_replace_the_car_chosen_in_the_picker(self):
        self.client.get(reverse("select_car"), {"ver": self.g30_pre.pk})
        before = self.client.session.get("car")
        r = self.client.get(reverse("garage"))
        self.assertEqual(self.client.session.get("car"), before)
        # G30 дорестайлинг в гараже нет — показываем основную машину и предлагаем сохранить выбранную.
        self.assertEqual(r.context["selected"], self.g30)
        self.assertEqual(r.context["suggest"].version, self.g30_pre)
        self.assertContains(r, f'{reverse("garage_add")}?ver={self.g30_pre.pk}')
        self.assertFalse(r.context["is_active"])

    def test_garage_opens_the_car_that_matches_the_picker(self):
        self.client.get(reverse("select_car"), {"ver": self.f10_pre.pk})
        r = self.client.get(reverse("garage"))
        self.assertEqual(r.context["selected"], self.f10)
        self.assertIsNone(r.context["suggest"])
        self.assertTrue(r.context["is_active"])

    def test_add_car_goes_through_the_picker_and_back(self):
        r = self.client.get(reverse("garage_add"))
        self.assertRedirects(r, f"{reverse('car_picker')}?to=garage", fetch_redirect_response=False)
        r = self.client.get(reverse("car_picker"), {"to": "garage"})
        self.assertContains(r, "Машина в гараж")
        r = self.client.get(reverse("select_car"), {"ver": self.g30_pre.pk, "to": "garage"})
        self.assertRedirects(r, f"{reverse('garage_add')}?ver={self.g30_pre.pk}", fetch_redirect_response=False)
        r = self.client.get(r["Location"])
        self.assertEqual(r.context["shown"], self.g30_pre)
        self.assertContains(r, f'name="version" value="{self.g30_pre.pk}"')
        r = self.client.post(f"{reverse('garage_add')}?ver={self.g30_pre.pk}", {"version": self.g30_pre.pk, "year": 2018})
        self.assertRedirects(r, reverse("garage"), fetch_redirect_response=False)
        self.assertTrue(self.u.customer.cars.filter(version=self.g30_pre, year=2018).exists())

    def test_change_body_of_existing_car_returns_to_its_form(self):
        self.client.get(reverse("car_picker"), {"to": "garage", "edit": self.f10.pk})
        r = self.client.get(reverse("select_car"), {"ver": self.g30_pre.pk, "to": "garage"})
        self.assertRedirects(r, f"{reverse('garage_edit', args=[self.f10.pk])}?ver={self.g30_pre.pk}",
                             fetch_redirect_response=False)
        r = self.client.get(r["Location"])
        self.assertContains(r, "После сохранения кузов сменится")

    def test_picker_garage_mode_is_only_for_customers(self):
        self.client.logout()
        r = self.client.get(reverse("car_picker"), {"to": "garage"})
        self.assertEqual(r.context["to"], "parts")


class GarageProjectAsCartTests(Base):
    def setUp(self):
        super().setUp()
        self.u = self.user()
        self.client.login(username=self.u.username, password="pass-12345")
        self.car = GarageCar.objects.create(customer=self.u.customer, version=self.g30_rest, is_primary=True)
        self.p = self.product("PRJ", versions=[self.g30_rest], stock=2)

    def test_stepper_respects_stock(self):
        ProjectItem.objects.create(car=self.car, product=self.p)
        url = reverse("project_toggle", args=[self.car.pk, self.p.pk])
        self.client.post(url, {"action": "inc"})
        self.client.post(url, {"action": "inc"})
        self.assertEqual(ProjectItem.objects.get(car=self.car).qty, 2)
        self.client.post(url, {"action": "dec"})
        self.client.post(url, {"action": "dec"})
        self.assertFalse(ProjectItem.objects.filter(car=self.car).exists())

    def test_stepper_still_decrements_when_part_is_out_of_stock(self):
        item = ProjectItem.objects.create(car=self.car, product=self.p, qty=2)
        self.p.stock = 0
        self.p.save(update_fields=["stock"])
        url = reverse("project_toggle", args=[self.car.pk, self.p.pk])
        self.client.post(url, {"action": "dec"})
        item.refresh_from_db()
        self.assertEqual(item.qty, 1)

    def test_project_total_matches_the_cart(self):
        on_order = self.product("ORD", versions=[self.g30_rest], sale_mode=SaleMode.ON_ORDER, price=5000_00)
        ProjectItem.objects.create(car=self.car, product=self.p, qty=2)
        ProjectItem.objects.create(car=self.car, product=on_order)
        r = self.client.get(reverse("garage"))
        project = r.context["project"]
        self.assertEqual(project.total, 2 * self.p.price + on_order.price)
        self.client.post(reverse("project_to_cart", args=[self.car.pk]))
        cart = self.client.get(reverse("cart")).context["summary"]
        self.assertEqual(cart.items_total, project.total)
        self.assertEqual(CartItem.objects.filter(version=self.g30_rest).count(), 2)

    def test_shortage_keeps_the_rest_in_the_project(self):
        item = ProjectItem.objects.create(car=self.car, product=self.p, qty=3)
        self.p.stock = 1
        self.p.save(update_fields=["stock"])

        self.client.post(reverse("project_to_cart", args=[self.car.pk]))

        self.assertEqual(CartItem.objects.get(version=self.g30_rest).qty, 1)
        item.refresh_from_db()
        self.assertEqual(item.qty, 2)  # остаток не пропадает при частичном переносе

    def test_delivery_options_for_the_city(self):
        ProjectItem.objects.create(car=self.car, product=self.p)
        self.client.post(reverse("city"), {"city": self.city.pk, "next": reverse("garage")})
        r = self.client.get(reverse("garage"))
        self.assertEqual([o["value"] for o in r.context["options"]], ["pickup", "terminal"])
        self.assertEqual(r.context["project_full"], self.p.price)  # самовывоз бесплатный
        self.assertContains(r, "Перенести в корзину")

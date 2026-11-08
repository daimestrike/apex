"""Гараж ↔ CRM: история машины, проект менеджеру, проекты клиентов в CRM и заказ из проекта."""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from catalog.models import Publication
from crm.dashboard import free_projects
from crm.models import Lead
from crm.permissions import ADMIN, CONTENT, MANAGER
from customers.garage import project_brief
from customers.models import CarLogEntry, Customer, GarageCar, ProjectItem
from tests.test_acceptance import Base, png


class GarageBase(Base):
    def setUp(self):
        super().setUp()
        self.buyer = self.user("owner@test.local")
        self.customer = Customer.objects.get(user=self.buyer)
        self.car = GarageCar.objects.create(customer=self.customer, version=self.g30_rest, name="Каждый день",
                                            year=2021, is_primary=True)
        self.lamp = self.product("LAMP", versions=[self.g30_rest], price=64_900_00)
        self.grille = self.product("GRILLE", versions=[self.g30_rest], price=24_900_00)
        for p in (self.lamp, self.grille):
            ProjectItem.objects.create(car=self.car, product=p)
        self.client.force_login(self.buyer)


class CarHistoryTests(GarageBase):
    def test_owner_logs_work_and_mileage_and_orders_join_the_timeline(self):
        order = self.make_order(self.lamp, customer=self.customer)
        order.version = self.g30_rest
        order.save(update_fields=["version"])
        resp = self.client.post(reverse("car_log_add", args=[self.car.pk]), {
            "date": timezone.localdate().isoformat(), "title": "Поставил фонари", "mileage": "48200", "note": "Сервис"})
        self.assertRedirects(resp, reverse("garage") + "#history", fetch_redirect_response=False)
        page = self.client.get(reverse("garage"))
        self.assertContains(page, "Поставил фонари")
        self.assertContains(page, "48 200 км")  # пробег в шапке машины
        titles = [row.title for row in page.context["history"]]
        self.assertEqual(titles[0], "Поставил фонари")
        self.assertTrue(any(t.startswith("Заказ ") for t in titles))

    def test_future_date_is_rejected_and_strangers_cannot_touch_the_log(self):
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.client.post(reverse("car_log_add", args=[self.car.pk]), {"date": tomorrow, "title": "Из будущего"})
        self.assertFalse(CarLogEntry.objects.exists())

        entry = CarLogEntry.objects.create(car=self.car, date=timezone.localdate(), title="ТО")
        self.client.force_login(self.user("stranger@test.local"))
        url = reverse("car_log_delete", args=[self.car.pk, entry.pk])
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(self.client.post(reverse("car_log_add", args=[self.car.pk]),
                                          {"date": timezone.localdate().isoformat(), "title": "Чужое"}).status_code, 404)
        self.assertTrue(CarLogEntry.objects.filter(pk=entry.pk).exists())


class ProjectToManagerTests(GarageBase):
    def send(self, **data):
        return self.client.post(reverse("project_send", args=[self.car.pk]), {"phone": "+7 918 555-44-33", **data})

    def test_project_becomes_one_lead_that_later_sends_update(self):
        self.send(comment="До весны", install="on")
        lead = Lead.objects.get()
        self.assertEqual((lead.garage_car, lead.kind, lead.customer, lead.version),
                         (self.car, Lead.Kind.INSTALL, self.customer, self.g30_rest))
        for text in ("LAMP", "GRILLE", "89\u00a0800", "До весны", "Нужна установка"):
            self.assertIn(text, lead.task)

        ProjectItem.objects.create(car=self.car, product=self.product("SPOILER", versions=[self.g30_rest]))
        self.send()
        self.assertEqual(Lead.objects.count(), 1)
        lead.refresh_from_db()
        self.assertIn("Обновление", lead.task)
        self.assertIn("SPOILER", lead.task)
        self.assertContains(self.client.get(reverse("garage")), f"Обращение #{lead.pk}")

    def test_empty_project_or_bad_phone_creates_nothing(self):
        self.send(phone="123")
        ProjectItem.objects.all().delete()
        self.send()
        self.assertFalse(Lead.objects.exists())

    def test_customer_without_phone_gets_it_saved(self):
        Customer.objects.filter(pk=self.customer.pk).update(phone="")
        self.send()
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.phone, "+79185554433")


class CrmProjectsTests(GarageBase):
    def setUp(self):
        super().setUp()
        self.manager = self.user("mgr@test.local", groups=[MANAGER], staff=True)
        self.client.force_login(self.manager)

    def test_manager_sees_projects_takes_one_and_order_clears_it(self):
        self.assertEqual(free_projects(), 1)
        page = self.client.get(reverse("crm:projects"))
        self.assertContains(page, "Товар LAMP")
        self.assertContains(page, "89\u00a0800")

        resp = self.client.post(reverse("crm:project_lead", args=[self.car.pk]))
        lead = Lead.objects.get()
        self.assertRedirects(resp, reverse("crm:lead", args=[lead.pk]), fetch_redirect_response=False)
        self.assertEqual((lead.assignee, lead.status), (self.manager, Lead.Status.IN_PROGRESS))
        self.assertEqual(free_projects(), 0)
        self.client.post(reverse("crm:project_lead", args=[self.car.pk]))  # второй раз — тот же лид
        self.assertEqual(Lead.objects.count(), 1)

        form = self.client.get(reverse("crm:order_create") + f"?lead={lead.pk}").context["form"]
        self.assertEqual(set(form.initial["lines"].splitlines()), {"LAMP 1", "GRILLE 1"})
        self.client.post(reverse("crm:order_create"), {
            "lead": lead.pk, "name": "Покупатель", "phone": "+79180000000", "city": self.city.pk,
            "delivery_method": "pickup", "version": self.g30_rest.pk, "lines": "LAMP 1", "payment_terms": "prepay"})
        lead.refresh_from_db()
        self.assertEqual(lead.status, Lead.Status.WON)
        self.assertEqual(list(self.car.project.values_list("product__sku", flat=True)), ["GRILLE"])

    def test_client_card_shows_garage_project(self):
        page = self.client.get(reverse("crm:client", args=[self.customer.pk]))
        self.assertContains(page, "Взять проект в работу")
        self.assertContains(page, "89\u00a0800")

    def test_project_brief_excludes_unpublished_and_flags_stale_positions(self):
        self.lamp.publication = Publication.HIDDEN
        self.lamp.save(update_fields=["publication"])
        brief = project_brief(self.car)
        self.assertEqual([i.product_id for i in brief["items"]], [self.grille.pk])
        self.assertEqual(brief["stale"][0].product_id, self.lamp.pk)
        self.assertEqual(brief["total"], 24_900_00)

    def test_stale_only_project_is_not_counted_or_claimed(self):
        self.lamp.publication = Publication.HIDDEN
        self.grille.publication = Publication.HIDDEN
        self.lamp.save(update_fields=["publication"])
        self.grille.save(update_fields=["publication"])
        self.assertEqual(free_projects(), 0)
        self.assertEqual(self.client.post(reverse("crm:project_lead", args=[self.car.pk])).status_code, 302)
        self.assertFalse(Lead.objects.exists())

    def test_client_cannot_send_stale_only_project_to_manager(self):
        self.lamp.publication = Publication.HIDDEN
        self.grille.publication = Publication.HIDDEN
        self.lamp.save(update_fields=["publication"])
        self.grille.save(update_fields=["publication"])
        self.client.force_login(self.buyer)
        self.client.post(reverse("project_send", args=[self.car.pk]), {"phone": "+7 918 555-44-33"})
        self.assertFalse(Lead.objects.exists())

    def test_content_manager_has_no_access(self):
        self.client.force_login(self.user("content@test.local", groups=[CONTENT], staff=True))
        self.assertEqual(self.client.get(reverse("crm:projects")).status_code, 403)
        self.assertEqual(self.client.post(reverse("crm:project_lead", args=[self.car.pk])).status_code, 403)
        self.assertFalse(Lead.objects.exists())


class ProductPageProjectTests(GarageBase):
    def test_fitting_part_goes_to_project_from_product_page(self):
        spoiler = self.product("SPOILER", versions=[self.g30_rest])
        self.client.get(reverse("garage_select", args=[self.car.pk]))  # машина из гаража выбрана
        page = self.client.get(spoiler.get_absolute_url())
        self.assertContains(page, "Добавить в проект G30")
        self.client.post(reverse("project_toggle", args=[self.car.pk, spoiler.pk]), {"next": spoiler.get_absolute_url()})
        self.assertContains(self.client.get(spoiler.get_absolute_url()), "В проекте G30")

    def test_part_for_another_body_warns_and_offers_no_project(self):
        other = self.product("F10ONLY", versions=[self.f10_pre])
        self.client.get(reverse("garage_select", args=[self.car.pk]))
        page = self.client.get(other.get_absolute_url())
        self.assertContains(page, "buy-fit")
        self.assertNotContains(page, "в проект G30")


class SpotEditorTests(Base):
    def test_body_with_photo_gets_click_editor(self):
        self.g30_rest.photo = png()
        self.g30_rest.photo_spots = {"wheels": [48, 76]}
        self.g30_rest.save()
        admin = self.user("admin@test.local", groups=[ADMIN], staff=True)
        self.client.force_login(admin)
        page = self.client.get(reverse("crm:car_model", args=[self.model.pk]))
        self.assertContains(page, "data-spot-editor", count=1)
        self.assertContains(page, "&quot;wheels&quot;: &quot;Колёса&quot;")


class LandingTests(Base):
    def test_guest_landing_shows_bodies_with_photos_brands_and_cta(self):
        self.g30_rest.photo = png()
        self.g30_rest.photo_credit = "Фото: Автор · CC BY 4.0"
        self.g30_rest.save()
        self.product("FIT1", versions=[self.g30_rest])
        self.product("FIT2", versions=[self.g30_rest])
        self.product("DRAFT", versions=[self.g30_rest], publish=False)  # черновик не считается
        page = self.client.get(reverse("home"))
        self.assertContains(page, "body-card")
        self.assertContains(page, 'id="catalog"')
        self.assertContains(page, "Товар FIT1")
        self.assertContains(page, "Товар FIT2")
        self.assertNotContains(page, "Товар DRAFT")
        self.assertContains(page, "2 детали")
        self.assertContains(page, "Автор · CC BY 4.0")  # авторство фото под карточками
        self.assertContains(page, f'?brand={self.brand.slug}')
        self.assertContains(page, "Не нашли нужную деталь?")

    def test_landing_with_selected_car_skips_body_showcase(self):
        self.g30_rest.photo = png()
        self.g30_rest.save()
        self.product("FIT1", versions=[self.g30_rest])
        self.client.get(reverse("select_car") + f"?ver={self.g30_rest.pk}")
        page = self.client.get(reverse("home"))
        self.assertNotContains(page, "bodies-title")
        self.assertContains(page, "Как мы работаем")

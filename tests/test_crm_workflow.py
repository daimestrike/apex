"""CRM: следующий шаг по заказу, «Взять себе», фильтры списков, сводка по клиенту; единая шапка кабинета."""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from crm.dashboard import order_next
from crm.models import Lead
from crm.permissions import MANAGER
from customers.models import Customer
from orders.models import OrderItem, OrderStatus, PaymentStatus
from tests.test_acceptance import Base


class CrmBase(Base):
    def setUp(self):
        super().setUp()
        self.me = self.user("me@apex.test", groups=[MANAGER], staff=True)
        self.me.first_name = "Мария"
        self.me.save()
        self.other = self.user("other@apex.test", groups=[MANAGER], staff=True)
        self.other.first_name = "Сергей"
        self.other.save()
        self.part = self.product("LAMP", versions=[self.g30_rest], price=50_000_00)
        self.client.force_login(self.me)

    def lead(self, **kw):
        return Lead.objects.create(name="Анна", phone="+79186667788", task="Обвес", **kw)


class OrderNextStepTests(CrmBase):
    def test_new_order_lists_blockers_until_delivery_is_fixed(self):
        order = self.make_order(self.part)
        order.delivery_is_final = False
        order.save()
        step = order_next(order)
        self.assertEqual(step["action"], "confirm")
        self.assertFalse(step["ready"])
        blockers = [c["todo"] for c in step["checks"] if not c["ok"] and c["required"]]
        self.assertEqual(blockers, ["Зафиксируйте доставку"])

        order.delivery_is_final = True
        order.save()
        self.assertTrue(order_next(order)["ready"])
        page = self.client.get(reverse("crm:order", args=[order.pk]))
        self.assertContains(page, "Следующий шаг")
        self.assertContains(page, "Проверить и подтвердить")

    def test_not_fit_item_blocks_and_unchecked_compat_only_warns(self):
        order = self.make_order(self.part)
        item = order.items.get()
        item.compat_status = OrderItem.Compat.NEEDS_CHECK
        item.save()
        step = order_next(order)
        self.assertTrue(step["ready"])  # проверка совместимости — подсказка, не блок
        self.assertIn("Проверьте совместимость: 1 поз. — по VIN или фото",
                      [c["todo"] for c in step["checks"] if not c["ok"]])
        item.compat_status = OrderItem.Compat.NOT_FIT
        item.save()
        self.assertFalse(order_next(order)["ready"])

    def test_confirmed_prepay_waits_for_customer_and_paid_status_without_money_is_flagged(self):
        order = self.make_order(self.part)
        order.status, order.payment_status = OrderStatus.CONFIRMED, PaymentStatus.AWAITING
        order.confirmed_until = timezone.now() + timedelta(hours=24)
        order.save()
        step = order_next(order)
        self.assertEqual((step["title"], step["action"]), ("Ждём оплату от клиента", None))

        order.payment_status = PaymentStatus.PAID  # статус есть, а платежей нет
        order.save()
        step = order_next(order)
        self.assertEqual(step["title"], "Сверить оплату")
        self.assertIn("50 000", step["hint"].replace(" ", " "))

    def test_closed_order_has_no_next_step(self):
        order = self.make_order(self.part)
        order.status = OrderStatus.CANCELLED
        order.save()
        self.assertIsNone(order_next(order))


class TakeTests(CrmBase):
    def test_take_free_lead_assigns_me_and_starts_work(self):
        lead = self.lead()
        resp = self.client.post(reverse("crm:take", args=["lead", lead.pk]), {"next": reverse("crm:leads")})
        self.assertRedirects(resp, reverse("crm:leads"), fetch_redirect_response=False)
        lead.refresh_from_db()
        self.assertEqual((lead.assignee, lead.status), (self.me, Lead.Status.IN_PROGRESS))

    def test_cannot_take_from_colleague_and_external_next_is_ignored(self):
        lead = self.lead(assignee=self.other)
        resp = self.client.post(reverse("crm:take", args=["lead", lead.pk]), {"next": "https://evil.example/"})
        self.assertRedirects(resp, reverse("crm:lead", args=[lead.pk]), fetch_redirect_response=False)
        lead.refresh_from_db()
        self.assertEqual(lead.assignee, self.other)

    def test_take_order_and_get_is_not_allowed(self):
        order = self.make_order(self.part)
        url = reverse("crm:take", args=["order", order.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.post(url)
        order.refresh_from_db()
        self.assertEqual(order.manager, self.me)
        self.assertEqual(self.client.post(reverse("crm:take", args=["client", 1])).status_code, 404)

    def test_buyer_cannot_take(self):
        lead = self.lead()
        self.client.force_login(self.user("buyer@apex.test"))
        self.client.post(reverse("crm:take", args=["lead", lead.pk]))
        lead.refresh_from_db()
        self.assertIsNone(lead.assignee)


class ListFilterTests(CrmBase):
    def test_lead_filters_mine_free_overdue(self):
        mine = self.lead(assignee=self.me)
        free = self.lead()
        late = self.lead(assignee=self.other, next_action_at=timezone.now() - timedelta(hours=1))
        url = reverse("crm:leads")
        def ids(resp):
            return {lead.pk for lead in resp.context["page"]}
        self.assertEqual(ids(self.client.get(url, {"mine": 1})), {mine.pk})
        self.assertEqual(ids(self.client.get(url, {"free": 1})), {free.pk})
        self.assertEqual(ids(self.client.get(url, {"overdue": 1})), {late.pk})
        self.assertContains(self.client.get(url), "Взять себе")

    def test_orders_free_filter_skips_closed(self):
        open_order = self.make_order(self.part)
        closed = self.make_order(self.part)
        closed.status = OrderStatus.FULFILLED
        closed.save()
        resp = self.client.get(reverse("crm:orders"), {"free": 1})
        self.assertEqual([o.pk for o in resp.context["page"]], [open_order.pk])


class ClientCardTests(CrmBase):
    def test_client_stats_and_contacts(self):
        customer = Customer.objects.create(name="Алексей", phone="+79181112233", email="a@apex.test")
        paid = self.make_order(self.part, customer=customer)
        paid.payment_status, paid.status = PaymentStatus.PAID, OrderStatus.FULFILLED
        paid.save()
        cancelled = self.make_order(self.part, customer=customer)
        cancelled.status = OrderStatus.CANCELLED
        cancelled.save()
        resp = self.client.get(reverse("crm:client", args=[customer.pk]))
        stats = resp.context["stats"]
        self.assertEqual((stats["orders"], stats["spent"], stats["open_orders"]), (1, 50_000_00, 0))
        self.assertContains(resp, 'href="https://wa.me/79181112233"')
        self.assertContains(resp, 'href="tel:+79181112233"')


class AccountHeadTests(Base):
    def test_every_account_page_has_tabs_and_logout(self):
        self.client.force_login(self.user())
        for name in ("account", "account_orders", "notifications", "garage", "address_new"):
            resp = self.client.get(reverse(name))
            self.assertContains(resp, 'class="acc-logout"', msg_prefix=name)
            self.assertContains(resp, 'aria-label="Личный кабинет"', msg_prefix=name)
            self.assertNotContains(resp, "side-nav", msg_prefix=name)

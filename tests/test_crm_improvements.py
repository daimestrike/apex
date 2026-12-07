"""Регрессии по CRM: контроль каталога по свободному остатку и реальной совместимости, импорт,
закрытые заказы, аналитика и объединение клиентов."""
from django.urls import reverse

from catalog.models import CompatStatus, Publication
from crm.dashboard import catalog_attention
from crm.permissions import ADMIN, CONTENT, MANAGER, SENIOR
from crm.services import apply_import, merge_customers, parse_csv
from customers.models import Customer
from orders.models import OrderStatus, PaymentStatus

from .test_acceptance import Base


class CatalogAttentionTests(Base):
    def attention(self, flag):
        return next(item for item in catalog_attention() if flag in item["url"])

    def test_reserved_stock_is_out_of_stock_for_attention_and_filter(self):
        product = self.product("RESERVED", versions=[self.g30_pre], stock=2)
        product.reserved = 2
        product.save(update_fields=["reserved"])

        self.assertEqual(self.attention("zero_stock=1")["n"], 1)

        staff = self.user("content@test.local", groups=[CONTENT], staff=True)
        self.client.force_login(staff)
        page = self.client.get(reverse("crm:products"), {"publication": "published", "zero_stock": 1})
        self.assertEqual([p.pk for p in page.context["page"]], [product.pk])

    def test_product_with_only_rejected_compatibility_needs_attention(self):
        product = self.product("NOFIT", versions=[self.g30_pre])
        product.compatibility.update(status=CompatStatus.NOT_FIT)

        self.assertEqual(self.attention("nocompat=1")["n"], 1)

        staff = self.user("content2@test.local", groups=[CONTENT], staff=True)
        self.client.force_login(staff)
        page = self.client.get(reverse("crm:products"), {"publication": "published", "nocompat": 1})
        self.assertEqual([p.pk for p in page.context["page"]], [product.pk])


class ImportPublicationTests(Base):
    def test_import_hides_published_product_that_became_invalid(self):
        product = self.product("IMP-PUB", versions=[self.g30_pre], stock=5)
        report = apply_import(parse_csv("sku;stock\nIMP-PUB;0\n"), None)

        product.refresh_from_db()
        self.assertEqual(product.publication, Publication.HIDDEN)
        row = next(item for item in report["rows"] if item["sku"] == "IMP-PUB")
        self.assertTrue(any(w.startswith("скрыт с публикации") for w in row["warnings"]))


class AnalyticsTests(Base):
    def setUp(self):
        super().setUp()
        self.admin = self.user("analytics@test.local", groups=[ADMIN], staff=True)
        self.client.force_login(self.admin)
        self.part = self.product("AN-PART", versions=[self.g30_pre], price=50000_00)

    def test_revenue_counts_partial_refunds_and_skips_cancelled_orders(self):
        refunded = self.make_order(self.part)
        refunded.status = OrderStatus.FULFILLED
        refunded.payment_status = PaymentStatus.PARTIAL_REFUND
        refunded.save()

        cancelled = self.make_order(self.part)
        cancelled.status = OrderStatus.CANCELLED
        cancelled.payment_status = PaymentStatus.PAID
        cancelled.save()

        ctx = self.client.get(reverse("crm:analytics")).context
        self.assertEqual(ctx["revenue"], 50000_00)
        self.assertEqual(ctx["orders_count"], 1)


class ClosedOrderTests(Base):
    def test_crafted_request_cannot_change_items_of_fulfilled_order(self):
        senior = self.user("senior@test.local", groups=[SENIOR], staff=True)
        self.client.force_login(senior)
        order = self.make_order(self.product("CLOSED", versions=[self.g30_pre]))
        order.status = OrderStatus.FULFILLED
        order.save(update_fields=["status"])
        item = order.items.get()

        response = self.client.post(
            reverse("crm:order", args=[order.pk]),
            {"action": "item", "item": item.pk, "unit_price": "1", "qty": 1},
        )

        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.unit_price, 10000_00)
        self.assertContains(self.client.get(response["Location"]), "Закрытый заказ нельзя менять")


class MergeTests(Base):
    def test_already_merged_customer_cannot_be_merged_again(self):
        manager = self.user("merge@test.local", groups=[MANAGER], staff=True)
        target = Customer.objects.create(name="Первый", phone="+79180000001")
        source = Customer.objects.create(name="Второй", phone="+79180000002")
        third = Customer.objects.create(name="Третий", phone="+79180000003")
        merge_customers(target, source, manager)

        with self.assertRaises(ValueError):
            merge_customers(source, third, manager)

        third.refresh_from_db()
        self.assertIsNone(third.merged_into_id)

    def test_merge_moves_partner_application_and_push_devices(self):
        from api.models import PushDevice
        from crm.models import PartnerApplication

        manager = self.user("merge2@test.local", groups=[MANAGER], staff=True)
        target = Customer.objects.create(name="Цель", phone="+79180000011")
        source = Customer.objects.create(name="Источник", phone="+79180000012")
        application = PartnerApplication.objects.create(
            name="Иван", phone="+79180000012", city="Москва", company="Тюнинг", business_type="studio",
            customer=source,
        )
        device = PushDevice.objects.create(customer=source, token="merge-device-token")

        merge_customers(target, source, manager)

        application.refresh_from_db()
        device.refresh_from_db()
        self.assertEqual(application.customer_id, target.pk)
        self.assertEqual(device.customer_id, target.pk)

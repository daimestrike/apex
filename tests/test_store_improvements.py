"""Регрессии по логике магазина: потерянные уведомления оплаты, цена распродажи в сортировке,
наличие в JSON-LD и вес многоместной упаковки в тарифе доставки."""
import json
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from catalog.models import SaleEntry, SaleMode
from core.models import DeliveryMethod
from core.services import quote_delivery
from orders import services
from orders.models import MockProviderPayment, Order, Payment, PaymentStatus
from orders.payments import PaymentError, start_payment

from .test_acceptance import Base


class PaymentReconciliationTests(Base):
    def make_payable_order(self, sku="PAYFIX"):
        order = services.confirm_order(self.make_order(self.product(sku, versions=[self.g30_pre])), None)
        order.refresh_from_db()
        return order

    def test_success_without_webhook_is_credited_before_new_payment(self):
        order = self.make_payable_order()
        start_payment(order, "/")
        payment = order.payments.get()
        # Провайдер провёл оплату, но уведомление до магазина не дошло.
        MockProviderPayment.objects.filter(external_id=payment.external_id).update(status="succeeded")

        with self.assertRaises(PaymentError) as ctx:
            start_payment(order, "/")

        self.assertIn("уже оплачен", str(ctx.exception))
        order.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)
        self.assertEqual(payment.status, Payment.Status.SUCCEEDED)
        self.assertEqual(order.payments.count(), 1)  # второй платёж не создан

    def test_expired_offer_still_credits_a_successful_lost_payment(self):
        order = self.make_payable_order("PAYEXP")
        start_payment(order, "/")
        payment = order.payments.get()
        MockProviderPayment.objects.filter(external_id=payment.external_id).update(status="succeeded")
        order = Order.objects.get(pk=order.pk)
        order.confirmed_until = timezone.now() - timedelta(minutes=1)
        order.save(update_fields=["confirmed_until"])

        with self.assertRaises(PaymentError) as ctx:
            start_payment(order, "/")

        self.assertIn("уже оплачен", str(ctx.exception))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)

    def test_failure_without_webhook_marks_old_payment_and_allows_retry(self):
        order = self.make_payable_order("PAYFAIL")
        first_url = start_payment(order, "/")
        old = order.payments.get()
        MockProviderPayment.objects.filter(external_id=old.external_id).update(status="failed")

        second_url = start_payment(order, "/")

        self.assertNotEqual(first_url, second_url)
        old.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(old.status, Payment.Status.FAILED)
        self.assertEqual(order.payments.count(), 2)
        self.assertEqual(order.payment_status, PaymentStatus.AWAITING)


class SalePriceCatalogTests(Base):
    def setUp(self):
        super().setUp()
        self.cheap_after_sale = self.product("PRICE-A", versions=[self.g30_pre], price=1000_00)
        self.middle = self.product("PRICE-B", versions=[self.g30_pre], price=300_00)
        self.expensive = self.product("PRICE-C", versions=[self.g30_pre], price=500_00)
        SaleEntry.objects.create(product=self.cheap_after_sale, sale_price=100_00)

    def test_sort_uses_sale_price_not_base_price(self):
        response = self.client.get(reverse("parts"), {"sort": "price"})
        skus = [p.sku for p in response.context["products"]]
        self.assertEqual(skus, ["PRICE-A", "PRICE-B", "PRICE-C"])

    def test_price_filter_uses_sale_price(self):
        response = self.client.get(reverse("parts"), {"pmin": "200"})
        skus = {p.sku for p in response.context["products"]}
        self.assertEqual(skus, {"PRICE-B", "PRICE-C"})

    def test_category_count_survives_price_filter(self):
        response = self.client.get(reverse("parts"), {"pmin": "200"})
        counts = {category.slug: category.count for category in response.context["categories"]}
        self.assertEqual(counts, {"optika": 2})


class JsonLdAvailabilityTests(Base):
    def jsonld(self, product):
        response = self.client.get(reverse("product", args=[product.slug]))
        return json.loads(response.context["jsonld"])

    def test_zero_stock_is_out_of_stock_even_for_in_stock_mode(self):
        product = self.product("SOLDOUT", versions=[self.g30_pre], stock=0)
        self.assertEqual(
            self.jsonld(product)["offers"]["availability"], "https://schema.org/OutOfStock"
        )

    def test_available_product_is_in_stock(self):
        product = self.product("AVAILABLE", versions=[self.g30_pre], stock=2)
        self.assertEqual(
            self.jsonld(product)["offers"]["availability"], "https://schema.org/InStock"
        )

    def test_on_order_product_keeps_preorder(self):
        product = self.product("PREORDER", versions=[self.g30_pre], stock=0, sale_mode=SaleMode.ON_ORDER)
        self.assertEqual(
            self.jsonld(product)["offers"]["availability"], "https://schema.org/PreOrder"
        )


class DeliveryPackingTests(Base):
    def test_pack_places_count_towards_the_place_weight_limit(self):
        part = self.product("MULTIBOX", versions=[self.g30_pre])
        part.pack_weight_g = 12000  # 12 кг в каждом из двух мест
        part.pack_places = 2
        quote = quote_delivery(self.city, DeliveryMethod.TERMINAL, [(part, 1)])
        self.assertIsNone(quote.cost)
        self.assertIn("рассчитает менеджер", quote.note)

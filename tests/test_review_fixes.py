"""Регрессии из ревью правок: номер заказа при одновременном оформлении, мгновенные синонимы поиска,
суммы заказа одним запросом."""
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from catalog.models import SearchSynonym
from catalog.services import normalize_query
from customers.models import Customer
from orders import services
from orders.models import Order
from tests.test_acceptance import Base


class OrderNumberTests(Base):
    def test_number_is_built_from_pk(self):
        order = self.make_order(self.product("N-1"))
        self.assertEqual(order.number, f"A{timezone.localdate():%y}-{order.pk:05d}")

    def test_order_saved_while_another_is_still_being_created(self):
        """Пока первый заказ между вставкой и присвоением номера, второй не должен упасть на уникальности номера."""
        p = self.product("N-2")
        first = self.make_order(p)
        # Так выглядела «недооформленная» строка в прежних версиях: пустой номер или общая заглушка.
        for in_flight in ("", f"A{timezone.localdate():%y}-00000"):
            Order.objects.filter(pk=first.pk).update(number=in_flight)
            second = self.make_order(p, customer=Customer.objects.create(name="Второй", phone="+79182222222"))
            self.assertEqual(second.number, f"A{timezone.localdate():%y}-{second.pk:05d}")

    def test_recalc_reads_items_once(self):
        order = self.make_order(self.product("N-3"), qty=2)
        with CaptureQueriesContext(connection) as ctx:
            services.recalc(order)
        self.assertEqual(sum("orders_orderitem" in q["sql"] for q in ctx.captured_queries), 1)


class SearchSynonymTests(Base):
    def test_synonym_changes_apply_immediately(self):
        self.assertEqual(normalize_query("фары"), "фары")
        syn = SearchSynonym.objects.create(term="фары", replacement="оптика")
        self.assertEqual(normalize_query("Фары"), "оптика")
        syn.delete()
        self.assertEqual(normalize_query("фары"), "фары")

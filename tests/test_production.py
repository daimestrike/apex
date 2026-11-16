"""Готовность к боевому запуску: настройки, проверка здоровья, очередь писем, оплата по счёту, публикация справочника."""
import os
import subprocess
import sys
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from cars.models import Visibility
from cars.selection import from_params
from core.models import Outbox
from core.services import deliver, queue_email, send_due
from crm.permissions import MANAGER
from orders.models import OrderStatus, PaymentStatus
from orders.payments import PaymentError, start_payment
from orders.services import OrderError, mark_paid_manual
from tests.test_acceptance import Base


def run_check(**env):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("APEX_")}
    return subprocess.run([sys.executable, "manage.py", "check"], cwd=settings.BASE_DIR, env={**clean, **env},
                          capture_output=True, text=True)


class ProductionSettingsTests(Base):
    def test_production_refuses_dev_secrets_and_mock_payments(self):
        result = run_check(APEX_ENV="production")
        self.assertNotEqual(result.returncode, 0)
        for need in ("APEX_SECRET_KEY", "APEX_ALLOWED_HOSTS", "оплата «mock»"):
            self.assertIn(need, result.stderr)

    def test_production_starts_with_real_settings(self):
        result = run_check(APEX_ENV="production", APEX_SECRET_KEY="x" * 50, APEX_ALLOWED_HOSTS="apex.example.ru",
                           APEX_PAYMENT_PROVIDER="none", APEX_DATABASE_URL="sqlite:///tmp-apex-check.sqlite3")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_healthz_reports_database(self):
        resp = self.client.get(reverse("healthz"))
        self.assertEqual((resp.status_code, resp.json()), (200, {"status": "ok"}))
        self.assertNotIn("sessionid", resp.cookies)


@override_settings(EMAIL_SEND_INLINE=True)
class OutboxRetryTests(Base):
    def test_email_goes_after_commit_and_failures_are_retried_then_marked(self):
        with self.captureOnCommitCallbacks(execute=True):
            message = queue_email("buyer@test.local", "Тема", "Текст")
        message.refresh_from_db()
        self.assertEqual(message.status, Outbox.Status.SENT)

        broken = Outbox.objects.create(to="x@test.local", subject="S", body="B", next_attempt_at=timezone.now())
        with mock.patch("core.services.send_mail", side_effect=OSError("smtp down")):
            deliver(broken)
            self.assertEqual(broken.status, Outbox.Status.PENDING)
            self.assertGreater(broken.next_attempt_at, timezone.now())
            self.assertEqual(send_due(), 0)  # срок повтора ещё не подошёл
            later = timezone.now() + timedelta(days=1)
            for _ in range(settings.OUTBOX_MAX_ATTEMPTS):
                send_due(now=later)
                later += timedelta(days=1)
        broken.refresh_from_db()
        self.assertEqual((broken.status, broken.attempts), (Outbox.Status.FAILED, settings.OUTBOX_MAX_ATTEMPTS))
        self.assertIn("smtp down", broken.last_error)

    def test_due_emails_are_sent_once(self):
        Outbox.objects.create(to="a@test.local", subject="S", body="B", next_attempt_at=timezone.now())
        Outbox.objects.create(to="b@test.local", subject="S", body="B")  # старое письмо без срока
        self.assertEqual(send_due(), 2)
        self.assertEqual(send_due(), 0)


class PaymentModeTests(Base):
    def confirmed_order(self):
        order = self.make_order(self.product("PAY", versions=[self.g30_rest]))
        order.status, order.payment_status = OrderStatus.CONFIRMED, PaymentStatus.AWAITING
        order.confirmed_until = timezone.now() + timedelta(days=1)
        order.save()
        return order

    @override_settings(PAYMENT_PROVIDER="none", ALLOW_MOCK_PAYMENTS=False)
    def test_without_provider_site_payment_is_off_and_manager_records_invoice(self):
        order = self.confirmed_order()
        with self.assertRaises(PaymentError):
            start_payment(order, "/")
        page = self.client.get(order.get_absolute_url())
        self.assertNotContains(page, reverse("order_pay", args=[order.number]))
        self.assertEqual(self.client.get(reverse("mock_provider", args=["any"])).status_code, 404)

        mgr = self.user("cashier@test.local", groups=[MANAGER], staff=True)
        with self.assertRaises(OrderError):
            mark_paid_manual(order, mgr, order.payable_amount, "invoice")  # без номера платёжки нельзя
        mark_paid_manual(order, mgr, order.payable_amount, "invoice", "п/п 118")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PAID)


class PublicSelectionTests(Base):
    def test_partial_selection_does_not_match_hidden_versions_in_catalog(self):
        from cars.selection import CarSelection
        from catalog.services import filter_by_car, storefront_products

        self.g30_rest.status = Visibility.HIDDEN
        self.g30_rest.save()
        exclusive = self.product("REST-ONLY", versions=[self.g30_rest])
        broad = CarSelection(self.brand)
        self.assertNotIn(self.g30_rest.pk, broad.version_ids())
        self.assertFalse(filter_by_car(storefront_products(), broad).filter(pk=exclusive.pk).exists())
        exact = CarSelection(self.brand, self.model, self.g30, self.g30_rest)
        self.assertTrue(filter_by_car(storefront_products(), exact).filter(pk=exclusive.pk).exists())

    def test_hidden_branch_is_not_selectable_from_url_but_garage_car_still_restores(self):
        self.g30_rest.status = Visibility.HIDDEN
        self.g30_rest.save()
        params = {"brand": "bmw", "model": self.model.pk, "body": self.g30.pk, "ver": self.g30_rest.pk}
        self.assertIsNone(from_params(params).version)
        self.assertIsNone(from_params({"ver": self.g30_rest.pk}))
        self.assertEqual(from_params(params, public=False).version, self.g30_rest)

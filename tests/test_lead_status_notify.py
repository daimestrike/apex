"""Смена этапа заявки в CRM → уведомление и push клиенту в приложении."""
from django.contrib.auth import get_user_model
from django.test import TestCase

from api.models import PushDevice
from api.serializers import serialize_notification
from core.models import Outbox
from crm.models import Lead
from crm.dashboard import take
from customers.models import Customer, Notification


class LeadStatusNotifyTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="lead@apex.local", email="lead@apex.local", password="password123")
        self.customer = Customer.objects.create(user=self.user, name="Ирина", email="lead@apex.local", phone="+79180000001")
        PushDevice.objects.create(customer=self.customer, token="cafe0001", is_active=True)
        self.manager = User.objects.create_user(username="mgr", password="password123", is_staff=True)
        self.lead = Lead.objects.create(customer=self.customer, name="Ирина", phone="+79180000001", task="Обвес на G30")

    def _lead_notifs(self):
        return Notification.objects.filter(customer=self.customer, event_key__startswith=f"lead:{self.lead.pk}:")

    def test_creating_lead_does_not_notify(self):
        self.assertFalse(self._lead_notifs().exists())

    def test_status_change_creates_notification_and_push(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.lead.status = Lead.Status.OFFER
            self.lead.save()
        notif = self._lead_notifs().get()
        self.assertIn(f"#{self.lead.pk}", notif.title)
        self.assertTrue(Outbox.objects.filter(channel="push", to="cafe0001", related=f"lead:{self.lead.pk}").exists())
        data = serialize_notification(notif)
        self.assertEqual(data["kind"], "lead")
        self.assertEqual(data["lead_id"], self.lead.pk)

    def test_take_moves_to_in_progress_and_notifies(self):
        lead = Lead.objects.get(pk=self.lead.pk)  # как в CRM: свежая выборка
        with self.captureOnCommitCallbacks(execute=True):
            take(lead, self.manager)
        self.assertTrue(self._lead_notifs().filter(event_key=f"lead:{self.lead.pk}:in_progress").exists())

    def test_same_status_and_other_fields_do_not_notify(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.lead.next_action_note = "Позвонить"
            self.lead.save()
        self.assertFalse(self._lead_notifs().exists())

    def test_close_reason_is_not_exposed(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.lead.status = Lead.Status.CLOSED
            self.lead.close_reason = "клиент неадекватный"
            self.lead.save()
        notif = self._lead_notifs().get()
        self.assertNotIn("неадекват", notif.title + notif.body)

    def test_guest_lead_without_account_is_skipped(self):
        guest = Customer.objects.create(name="Гость", phone="+79180000002")
        lead = Lead.objects.create(customer=guest, name="Гость", phone="+79180000002", task="Цена")
        with self.captureOnCommitCallbacks(execute=True):
            lead.status = Lead.Status.IN_PROGRESS
            lead.save()
        self.assertFalse(Notification.objects.filter(customer=guest).exists())

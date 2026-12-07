"""Первый администратор CRM на боевом сервере.

python manage.py create_admin owner@apex.ru            — пароль спросит в терминале
python manage.py create_admin owner@apex.ru --generate — создаст случайный и покажет один раз
"""
import getpass
import secrets

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from crm.permissions import ADMIN, ROLES


class Command(BaseCommand):
    help = "Создаёт (или повышает до) администратора CRM: вход по email, роль «Администратор»"

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--name", default="Администратор")
        parser.add_argument("--generate", action="store_true", help="Сгенерировать пароль")

    def handle(self, *args, email, name, generate=False, **options):
        email = email.strip().lower()
        if "@" not in email:
            raise CommandError("Нужен email — по нему сотрудник входит в CRM")
        for role in ROLES:
            Group.objects.get_or_create(name=role)
        if generate:
            password = secrets.token_urlsafe(12)
        else:
            password = getpass.getpass("Пароль: ")
            if password != getpass.getpass("Ещё раз: "):
                raise CommandError("Пароли не совпали")
        User = get_user_model()
        user = User.objects.filter(username=email).first() or User(username=email, email=email, first_name=name)
        try:
            validate_password(password, user)
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        user.set_password(password)
        user.is_staff = True
        user.is_active = True
        user.save()
        user.groups.add(Group.objects.get(name=ADMIN))
        self.stdout.write(self.style.SUCCESS(f"Администратор {email} готов. Вход: /account/login/, затем /crm/"))
        if generate:
            self.stdout.write(f"Пароль (показывается один раз): {password}")

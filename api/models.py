"""Модели мобильного API: токены авторизации, APNs-устройства и 3D-пресеты тюнинга гаража."""
import hashlib
import secrets

from django.conf import settings
from django.db import models

from customers.models import Customer, GarageCar


def _make_token():
    return secrets.token_urlsafe(36)


def hash_token(raw: str) -> str:
    """В базе хранится только SHA-256 токена: утечка копии базы не даёт войти от имени клиентов."""
    return hashlib.sha256(raw.encode()).hexdigest()


class AuthToken(models.Model):
    """Bearer-токен для iOS-приложения APEX. Сам токен клиент получает один раз — при входе."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="api_tokens")
    token = models.CharField("SHA-256 токена", max_length=64, unique=True, db_index=True)
    # Отпечаток пароля на момент входа (как у сессий Django): после смены пароля токен перестаёт действовать.
    password_hash = models.CharField(max_length=128, blank=True)
    device_name = models.CharField("Устройство", max_length=120, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(auto_now=True)

    @classmethod
    def issue(cls, user, device_name=""):
        """Создаёт токен и возвращает его открытое значение — сохранить его потом уже нельзя."""
        raw = _make_token()
        cls.objects.create(user=user, token=hash_token(raw), password_hash=user.get_session_auth_hash(),
                           device_name=device_name[:120])
        return raw

    class Meta:
        ordering = ["-created"]
        verbose_name = "Токен API"
        verbose_name_plural = "Токены API"

    def __str__(self):
        return f"{self.user} · {self.device_name or 'iOS'}"


class PushDevice(models.Model):
    """Зарегистрированное iOS-устройство для APNs push-уведомлений."""

    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.CASCADE, related_name="push_devices")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="push_devices"
    )
    token = models.CharField("APNs device token", max_length=255, unique=True)
    platform = models.CharField("Платформа", max_length=20, default="ios")
    bundle_id = models.CharField("Bundle ID", max_length=120, default="ru.apexstyle.app")
    sandbox = models.BooleanField("APNs Sandbox", default=True)
    app_version = models.CharField("Версия приложения", max_length=40, blank=True)
    is_active = models.BooleanField("Активно", default=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated"]
        verbose_name = "Push-устройство"
        verbose_name_plural = "Push-устройства"

    def __str__(self):
        return f"{self.platform}:{self.token[:12]}…"


class GarageTuningPreset(models.Model):
    """Визуальная 3D-конфигурация машины в NFS-гараже iOS-приложения."""

    class Finish(models.TextChoices):
        METALLIC = "metallic", "Металлик"
        MATTE = "matte", "Матовый"
        SATIN = "satin", "Сатин"
        CHAMELEON = "chameleon", "Хамелеон"
        CARBON = "carbon", "Карбон"

    class RimStyle(models.TextChoices):
        SPORT5 = "sport5", "5 спиц Sport"
        MESH = "mesh", "Кованые Mesh"
        DEEP = "deep", "Deep Dish"
        TURBOFAN = "turbofan", "Aero Turbofan"

    class SpoilerStyle(models.TextChoices):
        NONE = "none", "Сток"
        DUCKTAIL = "ducktail", "Ducktail Carbon"
        STREET_GT = "street_gt", "Street GT Wing"
        TIME_ATTACK = "time_attack", "Time Attack Wing"

    class BodykitStyle(models.TextChoices):
        STOCK = "stock", "Сток"
        SPORT = "sport", "Sport Lip"
        WIDEBODY = "widebody", "GT Widebody"

    car = models.OneToOneField(GarageCar, on_delete=models.CASCADE, related_name="tuning_preset")
    paint_hex = models.CharField(max_length=16, default="#1E3A5F")
    finish = models.CharField(max_length=20, choices=Finish.choices, default=Finish.METALLIC)
    rim_style = models.CharField(max_length=20, choices=RimStyle.choices, default=RimStyle.SPORT5)
    rim_color_hex = models.CharField(max_length=16, default="#D4D8DF")
    caliper_color_hex = models.CharField(max_length=16, default="#FF2D55")
    underglow_enabled = models.BooleanField(default=True)
    underglow_hex = models.CharField(max_length=16, default="#00E5FF")
    stance_drop = models.FloatField(default=0.35)  # 0.0 (сток) .. 1.0 (максимальное занижение)
    camber_deg = models.FloatField(default=1.5)   # 0 .. 8 градусов
    spoiler_style = models.CharField(max_length=20, choices=SpoilerStyle.choices, default=SpoilerStyle.DUCKTAIL)
    bodykit_style = models.CharField(max_length=20, choices=BodykitStyle.choices, default=BodykitStyle.SPORT)
    carbon_hood = models.BooleanField(default=False)
    tint_level = models.FloatField(default=0.72)
    headlight_hex = models.CharField(max_length=16, default="#E8F4FF")
    music_station = models.CharField(max_length=40, default="night_drive")
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "3D-пресет гаража"
        verbose_name_plural = "3D-пресеты гаража"

    def __str__(self):
        return f"3D-тюнинг {self.car.title}"

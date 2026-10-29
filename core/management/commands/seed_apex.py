"""Стартовые данные APEX: справочник марок, кузова с изображениями, каталог, тарифы, роли и демо-аккаунты.

Запуск: python manage.py seed_apex [--reset] [--redraw-images]
Тестовые учётные записи (только для локальной разработки) перечислены в DEMO_USERS ниже.
"""
import json
import secrets
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files import File
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from cars.models import Body, BodyVersion, Brand, CarModel, Restyling
from catalog.models import (
    Category, Compatibility, Manufacturer, Product, ProductDependency, ProductImage, Publication, SaleEntry,
    SearchSynonym, Section, Slot,
)
from core.demo_art import car_image, product_image, shape_for
from core.models import City, DeliveryMethod, DeliveryPayer, DeliveryTariff, ShopSettings
from core.services import make_slug
from crm.permissions import ADMIN, CONTENT, MANAGER, ROLES, SENIOR
from customers.models import Customer, DiscountRule, GarageCar, ProjectItem

DEMO_PASSWORD = "apex-demo-2026"
DEMO_USERS = [
    # email, имя, роли, суперпользователь
    ("admin@apex.local", "Администратор", [ADMIN], True),
    ("manager@apex.local", "Мария (менеджер)", [MANAGER], False),
    ("senior@apex.local", "Сергей (старший менеджер)", [SENIOR], False),
    ("content@apex.local", "Ксения (контент)", [CONTENT], False),
]
DEMO_CLIENT = ("client@apex.local", "Иван Клиентов", "+79181234567")

# Стартовый перечень марок из публичного каталога MGS (раздел 9, FR18) — далее управляется в CRM.
BRANDS = [
    "Audi", "Bentley", "BMW", "Cadillac", "Changan", "Chery", "Chevrolet", "Dodge", "Exeed", "Ford", "Geely",
    "Genesis", "Haval", "Hyundai", "Jaecoo", "Jaguar", "Jeep", "Kia", "Lamborghini", "Land Rover", "Lexus",
    "Lixiang", "Mercedes Benz", "Mini Cooper", "Nissan", "Opel", "Porsche", "Rolls Royce", "Skoda", "Suzuki",
    "Tank", "Tesla", "Toyota", "Volkswagen", "Volvo", "Voyah", "Xiaomi", "Zeekr",
]
ALIASES = {
    "BMW": "БМВ, бмв, бэха", "Mercedes Benz": "Мерседес, мерседес, мерс, mercedes", "Toyota": "Тойота, тойота",
    "Porsche": "Порше, порш", "Audi": "Ауди", "Kia": "Киа", "Lixiang": "Лисян, Li Auto, лиауто",
    "Zeekr": "Зикр", "Haval": "Хавал, хавейл", "Land Rover": "Ленд Ровер, рендж ровер",
}

# марка, модель, код кузова, название, годы, [(рестайлинг, годы, цвет)]
BODIES = [
    ("BMW", "5 Series", "F10", "VI поколение", (2010, 2017),
     [(Restyling.PRE, (2010, 2013), "#2d4a7a"), (Restyling.REST, (2013, 2017), "#35577f")]),
    ("BMW", "5 Series", "G30", "VII поколение", (2017, 2023),
     [(Restyling.PRE, (2017, 2020), "#1f3b63"), (Restyling.REST, (2020, 2023), "#264d80")]),
    ("BMW", "X5", "G05", "IV поколение", (2018, None),
     [(Restyling.PRE, (2018, 2023), "#3c3f46"), (Restyling.REST, (2023, None), "#4a4d55")]),
    ("Mercedes Benz", "GLC", "X253", "I поколение", (2015, 2022),
     [(Restyling.PRE, (2015, 2019), "#5b6168"), (Restyling.REST, (2019, 2022), "#6a7178")]),
    ("Mercedes Benz", "E-Class", "W213", "V поколение", (2016, 2023),
     [(Restyling.PRE, (2016, 2020), "#24272c"), (Restyling.REST, (2020, 2023), "#2f3238")]),
    ("Toyota", "Camry", "XV70", "VIII поколение", (2017, 2024),
     [(Restyling.PRE, (2017, 2021), "#7a1f1f"), (Restyling.REST, (2021, 2024), "#8a2a26")]),
    ("Porsche", "Cayenne", "9Y0", "III поколение", (2017, None),
     [(Restyling.PRE, (2017, 2023), "#3d5a40"), (Restyling.REST, (2023, None), "#486a4b")]),
    ("Lixiang", "L7", "L7", "I поколение", (2023, None), [(Restyling.SINGLE, (2023, None), "#4b4b6b")]),
    ("Zeekr", "001", "001", "I поколение", (2021, None),
     [(Restyling.PRE, (2021, 2024), "#2b5b6b"), (Restyling.REST, (2024, None), "#2f6a7d")]),
    ("Kia", "K5", "DL3", "III поколение", (2020, None),
     [(Restyling.PRE, (2020, 2023), "#6b5b2b"), (Restyling.REST, (2023, None), "#7d6a30")]),
]

CATEGORIES = [
    (Section.PARTS, "Оптика", "optika"), (Section.PARTS, "Выхлопные системы", "vyhlop"),
    (Section.PARTS, "Аэродинамика", "aero"), (Section.PARTS, "Решётки радиатора", "reshetki"),
    (Section.PARTS, "Салон", "salon"), (Section.PARTS, "Диски", "diski"),
    (Section.BODYKIT, "Комплекты обвеса", "komplekty-obvesa"), (Section.BODYKIT, "Бамперы", "bampery"),
    (Section.BODYKIT, "Капоты и крылья", "kapoty"),
]

SLOTS = {
    "optika": Slot.LIGHTS, "vyhlop": Slot.EXHAUST, "aero": Slot.AERO, "reshetki": Slot.GRILLE, "salon": Slot.INTERIOR,
    "diski": Slot.WHEELS, "komplekty-obvesa": Slot.KIT, "bampery": Slot.BUMPERS, "kapoty": Slot.HOOD,
}

CITIES = [
    ("Краснодар", "Краснодарский край", 10), ("Москва", "Москва", 20), ("Санкт-Петербург", "Санкт-Петербург", 30),
    ("Ростов-на-Дону", "Ростовская область", 40), ("Сочи", "Краснодарский край", 50),
    ("Екатеринбург", "Свердловская область", 60),
]

# SKU, название, категория, раздел, режим, цена ₽ (None — по запросу), остаток, кузова, опции
PRODUCTS = [
    ("APX-OPT-101", "Передние фары LED в стиле рестайлинга", "optika", "parts", "in_stock", 89900, 4,
     ["mercedes-glc-x253-pre"], {"unit": "pair", "needs_coding": True, "requirements_note": "Требуется бампер в стиле рестайлинга",
                                 "kit": "Фара левая\nФара правая\nБлоки розжига\nКрепёж", "w": 14000, "l": 95}),
    ("APX-OPT-102", "Задние фонари OLED", "optika", "parts", "in_stock", 64900, 6,
     ["bmw-5-series-g30-pre", "bmw-5-series-g30-rest"], {"unit": "pair", "needs_coding": True, "w": 7000, "l": 70}),
    ("APX-OPT-103", "Фары Laser Look", "optika", "parts", "on_order", 124000, 0,
     ["bmw-5-series-f10-pre", "bmw-5-series-f10-rest"], {"unit": "pair", "lead": "21–35 дней", "w": 15000, "l": 100}),
    ("APX-OPT-104", "Дневные ходовые огни сменные", "optika", "parts", "in_stock", 12900, 12,
     ["toyota-camry-xv70-pre"], {"unit": "pair", "w": 900, "l": 35}),
    ("APX-OPT-105", "Фонари задние тонированные", "optika", "parts", "in_stock", 38900, 3,
     ["toyota-camry-xv70-pre", "toyota-camry-xv70-rest"], {"unit": "pair", "w": 6000, "l": 65}),
    ("APX-EXH-201", "Насадки глушителя в стиле M Performance", "vyhlop", "parts", "in_stock", 18900, 10,
     ["bmw-5-series-g30-pre", "bmw-5-series-g30-rest", "bmw-x5-g05-pre"], {"unit": "kit", "material": "Нержавеющая сталь", "w": 2500, "l": 45,
                                                                  "kit": "Насадка левая\nНасадка правая\nХомуты"}),
    ("APX-EXH-202", "Выхлопная система с заслонками", "vyhlop", "parts", "on_order", 289000, 0,
     ["porsche-cayenne-9y0-pre"], {"unit": "kit", "material": "Титан", "lead": "30–45 дней", "needs_coding": True,
                                   "w": 26000, "l": 180, "kit": "Средняя часть\nЗадний глушитель\nПульт заслонок"}),
    ("APX-EXH-203", "Диффузор с насадками", "vyhlop", "parts", "in_stock", 54900, 2,
     ["mercedes-e-class-w213-rest"], {"unit": "piece", "material": "Пластик ABS", "needs_painting": True, "w": 5200, "l": 150}),
    ("APX-AER-301", "Спойлер на крышку багажника", "aero", "parts", "in_stock", 21900, 8,
     ["bmw-5-series-g30-pre", "bmw-5-series-g30-rest"], {"unit": "piece", "material": "Карбон", "w": 1800, "l": 130}),
    ("APX-AER-302", "Сплиттер переднего бампера", "aero", "parts", "in_stock", 32900, 5,
     ["mercedes-glc-x253-rest"], {"unit": "piece", "material": "Карбон", "w": 3100, "l": 170}),
    ("APX-AER-303", "Накладки на пороги", "aero", "parts", "on_order", 46900, 0,
     ["kia-k5-dl3-pre", "kia-k5-dl3-rest"], {"unit": "pair", "material": "Пластик ABS", "needs_painting": True, "lead": "14–21 день",
                                             "w": 6400, "l": 190}),
    ("APX-AER-304", "Спойлер крыши", "aero", "parts", "in_stock", 27900, 4,
     ["zeekr-001-pre", "zeekr-001-rest"], {"unit": "piece", "material": "Карбон", "w": 2200, "l": 120}),
    ("APX-GRL-401", "Решётка радиатора Black Edition", "reshetki", "parts", "in_stock", 24900, 7,
     ["bmw-5-series-g30-rest"], {"unit": "piece", "material": "Пластик", "finish": "Глянцевый чёрный", "w": 1900, "l": 80,
                                 "restr": "Только для версий без камеры ночного видения"}),
    ("APX-GRL-402", "Решётка радиатора Panamericana", "reshetki", "parts", "in_stock", 29900, 5,
     ["mercedes-e-class-w213-pre", "mercedes-e-class-w213-rest"], {"unit": "piece", "finish": "Хром", "w": 2400, "l": 85}),
    ("APX-GRL-403", "Решётка радиатора с подсветкой", "reshetki", "parts", "on_order", None, 0,
     ["lixiang-l7-single"], {"unit": "piece", "lead": "20–30 дней", "w": 2600, "l": 110}),
    ("APX-SAL-501", "Карбоновые накладки салона", "salon", "parts", "in_stock", 34900, 6,
     ["bmw-x5-g05-pre", "bmw-x5-g05-rest"], {"unit": "kit", "material": "Карбон", "w": 1200, "l": 60,
                                             "kit": "Накладка торпедо\nНакладки дверей — 4 шт\nНакладка тоннеля"}),
    ("APX-SAL-502", "Рулевое колесо с карбоном и подогревом", "salon", "parts", "on_order", 79900, 0,
     ["bmw-5-series-g30-pre", "bmw-5-series-g30-rest", "bmw-x5-g05-pre"], {"unit": "piece", "material": "Карбон, кожа",
                                                                    "lead": "25–35 дней", "needs_coding": True, "w": 3500, "l": 50}),
    ("APX-DSK-601", "Кованые диски R21 Y-spoke", "diski", "parts", "on_order", 312000, 0,
     ["porsche-cayenne-9y0-pre", "porsche-cayenne-9y0-rest"], {"unit": "kit", "material": "Кованый алюминий", "lead": "35–50 дней",
                                                               "w": 52000, "l": 75, "kit": "Диск — 4 шт\nКолпачки\nКрепёж"}),
    ("APX-DSK-602", "Литые диски R19", "diski", "parts", "in_stock", 96000, 2,
     ["toyota-camry-xv70-pre", "toyota-camry-xv70-rest", "kia-k5-dl3-pre"], {"unit": "kit", "w": 48000, "l": 70,
                                                                             "kit": "Диск — 4 шт"}),
    ("APX-BK-701", "Комплект обвеса M-Sport", "komplekty-obvesa", "bodykit", "on_order", 189000, 0,
     ["bmw-5-series-g30-pre"], {"unit": "kit", "material": "Полипропилен", "needs_painting": True, "needs_fasteners": True,
                                "lead": "21–30 дней", "w": 38000, "l": 200,
                                "kit": "Передний бампер\nЗадний бампер\nПороги — 2 шт\nДиффузор\nРешётки"}),
    ("APX-BK-702", "Обвес AMG Line для GLC", "komplekty-obvesa", "bodykit", "on_order", 214000, 0,
     ["mercedes-glc-x253-pre"], {"unit": "kit", "material": "Полипропилен", "needs_painting": True, "lead": "25–35 дней",
                                 "w": 41000, "l": 210, "kit": "Передний бампер в стиле рестайлинга\nЗадний бампер\nНакладки арок"}),
    ("APX-BK-703", "Обвес GT для Cayenne", "komplekty-obvesa", "bodykit", "on_order", 468000, 0,
     ["porsche-cayenne-9y0-pre"], {"unit": "kit", "material": "Карбон", "lead": "45–60 дней", "needs_other_parts": True,
                                   "w": 46000, "l": 220, "kit": "Передний бампер\nКапот\nКрылья\nДиффузор\nСпойлер"}),
    ("APX-BK-704", "Обвес Black Knight для Camry", "komplekty-obvesa", "bodykit", "on_order", 98000, 0,
     ["toyota-camry-xv70-rest"], {"unit": "kit", "material": "Пластик ABS", "needs_painting": True, "lead": "14–25 дней",
                                  "w": 22000, "l": 190}),
    ("APX-BK-705", "Обвес для Lixiang L7", "komplekty-obvesa", "bodykit", "on_order", None, 0,
     ["lixiang-l7-single"], {"unit": "kit", "lead": "30–45 дней", "w": 30000, "l": 200}),
    ("APX-BMP-801", "Передний бампер в стиле рестайлинга GLC", "bampery", "bodykit", "on_order", 76000, 0,
     ["mercedes-glc-x253-pre"], {"unit": "piece", "needs_painting": True, "lead": "20–30 дней", "w": 14000, "l": 190}),
    ("APX-BMP-802", "Задний бампер M-Tech для F10", "bampery", "bodykit", "on_order", 59000, 0,
     ["bmw-5-series-f10-pre", "bmw-5-series-f10-rest"], {"unit": "piece", "needs_painting": True, "lead": "20–30 дней",
                                                         "w": 12000, "l": 185}),
    ("APX-KAP-901", "Карбоновый капот", "kapoty", "bodykit", "on_order", 154000, 0,
     ["bmw-5-series-g30-pre", "bmw-5-series-g30-rest"], {"unit": "piece", "material": "Карбон", "lead": "30–40 дней",
                                                         "w": 9000, "l": 170}),
    ("APX-KAP-902", "Крылья с жабрами", "kapoty", "bodykit", "on_order", 68000, 0,
     ["kia-k5-dl3-pre"], {"unit": "pair", "needs_painting": True, "lead": "20–30 дней", "w": 8000, "l": 120}),
]


class Command(BaseCommand):
    help = "Заполняет APEX стартовыми данными для разработки и демонстрации"

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Удалить каталог и справочник перед заполнением")
        parser.add_argument("--redraw-images", action="store_true", help="Перерисовать демо-изображения кузовов и товаров")

    @transaction.atomic
    def handle(self, *args, reset=False, redraw_images=False, **options):
        if reset:
            self.stdout.write("Очистка…")
            from orders.models import Order

            if Order.objects.exists():
                self.stderr.write("Есть заказы — --reset недоступен, чтобы не потерять историю.")
                return
            GarageCar.objects.all().delete()
            SaleEntry.objects.all().delete()
            Product.objects.all().delete()
            BodyVersion.objects.all().delete()
            Body.objects.all().delete()
            CarModel.objects.all().delete()
            Brand.objects.all().delete()

        ShopSettings.get()
        DiscountRule.get()  # процент не утверждён — программа выключена до решения владельца

        self._roles_and_users()
        cities = self._cities()
        versions = self._cars(redraw=redraw_images)
        self._catalog(versions, redraw=redraw_images)
        self._client(versions, cities)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: {Brand.objects.count()} марок, {BodyVersion.objects.count()} версий кузова, "
            f"{Product.objects.count()} товаров. Тестовые аккаунты — в DEMO_USERS этой команды."
        ))

    def _roles_and_users(self):
        for role in ROLES:
            Group.objects.get_or_create(name=role)
        User = get_user_model()
        for email, name, roles, superuser in DEMO_USERS:
            user, created = User.objects.get_or_create(username=email, defaults={"email": email, "first_name": name})
            user.is_staff = True
            user.is_superuser = superuser
            if created:
                user.set_password(DEMO_PASSWORD)
            user.save()
            user.groups.set(Group.objects.filter(name__in=roles))

    def _cities(self):
        cities = {}
        for name, region, sort in CITIES:
            cities[name], _ = City.objects.get_or_create(name=name, defaults={"region": region, "sort": sort})
        for city in cities.values():
            if city.name == "Краснодар":
                DeliveryTariff.objects.get_or_create(city=city, method=DeliveryMethod.PICKUP, defaults={
                    "base_cost": 0, "is_final": True, "payer": DeliveryPayer.SHOP, "note": "Шоурум, ул. Примерная, 1"})
                DeliveryTariff.objects.get_or_create(city=city, method=DeliveryMethod.COURIER, defaults={
                    "base_cost": 50000, "is_final": True, "payer": DeliveryPayer.SHOP, "carrier": "Курьер APEX",
                    "max_weight_kg": 30, "max_length_cm": 150})
            else:
                DeliveryTariff.objects.get_or_create(city=city, method=DeliveryMethod.TERMINAL, defaults={
                    "base_cost": 150000, "is_final": False, "payer": DeliveryPayer.CARRIER, "carrier": "ТК «Деловые линии»",
                    "max_weight_kg": 20, "max_length_cm": 120,
                    "note": "Ориентир для мелких посылок; крупногабарит считает менеджер"})
                DeliveryTariff.objects.get_or_create(city=city, method=DeliveryMethod.COURIER, defaults={
                    "base_cost": 120000, "is_final": True, "payer": DeliveryPayer.SHOP, "carrier": "СДЭК",
                    "max_weight_kg": 10, "max_length_cm": 80})
        return cities

    def _cars(self, redraw=False):
        for i, name in enumerate(BRANDS):
            Brand.objects.get_or_create(name=name, defaults={"slug": make_slug(name), "aliases": ALIASES.get(name, ""),
                                                             "sort": 100 + i})
        versions = {}
        for brand_name, model_name, code, title, years, rests in BODIES:
            brand = Brand.objects.get(name=brand_name)
            model, _ = CarModel.objects.get_or_create(brand=brand, name=model_name)
            body, _ = Body.objects.get_or_create(model=model, code=code, defaults={
                "title": title, "year_from": years[0], "year_to": years[1]})
            for restyling, (y_from, y_to), color in rests:
                parts = [brand_name.split()[0], model_name] + ([code] if code != model_name else []) + [restyling]
                vcode = make_slug("-".join(parts))
                version, created = BodyVersion.objects.get_or_create(body=body, restyling=restyling, defaults={
                    "code": vcode, "year_from": y_from, "year_to": y_to,
                    "image_caption": f"{brand_name} {model_name} {code}", "image_source": "Схема APEX (демо)"})
                if created or not version.image or redraw:
                    if version.image:
                        version.image.delete(save=False)
                    version.image.save(f"{vcode}-{secrets.token_hex(3)}.png", car_image(shape_for(model_name), color, seed=len(versions)), save=True)
                versions[vcode] = version
        self._photos(versions)
        return versions

    def _photos(self, versions):
        """Реальные фото кузовов для гаража: свободные лицензии Wikimedia Commons, автор указан на сайте.

        Своё фото, загруженное в CRM, не трогаем — заменяем только демо-фото."""
        root = Path(__file__).resolve().parents[2] / "demo_photos"
        for entry in json.loads((root / "photos.json").read_text(encoding="utf-8")):
            version = versions.get(entry["version"])
            if not version or (version.photo and not version.photo.name.split("/")[-1].startswith("demo-")):
                continue
            if version.photo:
                version.photo.delete(save=False)
            with open(root / entry["file"], "rb") as fh:
                version.photo.save(f"demo-{entry['version']}-{secrets.token_hex(3)}.jpg", File(fh), save=False)
            version.photo_credit = entry["credit"]
            version.photo_url = entry["url"]
            version.photo_spots = entry["spots"]
            version.save(update_fields=["photo", "photo_credit", "photo_url", "photo_spots"])

    def _catalog(self, versions, redraw=False):
        cats = {}
        for i, (section, name, slug) in enumerate(CATEGORIES):
            cats[slug], _ = Category.objects.get_or_create(slug=slug, defaults={"section": section, "name": name, "sort": i})
            if not cats[slug].slot:  # зона машины в гараже — потом меняется в CRM
                cats[slug].slot = SLOTS[slug]
                cats[slug].save(update_fields=["slot"])
        own, _ = Manufacturer.objects.get_or_create(name="APEX Design", defaults={"country": "Россия"})
        carbon, _ = Manufacturer.objects.get_or_create(name="Carbon Lab", defaults={"country": "Китай"})
        for term, repl in [("бмв", "bmw"), ("мерседес", "mercedes"), ("мерс", "mercedes"), ("тойота", "toyota"),
                           ("камри", "camry"), ("порше", "porsche"), ("кайен", "cayenne"), ("лисян", "lixiang"),
                           ("зикр", "zeekr"), ("киа", "kia")]:
            SearchSynonym.objects.get_or_create(term=term, defaults={"replacement": repl})
        admin = get_user_model().objects.filter(username=DEMO_USERS[0][0]).first()
        now = timezone.now()
        created_products = {}
        for n, (sku, name, cat, section, mode, price, stock, compat, opt) in enumerate(PRODUCTS):
            product, created = Product.objects.get_or_create(sku=sku, defaults={
                "name": name, "slug": make_slug(f"{name}-{sku}"), "category": cats[cat], "section": section,
                "manufacturer": carbon if "Карбон" in opt.get("material", "") else own,
                "sale_mode": mode, "price": price * 100 if price else None, "stock": stock,
                "unit": opt.get("unit", "piece"), "lead_time": opt.get("lead", ""), "material": opt.get("material", ""),
                "finish": opt.get("finish", ""), "kit_contents": opt.get("kit", ""),
                "needs_painting": opt.get("needs_painting", False), "needs_fasteners": opt.get("needs_fasteners", False),
                "needs_coding": opt.get("needs_coding", False), "needs_other_parts": opt.get("needs_other_parts", False),
                "requirements_note": opt.get("requirements_note", ""),
                "weight_g": int(opt.get("w", 1000) * 0.85), "pack_weight_g": opt.get("w"), "pack_length_cm": opt.get("l"),
                "pack_width_cm": 60, "pack_height_cm": 40, "is_featured": n % 3 == 0,
                "description": (f"{name} от APEX. Деталь подобрана под конкретные кузова — список совместимости ниже. "
                                "Перед заказом проверьте обязательные доработки рядом с кнопкой заказа."),
                "old_price": int(price * 100 * 1.15) if price and n % 5 == 1 else None,
            })
            created_products[sku] = product
            if not created:
                if redraw:
                    for image in product.images.all():
                        if not image.image.name.rsplit("/", 1)[-1].startswith(sku.lower()):
                            continue  # фото, загруженные сотрудниками, не трогаем
                        image.image.delete(save=False)
                        image.image.save(f"{sku.lower()}-{image.position + 1}-{secrets.token_hex(3)}.jpg",
                                         product_image(name, sku, cat, image.position), save=True)
                continue
            for i in range(3 if n % 4 == 0 else 2):
                ProductImage.objects.create(product=product, image=product_image(name, sku, cat, i),
                                            alt=f"{name} — фото {i + 1}", position=i, is_cover=i == 0)
            for code in compat:
                Compatibility.objects.create(product=product, version=versions[code], source="Каталог производителя",
                                             restrictions=opt.get("restr", ""), checked_by=admin, checked_at=now)
            product.publication = Publication.PUBLISHED
            product.published_at = now - timedelta(days=len(PRODUCTS) - n)
            if product.publish_errors():
                product.publication = Publication.DRAFT
            product.save()
        # Фары GLC требуют рестайлингового бампера — обязательная зависимость (FR03).
        ProductDependency.objects.get_or_create(
            product=created_products["APX-OPT-101"], depends_on=created_products["APX-BMP-801"],
            defaults={"kind": "required", "reason": "Фары рестайлинга встают только с бампером рестайлинга"})
        ProductDependency.objects.get_or_create(
            product=created_products["APX-BK-701"], depends_on=created_products["APX-EXH-201"],
            defaults={"kind": "recommended", "reason": "Насадки под диффузор M-Sport"})
        for pos, (sku, price) in enumerate([("APX-EXH-201", 15900), ("APX-AER-301", 17900), ("APX-GRL-402", 23900),
                                            ("APX-BK-704", 84000)]):
            product = created_products[sku]
            if not product.sale_entries.exists():
                SaleEntry.objects.create(product=product, sale_price=price * 100, position=pos, notified=True,
                                         starts_at=now - timedelta(days=2), ends_at=now + timedelta(days=30))

    def _client(self, versions, cities):
        User = get_user_model()
        email, name, phone = DEMO_CLIENT
        user, created = User.objects.get_or_create(username=email, defaults={"email": email, "first_name": name})
        if created:
            user.set_password(DEMO_PASSWORD)
            user.save()
        customer, _ = Customer.objects.get_or_create(user=user, defaults={
            "name": name, "email": email, "phone": phone, "city": cities["Краснодар"], "email_confirmed": True})
        if not customer.cars.exists():
            # Пять машин, включая два «пятёрки» BMW разных поколений (FR15).
            for i, (code, title, year) in enumerate([
                ("bmw-5-series-g30-rest", "Каждый день", 2021), ("bmw-5-series-f10-rest", "Старая пятёрка", 2015),
                ("mercedes-glc-x253-pre", "Жене", 2018), ("porsche-cayenne-9y0-pre", "Проект", 2020),
                ("toyota-camry-xv70-rest", "Такси-проект", 2022),
            ]):
                car = GarageCar.objects.create(customer=customer, version=versions[code], name=title, year=year,
                                               is_primary=i == 0)
                if i == 0:  # демо-проект тюнинга для основной машины
                    for sku in ("APX-KAP-901", "APX-OPT-102"):
                        product = Product.objects.filter(sku=sku).first()
                        if product:
                            ProjectItem.objects.get_or_create(car=car, product=product)

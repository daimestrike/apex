"""Справочник: модели, кузова и рестайлинги из списка клиента (ноябрь 2026), пока без фото.

Миграция только добавляет недостающее и ничего не меняет в существующих записях, поэтому безопасна для базы,
где справочник уже заполнен через seed_apex или CRM, и для пустой базы. Повторный запуск ничего не дублирует.

Сопоставление:
- марка — по slug, затем по названию без учёта регистра;
- модель — по названию без учёта регистра, пробелов и дефисов («3-Series» = «3 Series»);
- кузов — внутри модели по любому из кодов: «W204 / S204» из списка совпадает с уже заведённым «W204 / C204»;
- версия — по рестайлингу внутри кузова; у найденного кузова добавляются только недостающие версии.

Новые кузова хранятся в формате справочника — коды через « / ».
"""
import re

from django.db import migrations
from django.utils.text import slugify

PRE, REST, SINGLE = "pre", "rest", "single"
NOW = None  # «по настоящее время»

# Марки создаются, только если их ещё нет. Синонимы и порядок — как в seed_apex, чтобы сид потом их не терял.
BRANDS = {
    "BMW": ("bmw", "БМВ, бмв, бэха", 102),
    "Mercedes Benz": ("mercedes-benz", "Мерседес, мерседес, мерс, mercedes", 122),
    "Volkswagen": ("volkswagen", "Фольксваген, фольксваген, VW, фольц", 133),
    "Skoda": ("skoda", "Škoda, Шкода, шкода", 128),
    "Mazda": ("mazda", "Мазда, мазда", 121),
    "Kia": ("kia", "Киа", 117),
}

# Синонимы новых моделей. Для моделей из seed_apex — те же, что там.
MODEL_ALIASES = {
    "A-Class": "а-класс, а класс, a класс", "C-Class": "с-класс, с класс, ц класс", "E-Class": "е-класс, е класс",
    "E-Class Coupe": "е-класс купе, e купе", "CLA": "цла, сла", "CLE": "цле", "CLS": "цлс, слс",
    "B-Class": "б-класс, б класс, b класс", "C-Class Coupe": "с-класс купе, c купе, ц купе",
    "CLS Shooting Brake": "цлс универсал, cls универсал, шутинг брейк", "GLA": "гла", "GLK": "глк",
    "2 Series": "2 серия, двойка, 2er", "3 Series": "3 серия, тройка, трешка, 3er",
    "4 Series": "4 серия, четверка, 4er", "5 Series": "5 серия, пятерка, 5er, i5",
    "5 Series GT": "5 gt, пятерка gt, гран туризмо", "6 Series": "6 серия, шестерка, 6er",
    "7 Series": "7 серия, семерка, 7er", "8 Series": "8 серия, восьмерка, 8er",
    "X3": "х3", "X4": "х4", "X5": "х5", "X6": "х6", "X6 M": "х6 м, x6m", "X7": "х7",
    "Golf": "гольф", "Jetta": "джетта", "Octavia": "октавия", "MX-5": "Miata, миата, мх5, мх-5", "Stinger": "стингер",
}

# марка, модель, коды кузова, название поколения, [(рестайлинг, год с, год по)]
BODIES = [
    ("Mercedes Benz", "A-Class", "W177 / V177", "IV поколение", [(PRE, 2018, 2022), (REST, 2023, NOW)]),
    ("Mercedes Benz", "A-Class", "W176", "III поколение", [(PRE, 2012, 2015), (REST, 2015, 2018)]),
    ("Mercedes Benz", "B-Class", "W246", "II поколение", [(PRE, 2011, 2014), (REST, 2014, 2018)]),
    ("Mercedes Benz", "C-Class", "W204 / S204", "III поколение", [(PRE, 2007, 2011), (REST, 2011, 2014)]),
    ("Mercedes Benz", "C-Class Coupe", "C204", "", [(REST, 2011, 2015)]),
    ("Mercedes Benz", "C-Class", "W205 / S205", "IV поколение", [(PRE, 2014, 2018), (REST, 2018, 2021)]),
    ("Mercedes Benz", "C-Class Coupe", "C205", "", [(PRE, 2015, 2018), (REST, 2018, 2023)]),
    ("Mercedes Benz", "E-Class", "W212", "IV поколение", [(PRE, 2009, 2013), (REST, 2013, 2016)]),
    ("Mercedes Benz", "E-Class Coupe", "C207", "", [(PRE, 2009, 2013), (REST, 2013, 2017)]),
    ("Mercedes Benz", "E-Class", "W213", "V поколение", [(PRE, 2016, 2020), (REST, 2020, 2023)]),
    ("Mercedes Benz", "E-Class Coupe", "C238", "I поколение", [(PRE, 2017, 2020), (REST, 2020, 2023)]),
    ("Mercedes Benz", "CLA", "C117 / X117", "I поколение", [(PRE, 2013, 2016), (REST, 2016, 2019)]),
    ("Mercedes Benz", "CLA", "C118 / X118", "II поколение", [(PRE, 2019, 2023), (REST, 2023, 2025)]),
    ("Mercedes Benz", "CLE", "C236", "I поколение", [(SINGLE, 2023, NOW)]),
    ("Mercedes Benz", "CLS", "C218", "II поколение", [(PRE, 2011, 2014), (REST, 2014, 2018)]),
    ("Mercedes Benz", "CLS Shooting Brake", "X218", "I поколение", [(PRE, 2012, 2014), (REST, 2014, 2018)]),
    ("Mercedes Benz", "CLS", "C257", "III поколение", [(PRE, 2018, 2021), (REST, 2021, 2023)]),
    ("Mercedes Benz", "GLA", "X156", "I поколение", [(PRE, 2013, 2017), (REST, 2017, 2020)]),
    ("Mercedes Benz", "GLK", "X204", "I поколение", [(PRE, 2008, 2012), (REST, 2012, 2015)]),

    ("BMW", "2 Series", "G42", "II поколение", [(PRE, 2021, 2024), (REST, 2024, NOW)]),
    ("BMW", "3 Series", "F30 / F31", "VI поколение", [(PRE, 2011, 2015), (REST, 2015, 2019)]),
    ("BMW", "3 Series", "G20 / G21", "VII поколение", [(PRE, 2018, 2022), (REST, 2022, NOW)]),
    ("BMW", "4 Series", "F32 / F33 / F36", "I поколение", [(PRE, 2013, 2017), (REST, 2017, 2020)]),
    ("BMW", "4 Series", "G22 / G23 / G26", "II поколение", [(PRE, 2020, 2024), (REST, 2024, NOW)]),
    ("BMW", "5 Series", "F10 / F11", "VI поколение", [(PRE, 2010, 2013), (REST, 2013, 2017)]),
    ("BMW", "5 Series", "G30 / G31", "VII поколение", [(PRE, 2016, 2020), (REST, 2020, 2023)]),
    ("BMW", "5 Series", "G60 / G61", "VIII поколение, i5", [(SINGLE, 2023, NOW)]),
    ("BMW", "5 Series GT", "F07", "I поколение", [(PRE, 2009, 2013), (REST, 2013, 2017)]),
    ("BMW", "6 Series", "F06 / F12 / F13", "III поколение", [(PRE, 2011, 2015), (REST, 2015, 2018)]),
    ("BMW", "7 Series", "F01 / F02", "V поколение", [(PRE, 2008, 2012), (REST, 2012, 2015)]),
    ("BMW", "7 Series", "G11 / G12", "VI поколение", [(PRE, 2015, 2019), (REST, 2019, 2022)]),
    ("BMW", "8 Series", "G14 / G15 / G16", "II поколение", [(PRE, 2018, 2022), (REST, 2022, NOW)]),
    ("BMW", "X3", "G01", "III поколение", [(PRE, 2017, 2021), (REST, 2021, 2024)]),
    ("BMW", "X4", "G02", "II поколение", [(PRE, 2018, 2021), (REST, 2021, 2025)]),
    ("BMW", "X5", "F15", "III поколение", [(SINGLE, 2013, 2018)]),
    ("BMW", "X6", "F16", "II поколение", [(SINGLE, 2014, 2019)]),
    ("BMW", "X5", "G05", "IV поколение", [(PRE, 2018, 2023), (REST, 2023, 2026)]),
    ("BMW", "X6", "G06", "III поколение", [(PRE, 2019, 2023), (REST, 2023, NOW)]),
    ("BMW", "X6 M", "F96", "III поколение", [(PRE, 2019, 2023), (REST, 2023, NOW)]),
    ("BMW", "X7", "G07", "I поколение", [(PRE, 2018, 2022), (REST, 2022, NOW)]),

    ("Volkswagen", "Golf", "Mk4", "IV поколение", [(SINGLE, 1997, 2003)]),
    ("Volkswagen", "Golf", "Mk5", "V поколение", [(SINGLE, 2003, 2008)]),
    ("Volkswagen", "Jetta", "Mk5", "V поколение", [(SINGLE, 2004, 2010)]),
    ("Volkswagen", "Golf", "Mk6", "VI поколение", [(SINGLE, 2008, 2012)]),
    ("Skoda", "Octavia", "A7", "III поколение (Mk3)", [(PRE, 2012, 2017), (REST, 2017, 2020)]),
    ("Mazda", "MX-5", "ND", "IV поколение", [(SINGLE, 2015, NOW)]),
    ("Kia", "Stinger", "CK", "I поколение", [(PRE, 2017, 2020), (REST, 2020, 2023)]),
]


def code_tokens(code):
    """«W204/S204», «W204 / S204», «w204, s204» → {"W204", "S204"}."""
    return {t for t in re.split(r"[\s/,;]+", (code or "").upper()) if t}


def model_key(name):
    return re.sub(r"[^0-9a-zа-яё]+", "", (name or "").lower())


def find_brand(Brand, name):
    slug = BRANDS[name][0]
    return Brand.objects.filter(slug=slug).first() or Brand.objects.filter(name__iexact=name).first()


def find_model(CarModel, brand, name):
    key = model_key(name)
    return next((m for m in CarModel.objects.filter(brand=brand) if model_key(m.name) == key), None)


def find_body(Body, model, code):
    """Кузов той же модели, у которого есть хотя бы один общий код. При нескольких — с наибольшим пересечением."""
    tokens = code_tokens(code)
    best, best_overlap = None, 0
    for body in Body.objects.filter(model=model):
        overlap = len(tokens & code_tokens(body.code))
        if overlap > best_overlap:
            best, best_overlap = body, overlap
    return best


def version_code(BodyVersion, brand_name, model_name, code, restyling):
    parts = [brand_name.split()[0], model_name] + ([code] if code != model_name else []) + [restyling]
    base = slugify("-".join(parts))[:76]
    candidate, n = base, 2
    while BodyVersion.objects.filter(code=candidate).exists():
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def forwards(apps, schema_editor):
    Brand = apps.get_model("cars", "Brand")
    CarModel = apps.get_model("cars", "CarModel")
    Body = apps.get_model("cars", "Body")
    BodyVersion = apps.get_model("cars", "BodyVersion")

    for brand_name, model_name, code, title, versions in BODIES:
        brand = find_brand(Brand, brand_name)
        if brand is None:
            slug, aliases, sort = BRANDS[brand_name]
            brand = Brand.objects.create(name=brand_name, slug=slug, aliases=aliases, sort=sort)
        model = find_model(CarModel, brand, model_name)
        if model is None:
            model = CarModel.objects.create(brand=brand, name=model_name, aliases=MODEL_ALIASES.get(model_name, ""))
        body = find_body(Body, model, code)
        if body is None:
            open_ended = any(y_to is None for _, _, y_to in versions)
            body = Body.objects.create(
                model=model, code=code, title=title,
                year_from=min(y_from for _, y_from, _ in versions),
                year_to=None if open_ended else max(y_to for _, _, y_to in versions),
            )
        existing = set(BodyVersion.objects.filter(body=body).values_list("restyling", flat=True))
        for restyling, y_from, y_to in versions:
            if restyling in existing:
                continue
            BodyVersion.objects.create(
                body=body, restyling=restyling, year_from=y_from, year_to=y_to,
                code=version_code(BodyVersion, brand.name, model.name, body.code, restyling),
            )


class Migration(migrations.Migration):

    dependencies = [
        ("cars", "0002_version_photo"),
    ]

    # Обратно — ничего: на версии уже могут ссылаться товары, гараж и заказы (PROTECT).
    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

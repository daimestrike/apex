"""Категории раздела «Запчасти» из списка клиента (ноябрь 2026).

Только добавляет: категория, найденная по slug или по названию (без учёта регистра и «ё»), не меняется —
ни название, ни описание, ни зона в гараже. Повторный запуск ничего не дублирует.
Решётки и спойлеры по просьбе клиента не делятся на подвиды — по одной категории.
"""
from django.db import migrations

PARTS = "parts"

# slug, название, зона машины в гараже, порядок, описание
CATEGORIES = [
    ("reshetki", "Решётки радиатора", "grille", 3, ""),  # уже есть в seed_apex; создаётся только в пустой базе
    ("guby-i-splittery", "Передние губы и сплиттеры", "bumpers", 10,
     "Накладки под передний бампер: губы, сплиттеры, клыки."),
    ("lezviya-porogov", "Лезвия порогов и боковые юбки", "aero", 11, "Накладки на пороги и боковые юбки."),
    ("spojlery", "Спойлеры", "aero", 12,
     "Спойлеры на крышку багажника, на крышу и дополнительные центральные."),
    ("diffuzory", "Задние диффузоры", "bumpers", 13, "Диффузоры заднего бампера, в том числе под насадки выхлопа."),
    ("nakladki-zadnego-bampera", "Накладки и уголки заднего бампера", "bumpers", 14,
     "Боковые накладки, уголки и элероны заднего бампера."),
    ("kryshki-zerkal", "Крышки боковых зеркал", "", 15, "Корпуса и накладки боковых зеркал."),
    ("zhabry-i-nakladki-krylev", "Жабры и накладки на передние крылья", "hood", 16,
     "Жабры, вставки и накладки на передние крылья."),
    ("vstavki-vozduhozabornikov", "Вставки воздухозаборников", "bumpers", 17,
     "Сетки, рамки и вставки воздухозаборников бампера."),
]


def _key(name):
    return " ".join((name or "").lower().replace("ё", "е").split())


def forwards(apps, schema_editor):
    Category = apps.get_model("catalog", "Category")
    by_name = {_key(c.name): c for c in Category.objects.all()}
    for slug, name, slot, sort, description in CATEGORIES:
        if Category.objects.filter(slug=slug).exists() or _key(name) in by_name:
            continue
        by_name[_key(name)] = Category.objects.create(
            section=PARTS, slug=slug, name=name, slot=slot, sort=sort, description=description, is_active=True,
        )


class Migration(migrations.Migration):

    dependencies = [
        ("catalog", "0002_category_slot"),
    ]

    # Обратно — ничего: в категориях уже могут быть товары (PROTECT).
    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

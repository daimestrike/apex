"""Справочник: фото кузовов от клиента (ноябрь 2026), годы и названия как у клиента.

- Марки «Mercedes Benz» → «Mercedes-Benz», «Skoda» → «Škoda» (slug прежний, старое написание остаётся в синонимах).
  Переименовываем, только если название не меняли в CRM.
- C-Class: купе C204 и C205 — отдельная модель «C-Class Coupe», поэтому у седанов из демо-данных
  «W204 / C204» → «W204 / S204», «W205 / C205 / S205» → «W205 / S205».
- Годы версий — по подписям фото клиента (cars/client_photos/photos.json).
- Фото ставятся вместо пустых и демо-фото; фото, загруженные в CRM, не трогаются. Подпись автора у этих фото не нужна.

Повторный запуск ничего не меняет. Обратно — ничего: фото и годы можно поправить в CRM.
"""
from django.db import migrations

from cars import photo_import

BRAND_RENAMES = [
    # slug, старое название, новое, синонимы
    ("mercedes-benz", "Mercedes Benz", "Mercedes-Benz", "Mercedes Benz, Мерседес, мерседес, мерс, mercedes"),
    ("skoda", "Skoda", "Škoda", "Skoda, Шкода, шкода"),
]
# модель, старый код кузова, новый, модель, где теперь живёт купе
SEDAN_CODES = [
    ("C-Class", "W204 / C204", "W204 / S204", "C-Class Coupe"),
    ("C-Class", "W205 / C205 / S205", "W205 / S205", "C-Class Coupe"),
]


def forwards(apps, schema_editor):
    Brand = apps.get_model("cars", "Brand")
    Body = apps.get_model("cars", "Body")
    BodyVersion = apps.get_model("cars", "BodyVersion")

    for slug, old, new, aliases in BRAND_RENAMES:
        Brand.objects.filter(slug=slug, name=old).update(name=new, aliases=aliases)

    for model_name, old, new, coupe_model in SEDAN_CODES:
        body = Body.objects.filter(model__brand__slug="mercedes-benz", model__name=model_name, code=old).first()
        coupe_exists = Body.objects.filter(model__brand__slug="mercedes-benz", model__name=coupe_model).exists()
        if body and coupe_exists and not Body.objects.filter(model=body.model, code=new).exists():
            body.code = new
            body.save(update_fields=["code"])

    for version in BodyVersion.objects.filter(image_caption__startswith="Mercedes Benz "):
        version.image_caption = version.image_caption.replace("Mercedes Benz ", "Mercedes-Benz ", 1)
        for _, old, new, _ in SEDAN_CODES:
            version.image_caption = version.image_caption.replace(old, new)
        version.save(update_fields=["image_caption"])

    photo_import.apply_years(Brand, Body, BodyVersion)
    photo_import.apply_photos(Brand, BodyVersion)


class Migration(migrations.Migration):

    dependencies = [
        ("cars", "0003_client_models_2026_11"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

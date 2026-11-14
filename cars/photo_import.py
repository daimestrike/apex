"""Фото кузовов от клиента (ноябрь 2026): `cars/client_photos/` + `photos.json`.

Снимки студийные, кадрированы по машине (1600×865), точки зон рассчитаны по рамке машины — поправить их можно
мышью в CRM → «Справочник авто». Используется data-миграцией 0004 и командой seed_apex.

Версия ищется не по коду (он зависит от того, кто завёл кузов — сид или миграция), а по марке, модели,
любому общему коду кузова и рестайлингу. Функции принимают модели параметрами, чтобы работать и в миграции.
"""
import json
import re
import secrets
from pathlib import Path

from django.core.files import File

ROOT = Path(__file__).resolve().parent / "client_photos"


def entries():
    return json.loads((ROOT / "photos.json").read_text(encoding="utf-8"))


def _tokens(code):
    return {t for t in re.split(r"[\s/,;]+", (code or "").upper()) if t}


def _model_key(name):
    return re.sub(r"[^0-9a-zа-яё]+", "", (name or "").lower())


def find_version(Brand, BodyVersion, entry):
    brand = Brand.objects.filter(slug=entry["brand"]).first()
    if brand is None:
        return None
    key, tokens = _model_key(entry["model"]), _tokens(entry["body"])
    best, best_overlap = None, 0
    for version in BodyVersion.objects.filter(body__model__brand=brand, restyling=entry["restyling"]).select_related(
            "body__model"):
        if _model_key(version.body.model.name) != key:
            continue
        overlap = len(tokens & _tokens(version.body.code))
        if overlap > best_overlap:
            best, best_overlap = version, overlap
    return best


def apply_years(Brand, Body, BodyVersion):
    """Годы версий — как в подписях клиента; годы кузова пересчитываются по его версиям."""
    bodies = set()
    for entry in entries():
        year_from, year_to = entry["years"]
        version = find_version(Brand, BodyVersion, entry)
        if version is None or year_from is None or (version.year_from, version.year_to) == (year_from, year_to):
            continue
        version.year_from, version.year_to = year_from, year_to
        version.save(update_fields=["year_from", "year_to"])
        bodies.add(version.body_id)
    for body in Body.objects.filter(pk__in=bodies):
        years = list(BodyVersion.objects.filter(body=body).values_list("year_from", "year_to"))
        starts = [y for y, _ in years if y]
        body.year_from = min(starts) if starts else body.year_from
        body.year_to = None if any(y is None for _, y in years) else max(y for _, y in years)
        body.save(update_fields=["year_from", "year_to"])


def apply_photos(Brand, BodyVersion):
    """Ставит фото клиента вместо пустого или демо-фото. Фото, загруженное в CRM, не трогает. Возвращает число фото."""
    done = 0
    for entry in entries():
        version = find_version(Brand, BodyVersion, entry)
        if version is None:
            continue
        current = version.photo.name.rsplit("/", 1)[-1] if version.photo else ""
        if current and not current.startswith("demo-"):
            continue
        if version.photo:
            version.photo.delete(save=False)
        with open(ROOT / entry["file"], "rb") as fh:
            version.photo.save(f"{entry['file'][:-4]}-{secrets.token_hex(3)}.jpg", File(fh), save=False)
        version.photo_credit = ""
        version.photo_url = ""
        version.photo_spots = entry["spots"]
        version.save(update_fields=["photo", "photo_credit", "photo_url", "photo_spots"])
        done += 1
    return done

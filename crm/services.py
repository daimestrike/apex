import csv
import io
import re
from decimal import InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from catalog.models import (
    Category, CompatStatus, Compatibility, Manufacturer, Product, Publication, SaleMode, Section, Unit,
)
from catalog.services import emit_product_events, snapshot
from cars.models import BodyVersion
from core.models import AuditLog
from core.services import audit, make_slug, quote_delivery, rub_to_kop
from customers.models import Customer, ProjectItem
from customers.services import loyalty_state
from orders.cart import price_product
from orders.models import Order, OrderItem
from orders.services import recalc


# --- ручной заказ ------------------------------------------------------------------

@transaction.atomic
def create_manual_order(customer, data, actor, lead=None):
    loyalty = loyalty_state(customer)
    version = data.get("version")
    quote = quote_delivery(data["city"], data["delivery_method"], data["lines"])
    order = Order.objects.create(
        customer=customer, name=data["name"], phone=data["phone"], email=data.get("email", ""),
        comment=data.get("comment", ""), version=version, car_label=version.full_name if version else "",
        city=data["city"], city_name=data["city"].name, delivery_method=data["delivery_method"],
        address=data.get("address", ""), delivery_cost=quote.cost, delivery_is_final=quote.is_final,
        delivery_payer=quote.payer, delivery_carrier=quote.carrier, delivery_note=quote.note,
        loyalty_percent=loyalty.percent, payment_terms=data["payment_terms"], source="crm", lead=lead,
        manager=actor,
    )
    from cars.selection import CarSelection
    from catalog.services import compat_for

    selection = CarSelection(version.body.model.brand, version.body.model, version.body, version) if version else None
    for product, qty in data["lines"]:
        priced = price_product(product, loyalty.percent, loyalty.rule)
        compat = compat_for(product, selection) if selection else None
        OrderItem.objects.create(
            order=order, product=product, sku=product.sku, name=product.name, unit=product.get_unit_display(),
            sale_mode=product.sale_mode, lead_time=product.lead_time, qty=qty, base_price=priced.base_price,
            is_sale=priced.is_sale, discount_percent=priced.discount_percent, unit_price=priced.unit_price,
            line_total=priced.total(qty), warnings="\n".join(product.requirement_list),
            compat_status=compat["status"] if compat else OrderItem.Compat.UNKNOWN,
        )
    recalc(order)
    audit(order, "created", "Заказ создан сотрудником", actor=actor)
    if lead:
        lead.status = lead.Status.WON
        lead.save(update_fields=["status", "updated"])
        if lead.garage_car_id:  # заказанное уходит из проекта машины, в гараже оно теперь «заказано»
            ProjectItem.objects.filter(car_id=lead.garage_car_id, product__in=[p for p, _ in data["lines"]]).delete()
    return order


# --- дубликаты клиентов ----------------------------------------------------------------

def possible_duplicates(customer):
    """Кандидаты на объединение. Автоматически ничего не объединяется (FR11)."""
    cond = Q()
    if customer.phone:
        cond |= Q(phone=customer.phone)
    if customer.email:
        cond |= Q(email__iexact=customer.email)
    if not cond:
        return Customer.objects.none()
    return Customer.objects.filter(cond, merged_into__isnull=True).exclude(pk=customer.pk)


@transaction.atomic
def merge_customers(target, source, actor):
    if target.pk == source.pk:
        raise ValueError("Нельзя объединить клиента с самим собой")
    if target.merged_into_id or source.merged_into_id:
        raise ValueError("Один из клиентов уже объединён — откройте актуальную карточку")
    if source.user_id and target.user_id:
        raise ValueError("Нельзя объединить два зарегистрированных аккаунта")
    from crm.models import PartnerApplication

    for rel in ("orders", "leads", "cars", "addresses", "loyalty_entries"):
        getattr(source, rel).update(customer=target)
    # Заявка партнёра не имеет related_name: без переноса она осталась бы на «поглощённой» карточке.
    PartnerApplication.objects.filter(customer=source).update(customer=target)
    existing_keys = set(
        target.notifications.exclude(event_key="").values_list("event_key", flat=True)
    )
    if existing_keys:
        source.notifications.filter(event_key__in=existing_keys).delete()
    source.notifications.update(customer=target)
    existing_tokens = set(target.push_devices.values_list("token", flat=True))
    if existing_tokens:
        source.push_devices.filter(token__in=existing_tokens).delete()
    source.push_devices.update(customer=target)
    if source.user_id and not target.user_id:
        target.user_id, source.user_id = source.user_id, None
        source.save(update_fields=["user"])
    for field in ("phone", "email", "city_id"):
        if not getattr(target, field) and getattr(source, field):
            setattr(target, field, getattr(source, field))
    target.save()
    source.merged_into = target
    source.save(update_fields=["merged_into"])
    audit(target, "merged", f"Объединён с клиентом #{source.pk}", actor=actor, source=source.pk)


# --- импорт каталога (FR10) -----------------------------------------------------------

TEXT_FIELDS = {
    "name", "lead_time", "on_order_note", "material", "finish", "description", "supplier_article", "synonyms",
    "requirements_note", "seo_title", "seo_description",
}
INT_FIELDS = {"stock", "weight_g", "pack_places", "pack_weight_g", "pack_length_cm", "pack_width_cm", "pack_height_cm"}
BOOL_FIELDS = {"needs_painting", "needs_fasteners", "needs_adapters", "needs_coding", "needs_other_parts", "is_featured"}
COLUMNS = TEXT_FIELDS | INT_FIELDS | BOOL_FIELDS | {
    "sku", "section", "category", "manufacturer", "sale_mode", "unit", "price", "old_price", "kit_contents",
    "compat", "compat_status", "publication",
}
# Русские заголовки шаблона Excel → поля. Регистр, звёздочка и пояснение в скобках не важны.
HEADER_ALIASES = {
    "название": "name", "короткое название": "name", "раздел": "section", "категория": "category",
    "производитель": "manufacturer", "артикул поставщика": "supplier_article", "поисковые синонимы": "synonyms",
    "описание": "description", "состав поставки": "kit_contents", "материал": "material",
    "отделка / цвет": "finish", "отделка/цвет": "finish",
    "требуется окраска": "needs_painting", "нужен отдельный крепёж": "needs_fasteners",
    "нужен отдельный крепеж": "needs_fasteners", "нужны переходники": "needs_adapters",
    "требуется кодирование": "needs_coding", "требуется замена соседних деталей": "needs_other_parts",
    "обязательные доработки": "requirements_note", "режим продажи": "sale_mode", "единица продажи": "unit",
    "единица": "unit", "цена, ₽": "price", "цена": "price", "старая цена, ₽": "old_price", "старая цена": "old_price",
    "остаток": "stock", "ориентир срока под заказ": "lead_time", "срок под заказ": "lead_time",
    "порядок подтверждения": "on_order_note", "популярный (на главной)": "is_featured", "популярный": "is_featured",
    "вес детали, г": "weight_g", "мест в упаковке": "pack_places", "вес места брутто, г": "pack_weight_g",
    "длина места, см": "pack_length_cm", "ширина места, см": "pack_width_cm", "высота места, см": "pack_height_cm",
    "seo title": "seo_title", "seo description": "seo_description",
    "совместимость": "compat", "коды кузовов": "compat", "статус совместимости": "compat_status",
    "публикация": "publication",
}
SECTION_ALIASES = {"запчасти": Section.PARTS, "parts": Section.PARTS, "боди кит": Section.BODYKIT, "bodykit": Section.BODYKIT}
MODE_ALIASES = {"в наличии": SaleMode.IN_STOCK, "in_stock": SaleMode.IN_STOCK,
                "под заказ": SaleMode.ON_ORDER, "on_order": SaleMode.ON_ORDER}
UNIT_ALIASES = {"шт": Unit.PIECE, "штука": Unit.PIECE, "piece": Unit.PIECE, "пара": Unit.PAIR, "pair": Unit.PAIR,
                "комплект": Unit.KIT, "kit": Unit.KIT}
BOOL_ALIASES = {"да": True, "yes": True, "true": True, "1": True, "+": True,
                "нет": False, "no": False, "false": False, "0": False, "-": False}
COMPAT_STATUS_ALIASES = {
    "подтверждена": CompatStatus.CONFIRMED, "подтверждена по каталогу": CompatStatus.CONFIRMED,
    "подходит": CompatStatus.CONFIRMED, "confirmed": CompatStatus.CONFIRMED,
    "требует проверки": CompatStatus.NEEDS_CHECK, "needs_check": CompatStatus.NEEDS_CHECK,
}


def header_key(header):
    """Заголовок колонки → поле импорта; неизвестный заголовок возвращается как есть."""
    text = " ".join(str(header or "").replace("*", " ").split()).lower()
    if text in COLUMNS:
        return text
    if text in HEADER_ALIASES:
        return HEADER_ALIASES[text]
    short = text.split(" (")[0].strip()  # «Совместимость (коды через ;)» → «совместимость»
    return HEADER_ALIASES.get(short, text)


def decode_upload(upload):
    raw = upload.read()
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("Не удалось определить кодировку файла")


def _cell_text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))  # Excel хранит 7700 как 7700.0
    return str(value)


def read_xlsx(upload):
    """Лист «Товары» (или первый лист) → (заголовки, строки). Пустые строки пропускаются."""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(upload, read_only=True, data_only=True)
    except Exception as exc:  # openpyxl поднимает разные типы — для пользователя причина одна
        raise ValueError("Не удалось открыть файл Excel — сохраните его как .xlsx") from exc
    ws = wb["Товары"] if "Товары" in wb.sheetnames else wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    headers = [_cell_text(h).strip() for h in next(rows, ())]
    data = []
    for values in rows:
        cells = [_cell_text(v) for v in values]
        if any(c.strip() for c in cells):
            data.append(dict(zip(headers, cells)))
    wb.close()
    return headers, data


def parse_upload(upload, empty_mode="ignore"):
    if upload.name.lower().endswith((".xlsx", ".xlsm")):
        headers, data = read_xlsx(upload)
        return parse_rows(headers, data, empty_mode)
    return parse_csv(decode_upload(upload), empty_mode)


def parse_csv(text, empty_mode="ignore"):
    sample = text[:2000]
    delimiter = ";" if sample.count(";") >= sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError("Пустой файл")
    return parse_rows(reader.fieldnames, reader, empty_mode)


def parse_rows(fieldnames, records, empty_mode="ignore"):
    """Предварительный разбор без записи в базу. Возвращает строки с действиями и ошибками."""
    if not [h for h in fieldnames if h and str(h).strip()]:
        raise ValueError("Пустой файл")
    keys = {h: header_key(h) for h in fieldnames if h and str(h).strip()}
    unknown = [h for h, k in keys.items() if k not in COLUMNS]
    if "sku" not in keys.values():
        raise ValueError("Нет обязательной колонки SKU")
    rows, seen = [], set()
    for line_no, raw in enumerate(records, start=2):
        row = {keys[h]: (v or "").strip() for h, v in raw.items() if h in keys}
        result = {"line": line_no, "sku": row.get("sku", ""), "errors": [], "warnings": [], "changes": {}, "action": ""}
        sku = row.get("sku")
        if not sku:
            result["errors"].append("пустой SKU")
            rows.append(result)
            continue
        if sku in seen:
            result["errors"].append("SKU повторяется в файле")
            rows.append(result)
            continue
        seen.add(sku)
        product = Product.objects.filter(sku=sku).first()
        result["action"] = "update" if product else "create"
        changes = result["changes"]
        for key, value in row.items():
            if key not in COLUMNS or key == "sku":
                continue
            if value == "" and empty_mode == "ignore":
                continue  # колонка есть, но пустая — значение карточки не трогаем
            try:
                changes[key] = _convert(key, value, result)
            except ValueError as exc:
                result["errors"].append(f"{key}: {exc}")
        if not product:
            for required in ("name", "category"):
                if not changes.get(required):
                    result["errors"].append(f"для нового товара нужна колонка {required}")
        section = changes.get("section") or (product.section if product else Section.PARTS)
        mode = changes.get("sale_mode") or (product.sale_mode if product else SaleMode.IN_STOCK)
        if section == Section.BODYKIT and mode != SaleMode.ON_ORDER:
            result["errors"].append("боди кит может быть только «Под заказ»")
        category = changes.get("category")
        if category and Category.objects.filter(slug=category).exclude(section=section).exists():
            result["errors"].append("категория относится к другому разделу")
        old, new = changes.get("old_price"), changes.get("price")
        if old and new and old <= new:
            result["errors"].append("старая цена должна быть больше цены")
        rows.append(result)
    return {"rows": rows, "unknown_columns": unknown, "empty_mode": empty_mode}


def _convert(key, value, result):
    if key == "section":
        if value.lower() not in SECTION_ALIASES:
            raise ValueError("неизвестный раздел")
        return SECTION_ALIASES[value.lower()]
    if key == "sale_mode":
        if value.lower() not in MODE_ALIASES:
            raise ValueError("режим продажи — только «В наличии» или «Под заказ»")
        return MODE_ALIASES[value.lower()]
    if key == "unit":
        if value.lower() not in UNIT_ALIASES:
            raise ValueError("единица — шт, пара или комплект")
        return UNIT_ALIASES[value.lower()]
    if key in ("price", "old_price"):
        if value == "":
            return None
        try:
            kop = rub_to_kop(value.replace(" ", "").replace("\xa0", "").replace(",", "."))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("неверная сумма") from exc
        if kop is not None and kop < 0:
            raise ValueError("отрицательная сумма")
        return kop
    if key in INT_FIELDS:
        if value == "":
            return {"stock": 0, "pack_places": 1}.get(key)
        if not value.isdigit():
            raise ValueError("нужно целое неотрицательное число")
        return int(value)
    if key in BOOL_FIELDS:
        if value == "":
            return False
        if value.lower() not in BOOL_ALIASES:
            raise ValueError("нужно «да» или «нет»")
        return BOOL_ALIASES[value.lower()]
    if key == "category":
        if value == "":
            raise ValueError("категорию нельзя очистить")
        category = Category.objects.filter(Q(slug=value) | Q(name__iexact=value)).first()
        if category is None:
            raise ValueError(f"категория «{value}» не найдена")
        return category.slug
    if key == "compat":
        codes = [c.strip() for c in re.split(r"[;,\n]", value) if c.strip()]
        found = set(BodyVersion.objects.filter(code__in=codes).values_list("code", flat=True))
        missing = [c for c in codes if c not in found]
        if missing:
            raise ValueError("не найдены версии кузова: " + ", ".join(missing))
        return codes
    if key == "compat_status":
        if value == "":
            return None
        if value.lower() not in COMPAT_STATUS_ALIASES:
            raise ValueError("статус совместимости — «Подтверждена» или «Требует проверки»")
        return COMPAT_STATUS_ALIASES[value.lower()]
    if key == "publication":
        mapping = {"опубликован": "published", "published": "published", "черновик": "draft", "draft": "draft",
                   "скрыт": "hidden", "hidden": "hidden"}
        if value.lower() not in mapping:
            raise ValueError("публикация — опубликован, черновик или скрыт")
        return mapping[value.lower()]
    if key == "kit_contents":
        return "\n".join(p.strip() for p in re.split(r"[|\n]", value) if p.strip())
    if key in TEXT_FIELDS:
        limit = Product._meta.get_field(key).max_length
        if limit and len(value) > limit:
            raise ValueError(f"длиннее {limit} символов ({len(value)})")
    return value


def apply_import(parsed, actor):
    """Применяет только строки без ошибок. Повтор того же файла не создаёт дубликатов SKU."""
    report = {"created": 0, "updated": 0, "rejected": 0, "rows": []}
    for row in parsed["rows"]:
        if row["errors"]:
            report["rejected"] += 1
            report["rows"].append({**row, "result": "отклонена"})
            continue
        with transaction.atomic():
            product = Product.objects.select_for_update().filter(sku=row["sku"]).first()
            before = snapshot(product) if product else None
            creating = product is None
            if creating:
                product = Product(sku=row["sku"])
            changes = dict(row["changes"])
            compat = changes.pop("compat", None)
            compat_status = changes.pop("compat_status", None)
            publication = changes.pop("publication", None)
            if "category" in changes:
                product.category = Category.objects.get(slug=changes.pop("category"))
            if "manufacturer" in changes:
                name = changes.pop("manufacturer")
                product.manufacturer = Manufacturer.objects.get_or_create(name=name)[0] if name else None
            for key, value in changes.items():
                if key in TEXT_FIELDS and value is None:
                    value = ""
                setattr(product, key, value)
            if creating:
                product.slug = _unique_slug(product.name, product.sku)
                product.publication = Publication.DRAFT
            product.save()
            if compat is not None:
                for code in compat:
                    version = BodyVersion.objects.get(code=code)
                    link, created = Compatibility.objects.get_or_create(
                        product=product, version=version,
                        defaults={"source": "импорт", "checked_by": actor, "checked_at": timezone.now(),
                                  "status": compat_status or CompatStatus.CONFIRMED},
                    )
                    if not created and compat_status and link.status != compat_status:
                        link.status, link.checked_by, link.checked_at = compat_status, actor, timezone.now()
                        link.save(update_fields=["status", "checked_by", "checked_at"])
            result = "создана" if creating else "обновлена"
            # Опубликованный товар, который после импорта перестал проходить проверку (нулевой остаток,
            # исчезла привязка к кузову и т.п.), нельзя оставлять на витрине — прячем так же, как в карточке.
            was_published = product.publication == Publication.PUBLISHED
            if publication:
                product.publication = publication
            if product.publication == Publication.PUBLISHED:
                errors = product.publish_errors()
                if errors:
                    product.publication = Publication.HIDDEN if was_published else Publication.DRAFT
                    prefix = "скрыт с публикации" if was_published else "не опубликован"
                    row["warnings"].append(f"{prefix}: " + "; ".join(errors))
                else:
                    product.published_at = product.published_at or timezone.now()
            product.save()
            emit_product_events(product, before)
            report["created" if creating else "updated"] += 1
            report["rows"].append({**row, "result": result})
    AuditLog.objects.create(
        actor=actor, object_type="import", object_id="-", action="import",
        message=f"Импорт: создано {report['created']}, обновлено {report['updated']}, отклонено {report['rejected']}",
    )
    return report


def _unique_slug(name, sku):
    base = make_slug(f"{name}-{sku}") or "product"
    slug, n = base[:170], 2
    while Product.objects.filter(slug=slug).exists():
        slug = f"{base[:165]}-{n}"
        n += 1
    return slug

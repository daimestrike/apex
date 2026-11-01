import csv
import io
from decimal import InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from catalog.models import (
    Category, Compatibility, Manufacturer, Product, Publication, SaleMode, Section, Unit,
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
    if source.user_id and target.user_id:
        raise ValueError("Нельзя объединить два зарегистрированных аккаунта")
    for rel in ("orders", "leads", "cars", "addresses", "loyalty_entries", "notifications"):
        getattr(source, rel).update(customer=target)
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

COLUMNS = {
    "sku", "name", "section", "category", "manufacturer", "sale_mode", "unit", "price", "old_price", "stock",
    "lead_time", "material", "finish", "description", "kit_contents", "supplier_article", "synonyms",
    "pack_weight_g", "pack_length_cm", "compat", "publication",
}
SECTION_ALIASES = {"запчасти": Section.PARTS, "parts": Section.PARTS, "боди кит": Section.BODYKIT, "bodykit": Section.BODYKIT}
MODE_ALIASES = {"в наличии": SaleMode.IN_STOCK, "in_stock": SaleMode.IN_STOCK,
                "под заказ": SaleMode.ON_ORDER, "on_order": SaleMode.ON_ORDER}
UNIT_ALIASES = {"шт": Unit.PIECE, "штука": Unit.PIECE, "piece": Unit.PIECE, "пара": Unit.PAIR, "pair": Unit.PAIR,
                "комплект": Unit.KIT, "kit": Unit.KIT}
INT_FIELDS = {"stock", "pack_weight_g", "pack_length_cm"}
TEXT_FIELDS = {"name", "lead_time", "material", "finish", "description", "supplier_article", "synonyms"}


def decode_upload(upload):
    raw = upload.read()
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("Не удалось определить кодировку файла")


def parse_csv(text, empty_mode="ignore"):
    """Предварительный разбор без записи в базу. Возвращает строки с действиями и ошибками."""
    sample = text[:2000]
    delimiter = ";" if sample.count(";") >= sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError("Пустой файл")
    headers = [h.strip().lower() for h in reader.fieldnames]
    unknown = [h for h in headers if h not in COLUMNS]
    if "sku" not in headers:
        raise ValueError("Нет обязательной колонки sku")
    rows, seen = [], set()
    for line_no, raw in enumerate(reader, start=2):
        row = {k.strip().lower(): (v or "").strip() for k, v in raw.items() if k}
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
            kop = rub_to_kop(value)
        except (InvalidOperation, ValueError):
            raise ValueError("неверная сумма")
        if kop is not None and kop < 0:
            raise ValueError("отрицательная сумма")
        return kop
    if key in INT_FIELDS:
        if value == "":
            return 0 if key == "stock" else None
        if not value.isdigit():
            raise ValueError("нужно целое неотрицательное число")
        return int(value)
    if key == "category":
        if value == "":
            raise ValueError("категорию нельзя очистить")
        if not Category.objects.filter(slug=value).exists():
            raise ValueError(f"категория «{value}» не найдена")
        return value
    if key == "compat":
        codes = [c.strip() for c in value.split(";") if c.strip()]
        found = set(BodyVersion.objects.filter(code__in=codes).values_list("code", flat=True))
        missing = [c for c in codes if c not in found]
        if missing:
            raise ValueError("не найдены версии кузова: " + ", ".join(missing))
        return codes
    if key == "publication":
        mapping = {"опубликован": "published", "published": "published", "черновик": "draft", "draft": "draft",
                   "скрыт": "hidden", "hidden": "hidden"}
        if value.lower() not in mapping:
            raise ValueError("публикация — опубликован, черновик или скрыт")
        return mapping[value.lower()]
    if key == "kit_contents":
        return "\n".join(p.strip() for p in value.split("|") if p.strip())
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
                    Compatibility.objects.get_or_create(
                        product=product, version=version,
                        defaults={"source": "импорт", "checked_by": actor, "checked_at": timezone.now()},
                    )
            result = "создана" if creating else "обновлена"
            if publication:
                if publication == Publication.PUBLISHED:
                    errors = product.publish_errors()
                    if errors:
                        row["warnings"].append("не опубликован: " + "; ".join(errors))
                    else:
                        product.publication = Publication.PUBLISHED
                        product.published_at = product.published_at or timezone.now()
                else:
                    product.publication = publication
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

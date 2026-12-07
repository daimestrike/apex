"""Сериализация моделей APEX в JSON для iOS-приложения."""
from api.models import GarageTuningPreset
from cars.models import selectable_versions
from catalog.models import Publication
from catalog.services import COMPAT_LABELS
from core.services import format_rub


def abs_url(request, file_field):
    if not file_field:
        return None
    try:
        url = file_field.url
    except ValueError:
        return None
    return request.build_absolute_uri(url) if request else url


def body_archetype(version) -> str:
    """Определяет 3D-силуэт кузова для SceneKit-модели в NFS-гараже: sedan / coupe / suv / shooting_brake."""
    model_name = (version.body.model.name or "").lower()
    code = (version.body.code or "").lower()
    if any(k in model_name for k in ("x5", "x6", "x7", "glc", "gle", "gls", "cayenne", "macan", "l7", "l9", "tank", "range", "defender", "q7", "q8", "tiguan", "touareg")):
        return "suv"
    if any(k in model_name for k in ("001", "panamera", "taycan", "shooting", "avant", "touring")):
        return "shooting_brake"
    if any(k in model_name for k in ("coupe", "cla", "cls", "cle", "911", "gt", "m4", "m8", "challenger", "mustang")) or any(k in code for k in ("c238", "c236", "c117", "c118", "c218", "c257", "c204", "c205")):
        return "coupe"
    return "sedan"


def serialize_tuning_preset(car):
    preset, _ = GarageTuningPreset.objects.get_or_create(car=car)
    return {
        "paint_hex": preset.paint_hex,
        "finish": preset.finish,
        "rim_style": preset.rim_style,
        "rim_color_hex": preset.rim_color_hex,
        "caliper_color_hex": preset.caliper_color_hex,
        "underglow_enabled": preset.underglow_enabled,
        "underglow_hex": preset.underglow_hex,
        "stance_drop": preset.stance_drop,
        "camber_deg": preset.camber_deg,
        "spoiler_style": preset.spoiler_style,
        "bodykit_style": preset.bodykit_style,
        "carbon_hood": preset.carbon_hood,
        "tint_level": preset.tint_level,
        "headlight_hex": preset.headlight_hex,
        "music_station": preset.music_station,
    }


def serialize_version(request, version):
    if version is None:
        return None
    photo_url = abs_url(request, version.photo) or abs_url(request, version.image)
    return {
        "id": version.pk,
        "code": version.code,
        "brand_id": version.body.model.brand_id,
        "brand_name": version.body.model.brand.name,
        "brand_slug": version.body.model.brand.slug,
        "model_id": version.body.model_id,
        "model_name": version.body.model.name,
        "body_id": version.body_id,
        "body_code": version.body.code,
        "body_title": version.body.title,
        "restyling": version.restyling,
        "restyling_label": version.get_restyling_display(),
        "years": version.years,
        "short_name": version.short_name,
        "full_name": version.full_name,
        "archetype": body_archetype(version),
        "photo_url": photo_url,
        "image_url": abs_url(request, version.image),
        "photo_credit": version.photo_credit or "",
        "photo_spots": version.photo_spots or {},
    }


def serialize_garage_car(request, car):
    photo_url = abs_url(request, car.photo) or abs_url(request, car.version.photo) or abs_url(request, car.version.image)
    mileage = car.log.exclude(mileage=None).values_list("mileage", flat=True).first()
    return {
        "id": car.pk,
        "title": car.title,
        "name": car.name,
        "year": car.year,
        "vin": car.vin,
        "is_primary": car.is_primary,
        "notify": car.notify,
        "photo_url": photo_url,
        "has_custom_photo": bool(car.photo),
        "mileage": mileage,
        "version": serialize_version(request, car.version),
        "tuning_preset": serialize_tuning_preset(car),
    }


def serialize_category(cat, count=None):
    data = {
        "id": cat.pk,
        "section": cat.section,
        "slot": cat.slot or "",
        "name": cat.name,
        "slug": cat.slug,
        "description": cat.description or "",
    }
    if count is not None:
        data["count"] = count
    return data


def serialize_product(request, product, compat=None, in_project=False, ordered=False, detailed=False):
    current = product.current_price()
    old = product.display_old_price()
    cover = product.cover
    compat_status = compat["status"] if compat else None
    compat_link = compat.get("link") if compat else None

    data = {
        "id": product.pk,
        "name": product.name,
        "slug": product.slug,
        "sku": product.sku,
        "section": product.section,
        "section_label": product.get_section_display(),
        "category": serialize_category(product.category) if product.category_id else None,
        "manufacturer": product.manufacturer.name if product.manufacturer_id else None,
        "slot": product.category.slot if product.category_id else "",
        "unit": product.unit,
        "unit_label": product.get_unit_display(),
        "sale_mode": product.sale_mode,
        "sale_mode_label": product.get_sale_mode_display(),
        "is_on_order": product.is_on_order,
        "price": current,
        "price_formatted": format_rub(current) if current is not None else "По запросу",
        "old_price": old,
        "old_price_formatted": format_rub(old) if old is not None else None,
        "is_sale": bool(old and current and old > current),
        "available_qty": product.available_qty,
        "lead_time": product.lead_time or "",
        "material": product.material or "",
        "finish": product.finish or "",
        "cover_url": abs_url(request, cover.image) if cover else None,
        "requirements": product.requirement_list,
        "compat_status": compat_status,
        "compat_label": COMPAT_LABELS.get(compat_status, "") if compat_status else "",
        "compat_restrictions": compat_link.restrictions if compat_link else "",
        "compat_required_mods": compat_link.required_mods if compat_link else "",
        "in_project": bool(in_project),
        "ordered": bool(ordered),
    }

    if detailed:
        data.update({
            "description": product.description or "",
            "kit_lines": product.kit_lines,
            "on_order_note": product.on_order_note or "",
            "weight_g": product.weight_g,
            "images": [
                {"id": img.pk, "url": abs_url(request, img.image), "alt": img.alt, "caption": img.caption}
                for img in product.images.all()
            ],
            "dependencies": [
                {
                    "id": dep.pk,
                    "kind": dep.kind,
                    "kind_label": dep.get_kind_display(),
                    "reason": dep.reason,
                    "qty": dep.qty,
                    "product": serialize_product(request, dep.depends_on),
                }
                for dep in product.dependencies.filter(depends_on__publication=Publication.PUBLISHED).select_related("depends_on__category", "depends_on__manufacturer").prefetch_related("depends_on__images")
            ],
            "compatible_versions": [
                serialize_version(request, c.version)
                for c in product.compatibility.select_related("version__body__model__brand").filter(status__in=["confirmed", "needs_check"], version__in=selectable_versions())[:12]
            ],
        })
    return data


def serialize_city(city):
    if city is None:
        return None
    return {"id": city.pk, "name": city.name, "region": city.region}


def serialize_customer(customer, loyalty=None):
    if customer is None:
        return None
    data = {
        "id": customer.pk,
        "name": customer.name,
        "phone": customer.phone,
        "email": customer.email,
        "email_confirmed": customer.email_confirmed,
        "city": serialize_city(customer.city),
        "is_partner": customer.is_partner,
        "notify_new": customer.notify_new,
        "notify_stock": customer.notify_stock,
        "notify_sale": customer.notify_sale,
        "addresses": [
            {
                "id": a.pk,
                "city": serialize_city(a.city),
                "address": a.address,
                "recipient": a.recipient,
                "phone": a.phone,
                "is_default": a.is_default,
            }
            for a in customer.addresses.select_related("city").all()
        ],
    }
    if loyalty is not None:
        data["loyalty"] = {
            "is_program_active": loyalty.is_program_active,
            "turnover": loyalty.turnover,
            "turnover_formatted": format_rub(loyalty.turnover),
            "threshold": loyalty.rule.threshold,
            "threshold_formatted": format_rub(loyalty.rule.threshold),
            "remaining": loyalty.remaining,
            "remaining_formatted": format_rub(loyalty.remaining),
            "percent": float(loyalty.percent),
            "progress": loyalty.progress,
            "reached": loyalty.reached,
        }
    return data


def serialize_order(request, order, detailed=False):
    data = {
        "id": order.pk,
        "number": order.number,
        "status": order.status,
        "status_label": order.get_status_display(),
        "payment_status": order.payment_status,
        "payment_status_label": order.get_payment_status_display(),
        "delivery_status": order.delivery_status,
        "delivery_status_label": order.get_delivery_status_display(),
        "delivery_method": order.delivery_method,
        "delivery_method_label": order.get_delivery_method_display(),
        "car_label": order.car_label,
        "city_name": order.city_name,
        "address": order.address,
        "items_subtotal": order.items_subtotal,
        "discount_total": order.discount_total,
        "items_total": order.items_total,
        "items_total_formatted": format_rub(order.items_total),
        "delivery_cost": order.delivery_cost,
        "delivery_cost_formatted": format_rub(order.delivery_cost) if order.delivery_cost is not None else "Рассчитает менеджер",
        "payable_amount": order.payable_amount,
        "payable_amount_formatted": format_rub(order.payable_amount),
        "paid_amount": order.paid_amount,
        "can_pay": order.can_pay,
        "offer_expired": order.offer_expired,
        "created": order.created.isoformat(),
        "items_count": sum(i.qty for i in order.items.all()),
    }
    if detailed:
        data["comment"] = order.comment
        data["delivery_carrier"] = order.delivery_carrier
        data["delivery_note"] = order.delivery_note
        data["items"] = [
            {
                "id": item.pk,
                "product_id": item.product_id,
                "product_slug": item.product.slug if item.product_id else None,
                "sku": item.sku,
                "name": item.name,
                "qty": item.qty,
                "unit": item.unit,
                "sale_mode": item.sale_mode,
                "lead_time": item.lead_time,
                "unit_price": item.unit_price,
                "unit_price_formatted": format_rub(item.unit_price) if item.unit_price is not None else "По запросу",
                "line_total": item.line_total,
                "line_total_formatted": format_rub(item.line_total),
                "compat_status": item.compat_status,
                "compat_label": item.get_compat_status_display(),
                "warnings": item.warning_list,
                "cover_url": abs_url(request, item.product.cover.image) if item.product_id and item.product.cover else None,
            }
            for item in order.items.select_related("product").prefetch_related("product__images").all()
        ]
    return data


def serialize_lead(lead):
    return {
        "id": lead.pk,
        "kind": lead.kind,
        "kind_label": lead.get_kind_display(),
        "status": lead.status,
        "status_label": lead.get_status_display(),
        "is_closed": lead.is_closed,
        "name": lead.name,
        "phone": lead.phone,
        "car_display": lead.car_display,
        "task": lead.task,
        "desired_date": lead.desired_date,
        "sku": lead.sku,
        "product_name": lead.product.name if lead.product_id else None,
        "created": lead.created.isoformat(),
        "updated": lead.updated.isoformat(),
    }


def _notification_lead_id(n):
    """Уведомления по заявкам хранятся с event_key «lead:<id>[:этап]»."""
    if not n.event_key.startswith("lead:"):
        return None
    part = n.event_key.split(":")[1]
    return int(part) if part.isdigit() else None


def serialize_notification(n):
    lead_id = _notification_lead_id(n)
    return {
        "id": n.pk,
        "kind": "lead" if lead_id else n.kind,
        "kind_label": "Заявка" if lead_id else n.get_kind_display(),
        "lead_id": lead_id,
        "title": n.title,
        "body": n.body,
        "cars": n.cars,
        "product_id": n.product_id,
        "product_slug": n.product.slug if n.product_id else None,
        "order_number": n.order.number if n.order_id else None,
        "is_read": n.read_at is not None,
        "created": n.created.isoformat(),
    }

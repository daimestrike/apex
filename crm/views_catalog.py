"""CRM: каталог, справочник автомобилей, распродажа, импорт, доставка и настройки."""
import json
import uuid
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, ProtectedError, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from cars.models import Body, BodyVersion, Brand, CarModel, Visibility
from catalog.models import (
    Category, Compatibility, Manufacturer, Product, ProductDependency, ProductImage, Publication, SaleEntry,
    SearchSynonym, Slot,
)
from catalog.services import emit_product_events, emit_sale_event, snapshot
from core.models import AuditLog, City, DeliveryTariff, ShopSettings
from core.services import audit, format_rub, make_slug, validate_image
from crm import forms as f
from crm.permissions import require
from crm.services import apply_import, parse_upload
from customers.models import DiscountRule


def _page(request, qs, size=40):
    return Paginator(qs, size).get_page(request.GET.get("page"))


def _pk(value):
    """ID из формы: мусор превращается в None, и запись просто не находится (404, а не 500)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# --- товары ------------------------------------------------------------------------

@require("content")
def products(request):
    qs = Product.objects.select_related("category").prefetch_related("images").annotate(
        n_compat=Count("compatibility", distinct=True))
    for key in ("publication", "section", "sale_mode"):
        if request.GET.get(key):
            qs = qs.filter(**{key: request.GET[key]})
    if request.GET.get("category"):
        qs = qs.filter(category__slug=request.GET["category"])
    if request.GET.get("nocompat"):
        qs = qs.filter(is_universal=False).exclude(compatibility__status__in=Compatibility.LISTED)
    if request.GET.get("zero_stock"):
        # Свободный остаток: stock минус резерв. Иначе товар, весь остаток которого уже в заказах,
        # не попадает в список «нет в наличии» и остаётся опубликованным без доступных единиц.
        qs = qs.filter(sale_mode="in_stock", stock__lte=F("reserved"))
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(supplier_article__icontains=q))
    return render(request, "crm/products.html", {
        "page": _page(request, qs.order_by("-updated")), "publications": Publication.choices,
        "categories": Category.objects.all(),  # порядок из Meta: раздел, ручной «Порядок», название
    })


@require("content")
def product_edit(request, pk=None):
    product = get_object_or_404(Product, pk=pk) if pk else None
    before = snapshot(product) if product else None
    form = f.ProductForm(request.POST or None, instance=product)
    images_qs = product.images.all() if product else ProductImage.objects.none()
    image_formset = f.ImageMetaFormSet(request.POST or None, queryset=images_qs, prefix="img")
    compat_formset = f.CompatFormSet(request.POST or None, instance=product or Product(), prefix="compat")
    dep_form = f.DependencyAddForm(request.POST or None, prefix="dep")
    uploads = request.FILES.getlist("new_images") if request.method == "POST" else []

    if request.method == "POST":
        upload_errors = []
        for upload in uploads:
            try:
                validate_image(upload)
            except ValidationError as exc:
                upload_errors.extend(exc.messages)
        valid = form.is_valid() and image_formset.is_valid() and compat_formset.is_valid() and dep_form.is_valid()
        if valid and not upload_errors:
            with transaction.atomic():
                product = _save_product(request, form, image_formset, compat_formset, dep_form, uploads)
                action = request.POST.get("action", "save")
                _apply_publication(request, product, action)
            emit_product_events(product, before)
            if request.POST.get("action") != "publish" or product.publication == Publication.PUBLISHED:
                messages.success(request, "Карточка сохранена")
            return redirect("crm:product_edit", pk=product.pk)
        for err in upload_errors:
            messages.error(request, err)
        if not valid:
            messages.error(request, "Проверьте поля формы")

    return render(request, "crm/product_edit.html", {
        "product": product,
        "form": form,
        "image_formset": image_formset,
        "compat_formset": compat_formset,
        "dep_form": dep_form,
        "dependencies": product.dependencies.select_related("depends_on") if product else [],
        "publish_errors": product.publish_errors() if product else [],
        "log": AuditLog.objects.filter(object_type="product", object_id=str(product.pk))[:20] if product else [],
    })


def _save_product(request, form, image_formset, compat_formset, dep_form, uploads):
    product = form.save(commit=False)
    if not product.slug:
        product.slug = make_slug(f"{product.name}-{product.sku}")
    product.save()
    # Изображения: подписи, порядок, удаление, выбор обложки и новые файлы.
    for img_form in image_formset.forms:
        if not img_form.instance.pk:
            continue
        if img_form.cleaned_data.get("delete"):
            img_form.instance.image.delete(save=False)
            img_form.instance.delete()
        else:
            img_form.save()
    start = (product.images.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    for i, upload in enumerate(uploads):
        ProductImage.objects.create(product=product, image=upload, alt=product.name, position=start + i)
    cover_id = request.POST.get("cover", "")
    if cover_id and cover_id.isdigit():
        product.images.update(is_cover=False)
        product.images.filter(pk=cover_id).update(is_cover=True)
    if not product.images.filter(is_cover=True).exists():
        first = product.images.order_by("position", "id").first()
        if first:
            first.is_cover = True
            first.save(update_fields=["is_cover"])
    # Совместимость: автор и дата фиксируются на каждой изменённой записи.
    compat_formset.instance = product
    for cf in compat_formset.forms:
        if not cf.has_changed():
            continue
        if cf.cleaned_data.get("DELETE"):
            if cf.instance.pk:
                audit(product, "compat_delete", str(cf.instance.version), actor=request.user)
                cf.instance.delete()
            continue
        if not cf.cleaned_data.get("version"):
            continue
        link = cf.save(commit=False)
        link.product = product
        link.checked_by = request.user
        link.checked_at = timezone.now()
        link.save()
        audit(product, "compat", f"{link.version}: {link.get_status_display()}", actor=request.user)
    # Зависимости товара.
    dep = dep_form.cleaned_data
    if dep.get("sku"):
        target = Product.objects.filter(sku=dep["sku"].strip()).exclude(pk=product.pk).first()
        if target:
            ProductDependency.objects.update_or_create(
                product=product, depends_on=target,
                defaults={"kind": dep.get("kind") or "recommended", "reason": dep.get("reason", ""),
                          "qty": dep.get("qty") or 1},
            )
        else:
            messages.error(request, f"Связанный товар {dep['sku']} не найден")
    for dep_id in request.POST.getlist("dep_delete"):
        if dep_id.isdigit():
            product.dependencies.filter(pk=dep_id).delete()
    audit(product, "saved", "Карточка сохранена", actor=request.user)
    return product


def _apply_publication(request, product, action):
    if action == "publish":
        errors = product.publish_errors()
        if errors:
            messages.error(request, "Нельзя опубликовать: " + "; ".join(errors))
            return
        product.publication = Publication.PUBLISHED
        product.published_at = product.published_at or timezone.now()
        product.save(update_fields=["publication", "published_at"])
        audit(product, "published", "Опубликован", actor=request.user)
        messages.success(request, "Товар опубликован")
    elif action in ("hide", "archive", "draft"):
        product.publication = {"hide": Publication.HIDDEN, "archive": Publication.ARCHIVED,
                               "draft": Publication.DRAFT}[action]
        product.save(update_fields=["publication"])
        audit(product, "publication", product.get_publication_display(), actor=request.user)
    elif product.publication == Publication.PUBLISHED:
        # Опубликованный товар, ставший неполным, снимается с публикации, а не продаётся с ошибками.
        errors = product.publish_errors()
        if errors:
            product.publication = Publication.HIDDEN
            product.save(update_fields=["publication"])
            messages.warning(request, "Товар скрыт, пока не исправлено: " + "; ".join(errors))


# --- справочник автомобилей ----------------------------------------------------------

@require("content")
def cars_index(request):
    brands = Brand.objects.annotate(n_models=Count("models", distinct=True))
    form = f.BrandForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        brand = form.save()
        audit(brand, "created", brand.name, actor=request.user)
        return redirect("crm:car_brand", pk=brand.pk)
    return render(request, "crm/cars_index.html", {"brands": brands, "form": form})


def _status_or_delete(request, obj, parent_url):
    """Общие действия над записью справочника: смена статуса и удаление с защитой связей."""
    action = request.POST.get("node_action")
    if action in Visibility.values:
        obj.status = action
        obj.save(update_fields=["status"])
        audit(obj, "status", f"{obj}: {obj.get_status_display()}", actor=request.user)
        messages.success(request, f"{obj}: {obj.get_status_display().lower()}")
        return True, None
    if action == "delete":
        name = str(obj)
        try:
            with transaction.atomic():
                obj.delete()
        except ProtectedError:
            messages.error(request, f"«{name}» используется товарами, гаражами, заказами или дочерними записями — "
                                    "удалить нельзя. Переведите запись в архив.")
            return True, None
        audit(request.user, "car_delete", name, actor=request.user)
        messages.success(request, f"«{name}» удалена")
        return True, redirect(parent_url)
    return False, None


@require("content")
def car_brand(request, pk):
    brand = get_object_or_404(Brand, pk=pk)
    form = f.BrandForm(instance=brand, prefix="brand")
    model_form = f.CarModelForm(prefix="model")
    if request.method == "POST":
        handled, response = _status_or_delete(request, brand, reverse("crm:cars"))
        if response:
            return response
        if not handled and request.POST.get("form") == "brand":
            form = f.BrandForm(request.POST, request.FILES, instance=brand, prefix="brand")
            if form.is_valid():
                form.save()
                handled = True
        elif not handled and request.POST.get("form") == "model":
            model_form = f.CarModelForm(request.POST, instance=CarModel(brand=brand), prefix="model")
            if model_form.is_valid():
                model = model_form.save()
                return redirect("crm:car_model", pk=model.pk)
        if handled:
            return redirect("crm:car_brand", pk=brand.pk)
    return render(request, "crm/car_brand.html", {
        "brand": brand, "form": form, "model_form": model_form,
        "models": brand.models.annotate(n_bodies=Count("bodies")),
    })


@require("content")
def car_model(request, pk):
    model = get_object_or_404(CarModel.objects.select_related("brand"), pk=pk)
    form = f.CarModelForm(instance=model, prefix="model")
    body_form = f.BodyForm(prefix="body")
    if request.method == "POST":
        target = request.POST.get("target")
        obj = model
        if target == "body":
            obj = get_object_or_404(Body, pk=_pk(request.POST.get("id")), model=model)
        elif target == "version":
            obj = get_object_or_404(BodyVersion, pk=_pk(request.POST.get("id")), body__model=model)
        handled, response = _status_or_delete(request, obj, reverse("crm:car_brand", args=[model.brand_id]))
        if response and obj is model:
            return response
        if not handled:
            kind = request.POST.get("form")
            if kind == "model":
                form = f.CarModelForm(request.POST, instance=model, prefix="model")
                if form.is_valid():
                    form.save()
                    handled = True
            elif kind == "body":
                body_form = f.BodyForm(request.POST, instance=Body(model=model), prefix="body")
                if body_form.is_valid():
                    body = body_form.save()
                    messages.success(request, f"Кузов {body.code} добавлен — добавьте к нему версии (рестайлинг)")
                    handled = True
            elif kind == "version":
                body = get_object_or_404(Body, pk=_pk(request.POST.get("body")), model=model)
                version_id = _pk(request.POST.get("id"))
                instance = BodyVersion.objects.filter(pk=version_id, body=body).first() if version_id else BodyVersion(body=body)
                vform = f.BodyVersionForm(request.POST, request.FILES, instance=instance, prefix=f"v{body.pk}-{version_id or 'new'}")
                if vform.is_valid():
                    version = vform.save(commit=False)
                    version.body = body
                    if not version.code:
                        version.code = make_slug(f"{model.brand.slug}-{model.name}-{body.code}-{version.restyling}")
                    version.save()
                    audit(version, "saved", version.full_name, actor=request.user)
                    handled = True
                else:
                    for field, errs in vform.errors.items():
                        messages.error(request, f"{field}: {'; '.join(errs)}")
                    handled = True
        if handled:
            return redirect("crm:car_model", pk=model.pk)
    bodies = []
    for body in model.bodies.prefetch_related("versions"):
        versions = [(v, f.BodyVersionForm(instance=v, prefix=f"v{body.pk}-{v.pk}")) for v in body.versions.all()]
        bodies.append((body, versions, f.BodyVersionForm(prefix=f"v{body.pk}-new")))
    return render(request, "crm/car_model.html", {"model": model, "form": form, "body_form": body_form, "bodies": bodies,
                                                  "slots": Slot.choices, "slots_json": json.dumps(dict(Slot.choices), ensure_ascii=False)})


# --- распродажа -------------------------------------------------------------------

@require("content")
def sale_list(request):
    now = timezone.now()
    entries = SaleEntry.objects.select_related("product")
    return render(request, "crm/sale.html", {"entries": entries, "now": now})


@require("content")
def sale_edit(request, pk=None):
    entry = get_object_or_404(SaleEntry, pk=pk) if pk else None
    form = f.SaleEntryForm(request.POST or None, instance=entry,
                           initial={"product_sku": request.GET.get("sku", "")} if not entry else None)
    if request.method == "POST":
        if entry and request.POST.get("delete"):
            entry.delete()
            messages.success(request, "Позиция убрана из распродажи. Карточка товара сохранена.")
            return redirect("crm:sale")
        if form.is_valid():
            entry = form.save()
            audit(entry.product, "sale", f"Распродажа: {entry.sale_price / 100:.2f} ₽", actor=request.user)
            emit_sale_event(entry)
            return redirect("crm:sale")
    return render(request, "crm/form.html", {"form": form, "title": "Позиция распродажи", "delete": bool(entry)})


# --- импорт -----------------------------------------------------------------------

IMPORT_DIR = Path(settings.MEDIA_ROOT) / "imports"


@require("content")
def import_view(request):
    form = f.ImportForm(request.POST or None, request.FILES or None)
    preview = report = None
    token = request.POST.get("token")
    if request.method == "POST" and request.POST.get("apply") and token:
        path = IMPORT_DIR / f"{Path(token).name}.json"
        if not path.exists():
            messages.error(request, "Предпросмотр устарел — загрузите файл ещё раз")
            return redirect("crm:import")
        parsed = json.loads(path.read_text())
        report = apply_import(parsed, request.user)
        path.unlink()
        form = f.ImportForm()
    elif request.method == "POST" and form.is_valid():
        try:
            parsed = parse_upload(form.cleaned_data["file"], form.cleaned_data["empty_mode"])
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            IMPORT_DIR.mkdir(parents=True, exist_ok=True)
            token = uuid.uuid4().hex
            (IMPORT_DIR / f"{token}.json").write_text(json.dumps(parsed, ensure_ascii=False))
            preview = parsed
            preview["token"] = token
            preview["ok"] = sum(1 for r in parsed["rows"] if not r["errors"])
            preview["bad"] = len(parsed["rows"]) - preview["ok"]
    return render(request, "crm/import.html", {"form": form, "preview": preview, "report": report})


# --- простые справочники ------------------------------------------------------------

SIMPLE = {
    "categories": {"model": Category, "form": f.CategoryForm, "title": "Категории",
                   "columns": [("name", "Название"), ("get_section_display", "Раздел"), ("get_slot_display", "Зона в гараже"),
                               ("slug", "URL"), ("is_active", "Активна")]},
    "manufacturers": {"model": Manufacturer, "form": f.ManufacturerForm, "title": "Производители",
                      "columns": [("name", "Название"), ("country", "Страна")]},
    "synonyms": {"model": SearchSynonym, "form": f.SynonymForm, "title": "Синонимы поиска",
                 "columns": [("term", "Запрос"), ("replacement", "Искать как")]},
    "cities": {"model": City, "form": f.CityForm, "title": "Города", "role": "admin",
               "columns": [("name", "Город"), ("region", "Регион"), ("is_active", "Показывать")]},
    "tariffs": {"model": DeliveryTariff, "form": f.TariffForm, "title": "Тарифы доставки", "role": "admin",
                "columns": [("city", "Город"), ("get_method_display", "Способ"), ("cost_display", "База"),
                            ("is_final", "Окончательный"), ("get_payer_display", "Кому платит")]},
}


def _value(obj, attr):
    if attr == "cost_display":
        return format_rub(obj.base_cost) if obj.base_cost is not None else "Рассчитает менеджер"
    value = getattr(obj, attr)
    return value() if callable(value) else value


def simple_list(request, kind):
    cfg = SIMPLE.get(kind)
    if cfg is None:
        raise Http404

    @require(cfg.get("role", "content"))
    def view(request):
        rows = [(obj, [_value(obj, a) for a, _ in cfg["columns"]]) for obj in cfg["model"].objects.all()]
        return render(request, "crm/simple_list.html", {"cfg": cfg, "kind": kind, "rows": rows})

    return view(request)


def simple_edit(request, kind, pk=None):
    cfg = SIMPLE.get(kind)
    if cfg is None:
        raise Http404

    @require(cfg.get("role", "content"))
    def view(request):
        obj = get_object_or_404(cfg["model"], pk=pk) if pk else None
        form = cfg["form"](request.POST or None, instance=obj)
        if request.method == "POST":
            if obj and request.POST.get("delete"):
                try:
                    obj.delete()
                except ProtectedError:
                    messages.error(request, "Запись используется — удалить нельзя, отключите её")
                    return redirect("crm:simple_edit", kind=kind, pk=obj.pk)
                return redirect("crm:simple", kind=kind)
            if form.is_valid():
                saved = form.save()
                audit(saved, "saved", str(saved), actor=request.user)
                return redirect("crm:simple", kind=kind)
        return render(request, "crm/form.html", {"form": form, "title": cfg["title"], "delete": bool(obj),
                                                 "back": reverse("crm:simple", args=[kind])})

    return view(request)


# --- настройки ---------------------------------------------------------------------

@require("admin")
def shop_settings(request):
    obj = ShopSettings.get()
    form = f.ShopSettingsForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        audit(obj, "saved", "Настройки магазина", actor=request.user)
        messages.success(request, "Сохранено")
        return redirect("crm:settings")
    return render(request, "crm/form.html", {"form": form, "title": "Настройки магазина"})


@require("admin")
def discount_rule(request):
    rule = DiscountRule.get()
    form = f.DiscountRuleForm(request.POST or None, instance=rule)
    if request.method == "POST" and form.is_valid():
        rule = form.save(commit=False)
        rule.version += 1
        rule.save()
        form.save_m2m()
        audit(rule, "saved", f"v{rule.version}: {rule.percent}% от {rule.threshold / 100:.2f} ₽, "
                             f"{'включена' if rule.is_active else 'выключена'}", actor=request.user)
        messages.success(request, "Правило сохранено. Уже подтверждённые заказы не пересчитываются.")
        return redirect("crm:discount")
    return render(request, "crm/form.html", {
        "form": form, "title": "Накопительная скидка",
        "intro": "Скидка действует на заказы, оформленные после достижения порога. В накопление входят исполненные "
                 "и оплаченные товарные позиции после скидок, за вычетом возвратов; доставка не учитывается.",
    })

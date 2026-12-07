from decimal import Decimal

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.forms import inlineformset_factory

from cars.models import Body, BodyVersion, Brand, CarModel
from catalog.models import (
    Category, Compatibility, Manufacturer, Product, ProductImage, SaleEntry, SearchSynonym, Slot,
)
from core.models import City, DeliveryMethod, DeliveryPayer, DeliveryTariff, ShopSettings
from core.services import rub_to_kop, validate_image
from crm.models import Lead, PartnerApplication
from crm.permissions import ROLES
from customers.models import Customer, DiscountRule
from orders.forms import PhoneField
from orders.models import DeliveryStatus, PaymentTerms


class RubField(forms.DecimalField):
    """Поле в рублях; в модели хранятся копейки."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("max_digits", 14)
        kwargs.setdefault("decimal_places", 2)
        kwargs.setdefault("min_value", Decimal("0"))
        super().__init__(*args, **kwargs)

    def prepare_value(self, value):
        if isinstance(value, int):
            return Decimal(value) / 100
        return value

    def clean(self, value):
        value = super().clean(value)
        return None if value is None else rub_to_kop(value)


class DateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"

    def __init__(self, **kwargs):
        super().__init__(format="%Y-%m-%dT%H:%M", **kwargs)


def version_choices():
    versions = BodyVersion.objects.select_related("body__model__brand").order_by(
        "body__model__brand__name", "body__model__name", "body__code", "sort"
    )
    return [("", "— выберите кузов —")] + [
        (v.pk, v.full_name + ("" if v.is_published else f" [{v.get_status_display().lower()}]")) for v in versions
    ]


class ImageUploadMixin:
    image_fields = ()

    def clean(self):
        data = super().clean()
        for name in self.image_fields:
            f = data.get(name)
            if f and hasattr(f, "content_type"):
                try:
                    validate_image(f)
                except forms.ValidationError as exc:
                    self.add_error(name, exc)
        return data


# --- каталог -------------------------------------------------------------------

class ProductForm(forms.ModelForm):
    price = RubField(label="Цена, ₽", required=False, help_text="Пусто — цена по запросу (покупка недоступна)")
    old_price = RubField(label="Старая цена, ₽", required=False, help_text="Показывается, только если больше текущей")

    class Meta:
        model = Product
        fields = [
            "section", "category", "manufacturer", "name", "slug", "sku", "supplier_article", "synonyms",
            "sale_mode", "unit", "price", "old_price", "stock", "lead_time", "on_order_note",
            "description", "kit_contents", "material", "finish",
            "needs_painting", "needs_fasteners", "needs_adapters", "needs_coding", "needs_other_parts",
            "requirements_note", "is_universal", "is_featured",
            "weight_g", "pack_places", "pack_weight_g", "pack_length_cm", "pack_width_cm", "pack_height_cm",
            "seo_title", "seo_description",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 5}),
            "kit_contents": forms.Textarea(attrs={"rows": 4}),
        }

    def clean(self):
        data = super().clean()
        if data.get("section") == "bodykit" and data.get("sale_mode") != "on_order":
            self.add_error("sale_mode", "Боди кит продаётся только под заказ")
        category = data.get("category")
        if category and data.get("section") and category.section != data["section"]:
            self.add_error("category", "Категория относится к другому разделу")
        if data.get("old_price") and data.get("price") and data["old_price"] <= data["price"]:
            self.add_error("old_price", "Старая цена должна быть больше текущей")
        return data


class ImageMetaForm(forms.ModelForm):
    delete = forms.BooleanField(label="Удалить", required=False)

    class Meta:
        model = ProductImage
        fields = ["alt", "caption", "position"]
        widgets = {"position": forms.NumberInput(attrs={"style": "width:5em"})}


ImageMetaFormSet = forms.modelformset_factory(ProductImage, form=ImageMetaForm, extra=0)


class CompatForm(forms.ModelForm):
    class Meta:
        model = Compatibility
        fields = ["version", "status", "restrictions", "required_mods", "source"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["version"].choices = version_choices()


CompatFormSet = inlineformset_factory(Product, Compatibility, form=CompatForm, extra=2, can_delete=True)


class DependencyAddForm(forms.Form):
    sku = forms.CharField(label="SKU связанного товара", required=False)
    kind = forms.ChoiceField(label="Тип", choices=[("required", "Обязательно"), ("recommended", "Рекомендуется")],
                             required=False)
    reason = forms.CharField(label="Причина", required=False)
    qty = forms.IntegerField(label="Кол-во", min_value=1, initial=1, required=False)


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ["section", "name", "slug", "slot", "description", "seo_title", "seo_description", "is_active", "sort"]


class ManufacturerForm(forms.ModelForm):
    class Meta:
        model = Manufacturer
        fields = ["name", "country"]


class SynonymForm(forms.ModelForm):
    class Meta:
        model = SearchSynonym
        fields = ["term", "replacement"]

    def clean_term(self):
        return self.cleaned_data["term"].strip().lower()


class SaleEntryForm(forms.ModelForm):
    product_sku = forms.CharField(label="SKU товара")
    sale_price = RubField(label="Акционная цена, ₽")

    class Meta:
        model = SaleEntry
        fields = ["sale_price", "starts_at", "ends_at", "is_published", "position"]
        widgets = {"starts_at": DateTimeInput(), "ends_at": DateTimeInput()}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["product_sku"].initial = self.instance.product.sku

    def clean(self):
        data = super().clean()
        product = Product.objects.filter(sku=data.get("product_sku", "").strip()).first()
        if product is None:
            self.add_error("product_sku", "Товар с таким SKU не найден")
            return data
        self.instance.product = product
        price = data.get("sale_price")
        if price is not None and product.price and price >= product.price:
            self.add_error("sale_price", "Акционная цена должна быть ниже обычной")
        if data.get("ends_at") and data.get("starts_at") and data["ends_at"] <= data["starts_at"]:
            self.add_error("ends_at", "Окончание раньше начала")
        return data


# --- автомобили ------------------------------------------------------------------

class BrandForm(ImageUploadMixin, forms.ModelForm):
    image_fields = ("logo",)

    class Meta:
        model = Brand
        fields = ["name", "slug", "aliases", "logo", "status", "sort"]


class CarModelForm(forms.ModelForm):
    class Meta:
        model = CarModel
        fields = ["name", "aliases", "status", "sort"]


class BodyForm(forms.ModelForm):
    class Meta:
        model = Body
        fields = ["code", "title", "year_from", "year_to", "status", "sort"]


class BodyVersionForm(ImageUploadMixin, forms.ModelForm):
    image_fields = ("image", "photo")

    class Meta:
        model = BodyVersion
        fields = ["restyling", "code", "year_from", "year_to", "image", "image_caption", "image_source",
                  "photo", "photo_credit", "photo_url", "photo_spots", "status", "sort"]

    def clean_photo_spots(self):
        spots = self.cleaned_data.get("photo_spots") or {}
        if not isinstance(spots, dict):
            raise forms.ValidationError("Нужен объект вида {\"wheels\": [72, 78]}.")
        zones = dict(Slot.choices)
        for key, xy in spots.items():
            if key not in zones:
                raise forms.ValidationError(f"Неизвестная зона «{key}». Допустимо: {', '.join(zones)}.")
            if not (isinstance(xy, list) and len(xy) == 2 and all(isinstance(v, (int, float)) and 0 <= v <= 100 for v in xy)):
                raise forms.ValidationError(f"Для «{key}» нужны две координаты от 0 до 100.")
        return spots


# --- доставка и настройки -----------------------------------------------------------

class CityForm(forms.ModelForm):
    class Meta:
        model = City
        fields = ["name", "region", "is_active", "sort"]


class TariffForm(forms.ModelForm):
    base_cost = RubField(label="Базовая стоимость, ₽", required=False, help_text="Пусто — «Рассчитает менеджер»")

    class Meta:
        model = DeliveryTariff
        fields = ["city", "method", "carrier", "base_cost", "is_final", "payer", "max_weight_kg", "max_length_cm",
                  "note", "is_active"]


class ShopSettingsForm(forms.ModelForm):
    class Meta:
        model = ShopSettings
        exclude = []
        widgets = {f: forms.Textarea(attrs={"rows": 3}) for f in ("requisites", "about_text", "partners_text")}


class DiscountRuleForm(forms.ModelForm):
    threshold = RubField(label="Порог накоплений, ₽ (включительно)")

    class Meta:
        model = DiscountRule
        fields = ["is_active", "threshold", "percent", "combine_mode", "excluded_categories"]
        widgets = {"excluded_categories": forms.CheckboxSelectMultiple}

    def clean(self):
        data = super().clean()
        if data.get("is_active") and not data.get("percent"):
            self.add_error("percent", "Без процента программу включить нельзя")
        if data.get("percent") is not None and not (0 < data["percent"] < 100):
            self.add_error("percent", "Процент должен быть больше 0 и меньше 100")
        return data


# --- продажи -----------------------------------------------------------------------

def staff_choices():
    return get_user_model().objects.filter(is_staff=True, is_active=True).order_by("first_name", "username")


class AssignForm(forms.Form):
    manager = forms.ModelChoiceField(label="Ответственный", queryset=None, required=False)
    next_action_at = forms.DateTimeField(label="Следующее действие", required=False, widget=DateTimeInput())
    next_action_note = forms.CharField(label="Что сделать", required=False, max_length=255)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["manager"].queryset = staff_choices()


class DeliveryCostForm(forms.Form):
    delivery_cost = RubField(label="Стоимость доставки, ₽")
    delivery_payer = forms.ChoiceField(label="Кому платит клиент", choices=DeliveryPayer.choices)
    delivery_carrier = forms.CharField(label="Перевозчик", required=False)
    delivery_note = forms.CharField(label="Комментарий", required=False)


class LeadUpdateForm(forms.ModelForm):
    class Meta:
        model = Lead
        fields = ["status", "close_reason", "assignee", "next_action_at", "next_action_note"]
        widgets = {"next_action_at": DateTimeInput()}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = staff_choices()

    def clean(self):
        data = super().clean()
        if data.get("status") == Lead.Status.CLOSED and not data.get("close_reason"):
            self.add_error("close_reason", "Укажите причину закрытия")
        return data


class LeadCreateForm(forms.ModelForm):
    phone = PhoneField(label="Телефон")

    class Meta:
        model = Lead
        fields = ["kind", "name", "phone", "email", "city", "version", "car_text", "task", "sku"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["version"].choices = version_choices()


class PartnerUpdateForm(forms.ModelForm):
    class Meta:
        model = PartnerApplication
        fields = ["status", "internal_reason", "assignee"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = staff_choices()

    def clean(self):
        data = super().clean()
        if data.get("status") in ("accepted", "rejected") and not data.get("internal_reason"):
            self.add_error("internal_reason", "Укажите внутреннюю причину решения")
        return data


class ClientForm(forms.ModelForm):
    phone = PhoneField(label="Телефон", required=False)

    class Meta:
        model = Customer
        fields = ["name", "phone", "email", "city", "is_partner"]


class ManualOrderForm(forms.Form):
    name = forms.CharField(label="Имя", max_length=120)
    phone = PhoneField(label="Телефон")
    email = forms.EmailField(label="Email", required=False)
    city = forms.ModelChoiceField(label="Город", queryset=City.objects.filter(is_active=True))
    delivery_method = forms.ChoiceField(label="Способ получения", choices=DeliveryMethod.choices)
    address = forms.CharField(label="Адрес", required=False)
    version = forms.ChoiceField(label="Автомобиль", required=False)
    lines = forms.CharField(
        label="Позиции", widget=forms.Textarea(attrs={"rows": 5}),
        help_text="По одной в строке: SKU и количество через пробел, например «APX-1001 2»",
    )
    payment_terms = forms.ChoiceField(label="Условия оплаты", choices=PaymentTerms.choices)
    comment = forms.CharField(label="Комментарий", required=False, widget=forms.Textarea(attrs={"rows": 2}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["version"].choices = version_choices()

    def clean_version(self):
        pk = self.cleaned_data.get("version")
        return BodyVersion.objects.filter(pk=pk).first() if pk else None

    def clean_lines(self):
        rows = []
        for n, raw in enumerate(self.cleaned_data["lines"].splitlines(), start=1):
            parts = raw.split()
            if not parts:
                continue
            sku, qty = parts[0], parts[1] if len(parts) > 1 else "1"
            product = Product.objects.filter(sku=sku).first()
            if product is None:
                raise forms.ValidationError(f"Строка {n}: SKU {sku} не найден")
            try:
                qty_int = int(qty) if qty.isascii() else 0
            except ValueError:
                qty_int = 0
            if qty_int < 1:
                raise forms.ValidationError(f"Строка {n}: неверное количество")
            rows.append((product, qty_int))
        if not rows:
            raise forms.ValidationError("Добавьте хотя бы одну позицию")
        return rows

    def clean(self):
        data = super().clean()
        if data.get("delivery_method") == DeliveryMethod.COURIER and not data.get("address"):
            self.add_error("address", "Укажите адрес")
        return data


class DeliveryStatusForm(forms.Form):
    delivery_status = forms.ChoiceField(label="Доставка", choices=DeliveryStatus.choices)


class ImportForm(forms.Form):
    file = forms.FileField(
        label="Файл Excel или CSV",
        help_text="Excel (.xlsx) по шаблону — лист «Товары». CSV: UTF-8 или Windows-1251, разделитель «;» или «,»",
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx,.csv"}),
    )
    empty_mode = forms.ChoiceField(
        label="Пустые ячейки", initial="ignore",
        choices=[("ignore", "Не трогать значение в карточке"), ("clear", "Очищать значение")],
    )


class StaffForm(forms.Form):
    email = forms.EmailField(label="Email (логин)")
    first_name = forms.CharField(label="Имя", max_length=150)
    password = forms.CharField(label="Пароль", required=False, widget=forms.PasswordInput,
                               help_text="Для нового сотрудника обязателен; пусто — не менять")
    roles = forms.MultipleChoiceField(label="Роли", choices=[(r, r) for r in ROLES], widget=forms.CheckboxSelectMultiple)
    is_active = forms.BooleanField(label="Активен", required=False, initial=True)

    def save(self, user=None):
        data = self.cleaned_data
        User = get_user_model()
        if user is None:
            user = User(username=data["email"].lower(), is_staff=True)
        user.email = data["email"].lower()
        user.username = data["email"].lower()
        user.first_name = data["first_name"]
        user.is_active = data["is_active"]
        user.is_staff = True
        if data.get("password"):
            user.set_password(data["password"])
        user.save()
        user.groups.set([Group.objects.get_or_create(name=r)[0] for r in data["roles"]])
        return user

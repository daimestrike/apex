from django import forms

from cars.models import BodyVersion
from core.consent import consent_field
from core.models import City, DeliveryMethod
from core.services import normalize_phone


class PhoneField(forms.CharField):
    default_error_messages = {"invalid": "Укажите российский номер, например +7 900 000-00-00"}

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return value
        phone = normalize_phone(value)
        if not phone:
            raise forms.ValidationError(self.error_messages["invalid"], code="invalid")
        return phone


class CheckoutForm(forms.Form):
    name = forms.CharField(label="Имя", max_length=120)
    phone = PhoneField(label="Телефон", widget=forms.TextInput(attrs={"inputmode": "tel", "autocomplete": "tel"}))
    email = forms.EmailField(label="Email", required=False, help_text="Необязательно — для копии заказа")
    city = forms.ModelChoiceField(label="Город", queryset=City.objects.filter(is_active=True), empty_label="Выберите город")
    delivery_method = forms.ChoiceField(label="Способ получения", choices=DeliveryMethod.choices, widget=forms.RadioSelect)
    saved_address = forms.ChoiceField(label="Сохранённый адрес", required=False)
    address = forms.CharField(label="Адрес доставки", required=False, max_length=255)
    recipient = forms.CharField(label="Получатель, если другой человек", required=False, max_length=120)
    version = forms.ModelChoiceField(label="Автомобиль", queryset=BodyVersion.objects.all(), required=False,
                                     empty_label="Не указан")
    comment = forms.CharField(label="Комментарий", required=False, widget=forms.Textarea(attrs={"rows": 3}))
    accept_prices = forms.BooleanField(label="Согласен с новым итогом", required=False)
    pd_consent = consent_field()
    idempotency_key = forms.CharField(max_length=64, widget=forms.HiddenInput)

    def __init__(self, *args, methods=None, addresses=None, car_choices=None, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
        self.methods = methods or []
        self.addresses = {str(a.pk): a for a in (addresses or [])}
        self.fields["delivery_method"].choices = [(m, DeliveryMethod(m).label) for m in self.methods]
        self.fields["saved_address"].choices = [("", "Новый адрес")] + [
            (k, str(a)) for k, a in self.addresses.items()
        ]
        if car_choices is not None:
            self.fields["version"].queryset = BodyVersion.objects.filter(pk__in=[v.pk for v in car_choices])

    def clean(self):
        data = super().clean()
        method = data.get("delivery_method")
        saved = self.addresses.get(data.get("saved_address") or "")
        if saved and method == DeliveryMethod.COURIER:
            data["address"] = saved.address
            data["recipient"] = data.get("recipient") or saved.recipient
            if data.get("city") and saved.city_id != data["city"].pk:
                self.add_error("saved_address", "Адрес из другого города — выберите другой или введите новый")
        if method == DeliveryMethod.COURIER and not data.get("address"):
            self.add_error("address", "Для доставки по адресу укажите адрес")
        return data


class AddToCartForm(forms.Form):
    qty = forms.IntegerField(min_value=1, max_value=99, initial=1)

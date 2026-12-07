from django import forms
from django.db.models import Q
from django.utils import timezone
from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.forms import AuthenticationForm

from cars.models import BodyVersion, selectable_versions
from core.consent import consent_field
from core.models import City
from customers.models import Address, CarLogEntry, Customer, GarageCar
from orders.forms import PhoneField
from core.services import validate_image


class LoginForm(AuthenticationForm):
    username = forms.EmailField(label="Email", widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True}))
    error_messages = {
        "invalid_login": "Неверный email или пароль.",
        "inactive": "Аккаунт отключён.",
    }


class RegisterForm(forms.Form):
    name = forms.CharField(label="Имя", max_length=120)
    email = forms.EmailField(label="Email")
    phone = PhoneField(label="Телефон", required=False)
    city = forms.ModelChoiceField(label="Город", queryset=City.objects.filter(is_active=True), required=False,
                                  empty_label="Выберу позже")
    password1 = forms.CharField(label="Пароль", widget=forms.PasswordInput, help_text="Не короче 8 символов")
    password2 = forms.CharField(label="Пароль ещё раз", widget=forms.PasswordInput)
    pd_consent = consent_field()

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if get_user_model().objects.filter(Q(username__iexact=email) | Q(email__iexact=email)).exists():
            raise forms.ValidationError("Аккаунт с этим email уже есть — войдите или восстановите пароль")
        return email

    def clean(self):
        data = super().clean()
        if data.get("password1") and data.get("password1") != data.get("password2"):
            self.add_error("password2", "Пароли не совпадают")
        elif data.get("password1"):
            try:
                password_validation.validate_password(data["password1"])
            except forms.ValidationError as exc:
                self.add_error("password1", exc)
        return data


class ProfileForm(forms.ModelForm):
    phone = PhoneField(label="Телефон", required=False)

    class Meta:
        model = Customer
        fields = ["name", "phone", "city"]


class SubscriptionForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["notify_new", "notify_stock", "notify_sale"]


class AddressForm(forms.ModelForm):
    phone = PhoneField(label="Телефон получателя", required=False)

    class Meta:
        model = Address
        fields = ["city", "address", "recipient", "phone", "is_default"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["city"].queryset = City.objects.filter(is_active=True)


class GarageCarForm(forms.ModelForm):
    class Meta:
        model = GarageCar
        fields = ["version", "year", "name", "vin", "photo", "is_primary", "notify"]
        widgets = {"version": forms.HiddenInput}

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
        qs = selectable_versions()
        if self.instance.pk:
            # Архивная версия остаётся у старой машины, но новую на неё не создать.
            qs = BodyVersion.objects.filter(pk__in=[*list(qs.values_list("pk", flat=True)), self.instance.version_id])
        self.fields["version"].queryset = qs
        self.fields["version"].error_messages["required"] = "Выберите марку, модель, кузов и рестайлинг"

    def clean_vin(self):
        vin = self.cleaned_data.get("vin", "").strip().upper()
        if vin and len(vin) != 17:
            raise forms.ValidationError("VIN состоит из 17 символов")
        return vin

    def clean_photo(self):
        photo = self.cleaned_data.get("photo")
        if photo and hasattr(photo, "content_type"):
            validate_image(photo)
        return photo

    def clean(self):
        data = super().clean()
        version, year = data.get("version"), data.get("year")
        if version and year:
            y_from, y_to = version.year_from or version.body.year_from, version.year_to or version.body.year_to
            if (y_from and year < y_from) or (y_to and year > y_to):
                self.add_error("year", f"Этот кузов выпускался {version.years}")
        return data


class CarLogForm(forms.ModelForm):
    class Meta:
        model = CarLogEntry
        fields = ["date", "title", "mileage", "note"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "title": forms.TextInput(attrs={"placeholder": "Поставил выхлоп, прошёл ТО…"}),
            "mileage": forms.NumberInput(attrs={"placeholder": "45 000", "min": 0}),
        }

    def clean_date(self):
        value = self.cleaned_data["date"]
        if value and value > timezone.localdate():
            raise forms.ValidationError("Дата ещё не наступила")
        return value


class ProjectSendForm(forms.Form):
    phone = PhoneField(label="Телефон для связи")
    install = forms.BooleanField(label="Нужна установка", required=False)
    comment = forms.CharField(label="Комментарий", required=False, max_length=500,
                              widget=forms.TextInput(attrs={"placeholder": "Сроки, бюджет, вопросы по деталям"}))

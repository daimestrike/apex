from django import forms
from django.conf import settings

from cars.models import BodyVersion
from core.consent import consent_field
from core.models import City
from core.services import validate_image
from crm.models import Lead, PartnerApplication
from orders.forms import PhoneField


class MultiFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """Несколько файлов в одном поле; содержимое проверяется в LeadForm.clean."""

    widget = MultiFileInput

    def clean(self, data, initial=None):
        if isinstance(data, (list, tuple)):
            return [super(MultipleFileField, self).clean(item, initial) for item in data if item]
        return super().clean(data, initial)


class LeadForm(forms.Form):
    kind = forms.ChoiceField(label="Что нужно", choices=Lead.Kind.choices, initial=Lead.Kind.SELECTION)
    name = forms.CharField(label="Имя", max_length=120,
                           widget=forms.TextInput(attrs={"autocomplete": "name", "placeholder": "Как к вам обращаться"}))
    phone = PhoneField(label="Телефон", widget=forms.TextInput(attrs={
        "type": "tel", "inputmode": "tel", "autocomplete": "tel", "placeholder": "+7 900 000-00-00"}))
    email = forms.EmailField(label="Email", required=False,
                             widget=forms.EmailInput(attrs={"autocomplete": "email", "placeholder": "Необязательно"}))
    city = forms.ModelChoiceField(label="Город", queryset=City.objects.filter(is_active=True), required=False,
                                  empty_label="Выберите город")
    version = forms.ModelChoiceField(queryset=BodyVersion.objects.all(), required=False, widget=forms.HiddenInput)
    car_text = forms.CharField(label="Автомобиль своими словами", required=False, max_length=200,
                               help_text="Если не знаете кузов — напишите марку, модель и год",
                               widget=forms.TextInput(attrs={"placeholder": "Например: BMW X5 2020, M-пакет"}))
    task = forms.CharField(label="Задача", widget=forms.Textarea(attrs={"rows": 4}),
                           help_text="Что хотите изменить или какую деталь ищете")
    desired_date = forms.CharField(label="Пожелания по дате установки", required=False, max_length=100,
                                   widget=forms.TextInput(attrs={"placeholder": "Например: в выходные, в конце месяца"}))
    sku = forms.CharField(required=False, max_length=64, widget=forms.HiddenInput)
    source_url = forms.CharField(required=False, max_length=500, widget=forms.HiddenInput)
    photos = MultipleFileField(label="Фото (необязательно)", required=False, widget=MultiFileInput(attrs={"accept": "image/*"}))
    website = forms.CharField(required=False, widget=forms.HiddenInput)  # ловушка для ботов
    pd_consent = consent_field()

    def __init__(self, *args, files_list=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.files_list = files_list or []

    def clean(self):
        data = super().clean()
        if data.get("website"):
            raise forms.ValidationError("Заявка отклонена")
        if not data.get("version") and not data.get("car_text"):
            self.add_error("car_text", "Выберите автомобиль в подборщике или опишите его")
        if len(self.files_list) > settings.LEAD_PHOTO_MAX_FILES:
            self.add_error("photos", f"Не больше {settings.LEAD_PHOTO_MAX_FILES} фото")
        for f in self.files_list:
            try:
                validate_image(f, settings.LEAD_PHOTO_MAX_BYTES)
            except forms.ValidationError as exc:
                self.add_error("photos", exc)
        return data


class PartnerForm(forms.ModelForm):
    phone = PhoneField(label="Телефон")
    website = forms.CharField(required=False, widget=forms.HiddenInput)
    pd_consent = consent_field()

    class Meta:
        model = PartnerApplication
        fields = ["name", "phone", "email", "city", "company", "business_type", "comment"]
        widgets = {"comment": forms.Textarea(attrs={"rows": 4})}

    def clean(self):
        data = super().clean()
        if data.get("website"):
            raise forms.ValidationError("Заявка отклонена")
        return data

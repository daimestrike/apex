"""Выбранный автомобиль: живёт в URL каталога и в сессии, чтобы сохраняться при переходах."""
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlencode

from cars.models import Body, BodyVersion, Brand, CarModel, selectable_versions

PARAMS = ("brand", "model", "body", "ver")


@dataclass
class CarSelection:
    brand: Brand
    model: Optional[CarModel] = None
    body: Optional[Body] = None
    version: Optional[BodyVersion] = None
    garage_car_id: Optional[int] = None

    @property
    def label(self):
        if self.version:
            return self.version.full_name
        if self.body:
            return f"{self.body} ({self.body.years})" if self.body.years else str(self.body)
        if self.model:
            return str(self.model)
        return self.brand.name

    @property
    def is_exact(self):
        return self.version is not None

    @property
    def image(self):
        return self.version.image if self.version and self.version.image else None

    @property
    def photo(self):
        """Реальное фото кузова, если оно есть в справочнике."""
        return self.version.photo if self.version and self.version.photo else None

    def version_ids(self):
        """Все версии кузова, попадающие под выбор (для частичного выбора — вся ветка).

        Точная версия (в т.ч. архивная машина из гаража) учитывается как есть; при неполном
        выборе в каталоге берутся только опубликованные ветки — скрытые id из URL не расширяют фильтр."""
        if self.version:
            return [self.version.pk]
        qs = selectable_versions()
        if self.body:
            qs = qs.filter(body=self.body)
        elif self.model:
            qs = qs.filter(body__model=self.model)
        else:
            qs = qs.filter(body__model__brand=self.brand)
        return list(qs.values_list("pk", flat=True))

    def params(self):
        data = {"brand": self.brand.slug}
        if self.model:
            data["model"] = self.model.pk
        if self.body:
            data["body"] = self.body.pk
        if self.version:
            data["ver"] = self.version.pk
        return data

    def querystring(self):
        return urlencode(self.params())

    def to_session(self):
        data = self.params()
        if self.garage_car_id:
            data["garage"] = self.garage_car_id
        return data


def from_params(data, public=True) -> Optional[CarSelection]:
    """Разбирает параметры. Зависимые уровни, не принадлежащие родителю, отбрасываются.

    public=True — выбор из адреса страницы: скрытые и архивные ветки справочника не принимаются, даже если их
    номер подставлен вручную. public=False — восстановление уже сохранённой машины (гараж, сессия): её кузов
    могли убрать в архив после покупки, и клиент всё равно должен видеть свои детали."""
    ok = (lambda node: node.is_selectable()) if public else (lambda node: True)
    brand_slug = data.get("brand")
    if not brand_slug:
        version = _get(BodyVersion, data.get("ver"))
        if version and ok(version):
            body = version.body
            return CarSelection(body.model.brand, body.model, body, version)
        return None
    brand = Brand.objects.filter(slug=brand_slug).first()
    if brand is None or not ok(brand):
        return None
    selection = CarSelection(brand)
    model = _get(CarModel, data.get("model"))
    if model and model.brand_id == brand.pk and ok(model):
        selection.model = model
        body = _get(Body, data.get("body"))
        if body and body.model_id == model.pk and ok(body):
            selection.body = body
            version = _get(BodyVersion, data.get("ver"))
            if version and version.body_id == body.pk and ok(version):
                selection.version = version
    garage = data.get("garage")
    if garage:
        try:
            selection.garage_car_id = int(garage)
        except (TypeError, ValueError):
            pass
    return selection


def _get(model, pk):
    try:
        return model.objects.filter(pk=int(pk)).first() if pk not in (None, "") else None
    except (TypeError, ValueError):
        return None


def from_request(request) -> Optional[CarSelection]:
    data = request.session.get("car") or {}
    # Машина из гаража восстанавливается всегда; выбор из подборщика — только пока ветка опубликована.
    return from_params(data, public=not data.get("garage"))


def store(request, selection: Optional[CarSelection]):
    if selection is None:
        request.session.pop("car", None)
    else:
        request.session["car"] = selection.to_session()


def picker_brands():
    ids = selectable_versions().values_list("body__model__brand_id", flat=True)
    return Brand.objects.filter(pk__in=ids).order_by("sort", "name")

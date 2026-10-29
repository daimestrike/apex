from django.http import JsonResponse

from cars.models import Body, BodyVersion, CarModel, Visibility, selectable_versions


def _image(version):
    return version.image.url if version.image else None


def api_options(request):
    """Зависимые списки подборщика: марка → модель → кузов → рестайлинг.

    Показываются только опубликованные ветки; скрытая марка скрывает всё под собой.
    """
    level = request.GET.get("level")
    parent = request.GET.get("parent")
    versions = selectable_versions()
    if level == "model":
        ids = versions.filter(body__model__brand__slug=parent).values_list("body__model_id", flat=True)
        items = [{"id": m.pk, "name": m.name} for m in CarModel.objects.filter(pk__in=ids).order_by("sort", "name")]
    elif level == "body":
        ids = versions.filter(body__model_id=parent).values_list("body_id", flat=True)
        items = [
            {"id": b.pk, "name": f"{b.code}" + (f" · {b.title}" if b.title else "") + (f" ({b.years})" if b.years else "")}
            for b in Body.objects.filter(pk__in=ids).order_by("sort", "-year_from")
        ]
    elif level == "ver":
        items = [
            {"id": v.pk, "name": v.get_restyling_display() + (f" ({v.years})" if v.years else ""),
             "image": _image(v), "caption": v.image_caption or v.full_name}
            for v in versions.filter(body_id=parent).order_by("sort", "year_from")
        ]
    else:
        items = []
    return JsonResponse({"items": items})


def api_version(request, pk):
    version = BodyVersion.objects.select_related("body__model__brand").filter(pk=pk).first()
    if version is None or version.status == Visibility.HIDDEN:
        return JsonResponse({"error": "not found"}, status=404)
    return JsonResponse({"id": version.pk, "name": version.full_name, "image": _image(version),
                         "caption": version.image_caption or version.full_name})

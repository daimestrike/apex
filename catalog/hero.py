"""Редакционные фотографии для первого экрана; фото CRM и гаража хранятся отдельно."""
from django.templatetags.static import static

from cars.models import Restyling


HERO_PHOTOS = {
    ("porsche", "9Y0", Restyling.PRE): {
        "path": "img/hero/porsche-cayenne-9y0.webp",
        "credit": "Фото: Jaime Castrillon / Unsplash",
        "source": "https://unsplash.com/photos/0s_5oI3j0zE",
        "position": "50% 60%",
    },
    ("bmw", "G30", Restyling.PRE): {
        "path": "img/hero/bmw-g30.webp",
        "credit": "Фото: Nayan Bhalotia / Unsplash",
        "source": "https://unsplash.com/photos/vmhyOw9KWiU",
        "position": "50% 65%",
    },
}


def landing_photo(version):
    photo = HERO_PHOTOS.get((version.body.model.brand.slug, version.body.code, version.restyling))
    if photo:
        return {**photo, "url": static(photo["path"])}
    return {
        "url": version.photo.url,
        "credit": version.photo_credit,
        "source": version.photo_url,
        "position": "50% 50%",
    }

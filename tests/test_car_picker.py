"""Страница «Подбор по авто»: марка → модель → кузов и рестайлинг, поиск по коду кузова."""
from django.urls import reverse

from cars.models import Body, BodyVersion, Brand, CarModel, Visibility
from catalog.models import Category

from .test_acceptance import Base, png


class CarPickerPageTests(Base):
    url = reverse("car_picker")

    def test_steps_lead_from_brand_to_versions_with_part_counts(self):
        self.product("SKU-1", versions=[self.g30_pre, self.g30_rest])
        self.product("SKU-2", versions=[self.g30_rest])

        response = self.client.get(self.url)
        self.assertEqual(response.context["step"], 1)
        self.assertContains(response, f'href="{self.url}?brand=bmw"')
        brand = response.context["brands"][0]
        self.assertEqual(brand.parts, 2)  # одна деталь на две версии считается один раз

        # У BMW здесь одна модель — сразу кузова, без лишнего шага.
        response = self.client.get(self.url, {"brand": "bmw"})
        self.assertEqual(response.context["step"], 3)
        self.assertTrue(response.context["single_model"])
        self.assertEqual([b.code for b in response.context["bodies"]], ["G30", "F10"])
        self.assertContains(response, f'{reverse("select_car")}?ver={self.g30_rest.pk}&amp;to=parts')
        self.assertContains(response, "2 детали")
        self.assertContains(response, "Смотреть")  # F10 без деталей всё равно выбирается

        CarModel.objects.create(brand=self.brand, name="X5")
        x5 = CarModel.objects.get(name="X5")
        BodyVersion.objects.create(body=Body.objects.create(model=x5, code="G05", year_from=2018), code="bmw-g05")
        response = self.client.get(self.url, {"brand": "bmw"})
        self.assertEqual(response.context["step"], 2)
        self.assertEqual([m.name for m in response.context["models"]], ["5 Series", "X5"])
        response = self.client.get(self.url, {"brand": "bmw", "model": x5.pk})
        self.assertEqual(response.context["step"], 3)
        self.assertEqual([b.code for b in response.context["bodies"]], ["G05"])

    def test_search_by_body_code_alias_and_model(self):
        self.brand.aliases = "БМВ, бэха"
        self.brand.save()
        for q, codes in (("g30", ["G30"]), ("бмв f10", ["F10"]), ("5 series", ["G30", "F10"]), ("w213", [])):
            with self.subTest(q=q):
                response = self.client.get(self.url, {"q": q})
                self.assertEqual(sorted(b.code for b in response.context["results"]), sorted(codes))
        self.assertContains(self.client.get(self.url, {"q": "w213"}), "ничего не нашли")

    def test_hidden_branches_and_bad_params_do_not_leak(self):
        self.g30.status = Visibility.HIDDEN
        self.g30.save()
        response = self.client.get(self.url, {"brand": "bmw"})
        self.assertEqual([b.code for b in response.context["bodies"]], ["F10"])
        self.assertEqual(self.client.get(self.url, {"q": "g30"}).context["results"], [])
        hidden = Brand.objects.create(name="Audi", slug="audi", status=Visibility.HIDDEN)
        a6 = CarModel.objects.create(brand=hidden, name="A6")
        BodyVersion.objects.create(body=Body.objects.create(model=a6, code="C8"), code="audi-c8")
        for params in ({"brand": "audi"}, {"brand": "nope"}, {"brand": "bmw", "model": "abc"}):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "Audi")

    def test_photo_credit_and_current_selection_with_reset(self):
        self.g30_rest.photo = png("g30.png")
        self.g30_rest.photo_credit = "Фото: Автор · CC BY-SA 4.0"
        self.g30_rest.photo_url = "https://commons.wikimedia.org/wiki/File:G30.jpg"
        self.g30_rest.save()
        response = self.client.get(self.url, {"brand": "bmw"})
        self.assertContains(response, self.g30_rest.photo.url)
        self.assertContains(response, "Автор · CC BY-SA 4.0")
        self.assertContains(response, self.g30_rest.photo_url)

        self.client.get(reverse("select_car"), {"ver": self.g30_pre.pk})
        response = self.client.get(self.url)
        self.assertContains(response, "Сейчас выбрано")
        self.assertContains(response, f"ver={self.g30_pre.pk}")
        self.assertRedirects(self.client.get(self.url, {"reset": 1}), self.url)
        self.assertNotContains(self.client.get(self.url), "Сейчас выбрано")

    def test_version_api_hides_unpublished_branch(self):
        url = reverse("api_car_version", args=[self.g30_rest.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.g30.status = Visibility.HIDDEN
        self.g30.save()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(reverse("api_car_version", args=[999999])).status_code, 404)

    def test_header_points_to_picker_page(self):
        response = self.client.get(reverse("about"))
        self.assertContains(response, f'<a href="{self.url}" class="">Подбор по авто</a>', html=False)
        self.assertContains(response, f'href="{self.url}?brand=bmw"')


class PickerSearchAndReturnTests(Base):
    url = reverse("car_picker")

    def test_year_and_short_tokens(self):
        x5 = CarModel.objects.create(brand=self.brand, name="X5")
        BodyVersion.objects.create(body=Body.objects.create(model=x5, code="G05", year_from=2018), code="bmw-g05")
        BodyVersion.objects.create(body=Body.objects.create(model=x5, code="F15", year_from=2013, year_to=2018),
                                   code="bmw-f15")
        codes = lambda q: sorted(b.code for b in self.client.get(self.url, {"q": q}).context["results"])  # noqa: E731
        self.assertEqual(codes("x5 2014"), ["F15"])
        self.assertEqual(codes("x5 2020"), ["G05"])
        self.assertEqual(codes("bmw 5 2015"), ["F10"])  # «5» — модель 5 Series, а не X5 или F15
        self.assertEqual(codes("g30 1990"), [])

    def test_target_section_is_kept_through_the_steps(self):
        r = self.client.get(self.url, {"brand": "bmw", "to": "bodykit"})
        self.assertContains(r, f'{reverse("select_car")}?ver={self.g30_rest.pk}&amp;to=bodykit')
        self.assertContains(r, 'name="to" value="bodykit"')
        self.assertNotContains(self.client.get(self.url, {"to": "evil"}), "to=evil")

    def test_select_car_returns_only_to_local_next(self):
        product_url = "/product/x/"
        r = self.client.get(reverse("select_car"), {"ver": self.g30_pre.pk, "next": product_url})
        self.assertRedirects(r, product_url, fetch_redirect_response=False)
        for bad in ("//evil.example/x", "https://evil.example/", "javascript:alert(1)"):
            with self.subTest(next=bad):
                r = self.client.get(reverse("select_car"), {"ver": self.g30_pre.pk, "next": bad})
                self.assertTrue(r["Location"].startswith(reverse("parts")))


class CatalogChipsAndFitTests(Base):
    def test_category_chips_count_for_car_and_hide_empty(self):
        lamps = self.product("LAMP", versions=[self.g30_rest], price=500_00)
        self.product("LAMP-F10", versions=[self.f10_pre], price=700_00)
        empty = Category.objects.create(name="Пустая", slug="pustaya")
        params = {"brand": "bmw", "model": self.model.pk, "body": self.g30.pk, "ver": self.g30_rest.pk}
        r = self.client.get(reverse("parts"), params)
        self.assertEqual([(c.name, c.count) for c in r.context["categories"]], [("Оптика", 1)])
        self.assertEqual(r.context["categories_total"], 1)
        self.assertNotContains(r, empty.name)
        # Цифры в чипах учитывают и фильтры: дороже 600 ₽ для G30 ничего нет.
        r = self.client.get(reverse("parts"), {**params, "pmin": 600})
        self.assertEqual(r.context["categories"], [])
        self.assertEqual([f["label"] for f in r.context["active_filters"]], ["от 600 ₽"])
        self.assertNotIn("pmin", r.context["active_filters"][0]["url"])
        self.assertIn(lamps.name, self.client.get(reverse("parts"), params).content.decode())

    def test_product_buybox_shows_fit_and_fit_list_selects_car(self):
        lamp = self.product("LAMP", versions=[self.g30_pre, self.g30_rest])
        url = lamp.get_absolute_url()
        r = self.client.get(url)
        self.assertContains(r, "buy-fit is-none")
        self.assertContains(r, f'?ver={self.g30_pre.pk}&amp;next={url}%23compat')
        r = self.client.get(reverse("select_car"), {"ver": self.g30_pre.pk, "next": url})
        self.assertRedirects(r, url)
        r = self.client.get(url)
        self.assertContains(r, "buy-fit is-confirmed")
        self.assertContains(r, "Ваша машина")
        self.assertNotContains(r, "Проверить совместимость")
        self.client.get(reverse("select_car"), {"ver": self.f10_pre.pk})
        r = self.client.get(url)
        self.assertContains(r, "buy-fit is-unknown")
        self.assertContains(r, "Проверить совместимость")

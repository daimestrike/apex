"""Подсказки поиска в шапке и пустой поиск для выбранной машины."""
from django.urls import reverse

from .test_acceptance import Base


class SearchSuggestTests(Base):
    url = reverse("search_suggest")

    def test_short_query_returns_nothing(self):
        self.assertEqual(self.client.get(self.url, {"q": "a"}).content, b"")

    def test_products_cars_and_categories_with_fit_first(self):
        self.product("FIT-1", versions=[self.g30_rest])
        self.product("OTHER-1", versions=[self.f10_pre])
        self.client.get(reverse("select_car"), {"ver": self.g30_rest.pk})
        r = self.client.get(self.url, {"q": "товар"})
        self.assertEqual([p.sku for p in r.context["products"]], ["FIT-1", "OTHER-1"])
        self.assertContains(r, "подходит")
        self.assertNotContains(r, "проверим")  # деталь от другой машины не выдаём за «проверим»
        self.assertContains(r, "Все результаты: 2 товара")

        r = self.client.get(self.url, {"q": "g30"})
        self.assertEqual([b.code for b in r.context["cars"]], ["G30"])
        r = self.client.get(self.url, {"q": "опт"})
        self.assertEqual([c.slug for c in r.context["categories"]], ["optika"])

    def test_nothing_found_offers_a_request(self):
        r = self.client.get(self.url, {"q": "зеркало"})
        self.assertContains(r, "ничего нет")
        self.assertContains(r, "kind=selection&amp;q=")


class EmptySearchTests(Base):
    def test_empty_for_my_car_tells_about_other_cars(self):
        self.product("F10-ONLY", versions=[self.f10_pre])
        self.client.get(reverse("select_car"), {"ver": self.g30_rest.pk})
        r = self.client.get(reverse("search"), {"q": "товар"}, follow=True)
        self.assertEqual(r.context["elsewhere"], 1)
        self.assertContains(r, "для других машин есть 1 товар")
        self.assertContains(r, "car=reset")

    def test_lead_form_gets_the_query_as_task(self):
        r = self.client.get(reverse("lead_form"), {"kind": "selection", "q": "зеркало с подогревом"})
        self.assertContains(r, "Ищу: зеркало с подогревом")

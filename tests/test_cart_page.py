"""Корзина и оформление: степпер количества, город и способы получения с ценой, пустая корзина."""
from django.urls import reverse

from orders.models import Cart, CartItem

from .test_acceptance import Base


class CartPageTests(Base):
    def add(self, product, qty=1):
        self.client.post(reverse("cart_add", args=[product.pk]), {"qty": qty})
        return CartItem.objects.get(product=product)

    def test_stepper_changes_qty_by_one_within_stock(self):
        p = self.product("STP", versions=[self.g30_pre], stock=3)
        item = self.add(p, 2)
        url = reverse("cart_update", args=[item.pk])
        self.client.post(url, {"qty": "2", "step": "inc"})
        self.assertEqual(CartItem.objects.get(pk=item.pk).qty, 3)
        # Больше остатка «+» не прибавит, а сама кнопка на странице выключена.
        self.client.post(url, {"qty": "3", "step": "inc"})
        self.assertEqual(CartItem.objects.get(pk=item.pk).qty, 3)
        html = self.client.get(reverse("cart")).content.decode()
        self.assertIn('value="inc" aria-label="Больше" disabled', html)
        # Шаг считается от сохранённого количества, а не от набранного в поле.
        self.client.post(url, {"qty": "1", "step": "dec"})
        self.assertEqual(CartItem.objects.get(pk=item.pk).qty, 2)
        self.client.post(url, {"qty": "2", "step": "dec"})
        self.client.post(url, {"qty": "1", "step": "dec"})
        self.assertFalse(CartItem.objects.filter(pk=item.pk).exists())

    def test_removal_says_what_was_removed(self):
        item = self.add(self.product("DEL"))
        r = self.client.post(reverse("cart_update", args=[item.pk]), {"remove": "1"}, follow=True)
        self.assertContains(r, "«Товар DEL» удалён из корзины")
        self.assertContains(r, "В корзине пока пусто")

    def test_city_and_delivery_options_with_prices(self):
        self.add(self.product("DLV"))
        r = self.client.get(reverse("cart"))
        self.assertContains(r, "Выберите город — покажем способы получения")
        self.assertEqual(r.context["options"], [])

        self.client.post(reverse("city"), {"city": self.city.pk, "next": reverse("cart")})
        r = self.client.get(reverse("cart"))
        options = {o["value"]: o["quote"].cost for o in r.context["options"]}
        self.assertEqual(options, {"pickup": 0, "terminal": 150000})
        self.assertContains(r, "Бесплатно")
        self.assertContains(r, "≈ 1\xa0500\xa0₽")
        self.assertContains(r, "оплата перевозчику")
        self.assertContains(r, "1 товар")

    def test_cart_of_another_customer_is_not_shown_or_stolen_on_login(self):
        p = self.product("MINE", versions=[self.g30_pre])
        self.add(p)
        cart = Cart.objects.get(pk=self.client.session["cart_id"])
        other = self.user("other@test.local")
        cart.customer = other.customer
        cart.save(update_fields=["customer"])

        buyer = self.user("buyer2@test.local")
        self.client.login(username=buyer.username, password="pass-12345")
        cart.refresh_from_db()
        self.assertEqual(cart.customer_id, other.customer.pk)  # чужую корзину не присвоили
        response = self.client.get(reverse("cart"))
        self.assertFalse(response.context["summary"].lines)
        self.assertNotIn("cart_id", self.client.session)

    def test_empty_cart_offers_parts_for_the_selected_car(self):
        r = self.client.get(reverse("cart"))
        self.assertContains(r, "Подобрать по авто")
        self.assertNotContains(r, "badge-cart")
        self.client.get(reverse("select_car"), {"ver": self.g30_rest.pk})
        r = self.client.get(reverse("cart"))
        self.assertContains(r, "Детали для вашей машины")

    def test_checkout_without_city_asks_for_it_not_for_another_city(self):
        self.add(self.product("CHK"))
        r = self.client.get(reverse("checkout"))
        self.assertContains(r, "Выберите город — покажем способы получения")
        self.assertNotContains(r, "нет настроенных способов доставки")
        self.client.post(reverse("city"), {"city": self.city.pk, "next": reverse("cart")})
        r = self.client.get(reverse("checkout"))
        self.assertEqual([o["value"] for o in r.context["options"]], ["pickup", "terminal"])
        self.assertContains(r, 'name="delivery_method" value="pickup" checked')

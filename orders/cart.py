"""Корзина и расчёт цен. Сервер всегда пересчитывает цену и доступность сам (FR05)."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from catalog.models import Publication, SaleMode
from catalog.services import compat_for
from cars.selection import CarSelection
from core.services import DeliveryQuote, percent_of, quote_delivery
from customers.models import DiscountRule
from orders.models import Cart, CartItem


def get_cart(request, create=False) -> Cart | None:
    cart = None
    cart_id = request.session.get("cart_id")
    if cart_id:
        cart = Cart.objects.filter(pk=cart_id).first()
    user = getattr(request, "user", None)
    customer = None
    if user is not None and user.is_authenticated:
        from customers.services import get_customer

        customer = get_customer(request)
    if cart is not None:
        if cart.customer_id is None and customer is not None:
            # Корзина, заведённая до входа, переходит к аккаунту.
            Cart.objects.filter(pk=cart.pk).update(customer=customer)
            cart.customer = customer
        elif cart.customer_id != (customer.pk if customer else None):
            # В сессии осталась корзина другого человека — не показываем и не присваиваем её.
            cart = None
            request.session.pop("cart_id", None)
    if cart is None and create:
        # Корзина вошедшего покупателя сразу принадлежит аккаунту — вернётся к нему после выхода и на другом устройстве.
        cart = Cart.objects.create(customer=customer)
        request.session["cart_id"] = cart.pk
    return cart


def cart_count(request) -> int:
    cart = get_cart(request)
    if cart is None:
        return 0
    return sum(cart.items.values_list("qty", flat=True))


MAX_QTY = 99


def qty_limit(product) -> int:
    """Сколько штук товара может лежать в корзине: остаток для «в наличии», иначе общий потолок."""
    if product.sale_mode == SaleMode.IN_STOCK:
        return min(product.available_qty, MAX_QTY)
    return MAX_QTY


def add_item(request, product, qty, version=None):
    """Кладёт товар в корзину, не больше остатка. Возвращает (позиция или None, сколько реально добавлено).

    Раньше корзина принимала любое количество и блокировала его только на оформлении — покупатель видел
    «в корзине», а потом «доступно только N»."""
    if qty < 1:
        raise ValueError("Количество должно быть положительным")
    limit = qty_limit(product)
    cart = get_cart(request, create=limit > 0)
    if limit <= 0:
        return None, 0
    item = CartItem.objects.filter(cart=cart, product=product, version=version).first()
    already = sum(CartItem.objects.filter(cart=cart, product=product).values_list("qty", flat=True))
    added = max(min(qty, limit - already), 0)
    if item is None:
        if not added:
            return None, 0
        item = CartItem.objects.create(cart=cart, product=product, version=version, qty=added,
                                       price_seen=product.current_price())
    elif added:
        item.qty += added
        item.price_seen = product.current_price()
        item.save()
    cart.save()
    return item, added


@dataclass
class PricedLine:
    base_price: int | None
    unit_price: int | None
    is_sale: bool
    discount_percent: Decimal

    def total(self, qty):
        return (self.unit_price or 0) * qty


def price_product(product, loyalty_percent: Decimal, rule: DiscountRule | None = None, now=None) -> PricedLine:
    """Цена позиции: распродажа и накопительная скидка по утверждённому правилу сочетания."""
    base = product.price if product.has_price else None
    if base is None:
        return PricedLine(None, None, False, Decimal("0"))
    current = product.current_price(now)
    is_sale = current < base
    pct = loyalty_percent or Decimal("0")
    if pct and rule is not None and rule.excluded_categories.filter(pk=product.category_id).exists():
        pct = Decimal("0")
    if not pct:
        return PricedLine(base, current, is_sale, Decimal("0"))
    combine = rule.combine_mode if rule else DiscountRule.Combine.EXCLUDE_SALE
    loyalty_price = base - percent_of(base, pct)
    if not is_sale:
        unit, applied, sale_used = loyalty_price, pct, False
    elif combine == DiscountRule.Combine.EXCLUDE_SALE:
        unit, applied, sale_used = current, Decimal("0"), True
    elif combine == DiscountRule.Combine.BEST:
        if loyalty_price < current:
            unit, applied, sale_used = loyalty_price, pct, False
        else:
            unit, applied, sale_used = current, Decimal("0"), True
    else:  # STACK
        unit, applied, sale_used = current - percent_of(current, pct), pct, True
    return PricedLine(base, max(unit, 0), sale_used, applied)


@dataclass
class Line:
    item: CartItem
    priced: PricedLine
    compat: dict | None
    warnings: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    price_changed: bool = False

    @property
    def product(self):
        return self.item.product

    @property
    def qty(self):
        return self.item.qty

    @property
    def total(self):
        return self.priced.total(self.item.qty)

    @property
    def subtotal(self):
        return (self.priced.base_price or 0) * self.item.qty

    @property
    def max_qty(self):
        return qty_limit(self.product)

    @property
    def old_total(self):
        """Сумма без скидки — показывается зачёркнутой, только если скидка есть."""
        if self.priced.base_price and self.priced.unit_price is not None and self.priced.unit_price < self.priced.base_price:
            return self.subtotal
        return None


@dataclass
class Summary:
    lines: list[Line]
    quote: DeliveryQuote | None
    loyalty_percent: Decimal

    @property
    def items_subtotal(self):
        return sum(line.subtotal for line in self.lines)

    @property
    def items_total(self):
        return sum(line.total for line in self.lines)

    @property
    def discount_total(self):
        return self.items_subtotal - self.items_total

    @property
    def payable_now(self):
        return self.items_total + (self.quote.to_shop if self.quote else 0)

    @property
    def full_cost(self):
        return self.items_total + ((self.quote.cost or 0) if self.quote else 0)

    @property
    def has_blockers(self):
        return any(line.blockers for line in self.lines)

    @property
    def price_changes(self):
        return [line for line in self.lines if line.price_changed]

    @property
    def is_empty(self):
        return not self.lines

    @property
    def items_count(self):
        return sum(line.qty for line in self.lines)


def summarize(cart: Cart | None, loyalty_percent=Decimal("0"), city=None, method=None) -> Summary:
    rule = DiscountRule.get()
    lines = []
    if cart is not None:
        items = list(cart.items.select_related(
            "product__category", "version__body__model__brand"
        ).prefetch_related("product__compatibility", "product__images", "product__sale_entries"))
        totals_by_product = {}
        for item in items:
            totals_by_product[item.product_id] = totals_by_product.get(item.product_id, 0) + item.qty
        for item in items:
            product = item.product
            priced = price_product(product, loyalty_percent, rule)
            selection = None
            if item.version:
                body = item.version.body
                selection = CarSelection(body.model.brand, body.model, body, item.version)
            line = Line(item, priced, compat_for(product, selection) if selection else None)
            if product.publication != Publication.PUBLISHED:
                line.blockers.append("Товар снят с продажи — удалите его из корзины")
            if priced.unit_price is None:
                line.blockers.append("Цена по запросу — оформите запрос расчёта")
            if product.sale_mode == SaleMode.IN_STOCK and totals_by_product[item.product_id] > product.available_qty:
                line.blockers.append(
                    f"В наличии только {product.available_qty} — уменьшите количество" if product.available_qty
                    else "Закончился на складе — удалите из корзины или запросите поставку")
            if product.sale_mode == SaleMode.ON_ORDER:
                line.warnings.append(f"Под заказ, ориентир срока: {product.lead_time}. Срок подтвердит менеджер.")
            for req in product.requirement_list:
                line.warnings.append(f"Внимание: {req}")
            if line.compat and line.compat["status"] not in ("confirmed", "universal"):
                line.warnings.append("Совместимость с вашей машиной проверит менеджер до оплаты")
            current = product.current_price()
            if item.price_seen is not None and current is not None and current != item.price_seen:
                line.price_changed = True
            lines.append(line)
    quote = None
    if method:
        quote = quote_delivery(city, method, [(line.product, line.qty) for line in lines])
    return Summary(lines, quote, loyalty_percent)


def accept_price_changes(cart: Cart):
    for item in cart.items.select_related("product"):
        item.price_seen = item.product.current_price()
        item.save(update_fields=["price_seen"])

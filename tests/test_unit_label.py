"""Единица «штука» на витрине не пишется: она подразумевается. Пара и комплект — показываются."""
from django.urls import reverse

from tests.test_acceptance import Base


class UnitLabelTests(Base):
    def test_piece_unit_is_hidden_but_kit_is_shown(self):
        piece = self.product("PC-1", versions=[self.g30_pre], stock=3)
        kit = self.product("KIT-1", versions=[self.g30_pre], unit="kit", stock=2)
        catalog = self.client.get(reverse("parts"))
        self.assertNotContains(catalog, "штука")
        self.assertContains(catalog, "KIT-1 · комплект")

        page = self.client.get(piece.get_absolute_url())
        self.assertNotContains(page, "штука")
        self.assertNotContains(page, "Продаётся")
        self.assertContains(page, "В наличии: 3 шт.")

        page = self.client.get(kit.get_absolute_url())
        self.assertContains(page, "<th>Продаётся</th><td>комплект</td>", html=False)
        self.assertContains(page, "В наличии: 2 комплекта")

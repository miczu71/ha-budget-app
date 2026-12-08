"""Zakładki u góry (M28, E6): kolejność i ukrywanie w grupach.

„Podsumowanie” i „Transakcje” są zawsze na pasku.
"""

from __future__ import annotations

import sqlite3
from typing import Any, NamedTuple

from budget.layout import Item, Layout
from budget.storage import db

KEY = "nav_layout"
PINNED = ("home", "transactions")


class Tab(NamedTuple):
    label: str
    path: str  # względem `base`
    pages: tuple[str, ...]  # strony, na których zakładka świeci się jako aktywna
    group: str = ""  # grupa rozwijana na pasku; pusta = stała pozycja (bez grupy)


TABS: dict[str, Tab] = {  # domyślna kolejność
    "home": Tab("Podsumowanie", "/", ("home",)),
    "transactions": Tab("Transakcje", "/transactions", ("transactions",)),
    "budget": Tab("Budżet", "/budget", ("budget",), "Budżet"),
    "spending": Tab("Wydatki", "/spending", ("spending",), "Budżet"),
    "recurring": Tab("Cykliczne", "/recurring", ("recurring", "series"), "Budżet"),
    "card": Tab("Karta", "/card", ("card",), "Budżet"),
    "invoices": Tab("Faktury", "/faktury", ("invoices", "warranties", "refunds"), "Budżet"),
    "networth": Tab("Majątek", "/networth", ("networth",), "Majątek"),
    "piggy": Tab("Oszczędności", "/piggy", ("piggy",), "Majątek"),
    "loan": Tab("Kredyt", "/loan", ("loan",), "Majątek"),
    "invest": Tab("Inwestycje", "/invest", ("invest",), "Majątek"),
    "year": Tab("Rok", "/year", ("year",), "Analizy"),
    "recap": Tab("Rok w liczbach", "/recap", ("recap",), "Analizy"),
    "ask": Tab("Zapytaj", "/ask", ("ask",), "Analizy"),
}


class NavLayout(Layout):
    """Przesuwanie tylko w obrębie grupy; zapis z `v: 2`.

    Stary płaski zapis zachowuje tylko ukrywanie.
    """

    def read_saved(self, conn: sqlite3.Connection) -> dict[str, Any]:
        saved = super().read_saved(conn)
        if saved.get("v") != 2:
            return {"hidden": saved.get("hidden", [])}
        return saved

    def _save(self, conn: sqlite3.Connection, items: list[Item]) -> None:
        db.kv_set(
            conn,
            self.kv_key,
            {
                "v": 2,
                "order": [t.key for t in items],
                "hidden": [t.key for t in items if t.hidden],
            },
        )

    def move(self, conn: sqlite3.Connection, key: str, delta: int) -> None:
        """Przesuwa pozycję o `delta` miejsc w obrębie grupy; na brzegu grupy i przypięta — nic."""
        items = self.load(conn)
        i = next(n for n, t in enumerate(items) if t.key == key)
        j = i + delta
        if (
            not items[i].pinned
            and 0 <= j < len(items)
            and TABS[items[j].key].group == TABS[key].group
        ):
            items[i], items[j] = items[j], items[i]
            self._save(conn, items)


def groups(items: list[Item]) -> tuple[list[Item], dict[str, list[Item]]]:
    """Pozycje bez grupy (domek, Transakcje) i grupy w kolejności układu.

    Grupa bez pozycji nie występuje.
    """
    plain: list[Item] = []
    grouped: dict[str, list[Item]] = {}
    for t in items:
        g = TABS[t.key].group
        if g:
            grouped.setdefault(g, []).append(t)
        else:
            plain.append(t)
    return plain, grouped


layout = NavLayout(KEY, {k: t.label for k, t in TABS.items()}, pinned=PINNED)

"""Card prices (PLAN.md § Prices): Scryfall's daily EUR prices (Cardmarket trend) per printing
and finish, stored by the sync in ``prices``. Read-only; a missing price is None, never 0."""

from __future__ import annotations

import sqlite3
from typing import Iterable


def price_sql(prices: str = "pr", finish: str = "s.finish") -> str:
    """SQL for the price of a stock key or slot by finish (Cardmarket sells etched as foil)."""
    return f"CASE {finish} WHEN 'nonfoil' THEN {prices}.eur ELSE {prices}.eur_foil END"


def _pick(row: sqlite3.Row | None, finish: str | None) -> float | None:
    if row is None:
        return None
    if finish is None:  # any finish: the cheaper one
        return min((v for v in (row["eur"], row["eur_foil"]) if v is not None), default=None)
    return row["eur"] if finish == "nonfoil" else row["eur_foil"]


def _rows(conn: sqlite3.Connection, ids: Iterable[str]) -> dict[str, sqlite3.Row]:
    ids = list(set(ids))
    if not ids:
        return {}
    return {r["printing_id"]: r for r in conn.execute(
        f"SELECT * FROM prices WHERE printing_id IN ({','.join('?' * len(ids))})", ids)}


def of(conn: sqlite3.Connection, keys: Iterable[tuple[str, str | None]]) -> dict[tuple[str, str | None], float | None]:
    """{(printing id, finish): price} for the given keys; finish None = the cheaper finish."""
    keys = list(dict.fromkeys(keys))
    rows = _rows(conn, (pid for pid, _ in keys))
    return {(pid, fin): _pick(rows.get(pid), fin) for pid, fin in keys}


def for_lines(conn: sqlite3.Connection, lines: Iterable) -> list[dict]:
    """Lines with ``card_key``, ``printing_id`` and ``finish`` (either may be None = any, as
    on the wishlist) as dicts with ``price`` added: the price of one copy."""
    lines = [dict(l) for l in lines]
    exact = of(conn, ((l["printing_id"], l["finish"]) for l in lines if l["printing_id"]))
    anyp: dict[str | None, dict[str, float | None]] = {}
    for fin in {l["finish"] for l in lines if not l["printing_id"]}:
        anyp[fin] = cheapest(conn, (l["card_key"] for l in lines if not l["printing_id"] and l["finish"] == fin), fin)
    for l in lines:
        l["price"] = (exact[(l["printing_id"], l["finish"])] if l["printing_id"]
                      else anyp[l["finish"]][l["card_key"]])
    return lines


def cheapest(conn: sqlite3.Connection, card_keys: Iterable[str],
             finish: str | None = None) -> dict[str, float | None]:
    """{card key: lowest price over its paper printings} (in ``finish``, else any finish)."""
    keys = list(dict.fromkeys(card_keys))
    if not keys:
        return {}
    col = ("pr.eur" if finish == "nonfoil" else "pr.eur_foil" if finish
           else "MIN(COALESCE(pr.eur, pr.eur_foil), COALESCE(pr.eur_foil, pr.eur))")
    found = dict(conn.execute(
        f"""SELECT COALESCE(p.oracle_id, p.scryfall_id), MIN({col})
              FROM printings p JOIN prices pr ON pr.printing_id = p.scryfall_id
             WHERE p.digital = 0 AND COALESCE(p.oracle_id, p.scryfall_id) IN ({','.join('?' * len(keys))})
             GROUP BY 1""", keys).fetchall())
    return {k: found.get(k) for k in keys}


def stock_value(conn: sqlite3.Connection, owner: int,
                location_id: int | None = None) -> tuple[float, int]:
    """(value of a user's copies, or one location's, copies without a price)."""
    where, args = ("l.owner_id = ?", [owner]) if location_id is None else ("s.location_id = ?", [location_id])
    value, unpriced = conn.execute(
        f"""SELECT COALESCE(SUM(s.qty * {price_sql()}), 0),
                   COALESCE(SUM(CASE WHEN {price_sql()} IS NULL THEN s.qty ELSE 0 END), 0)
              FROM stock s JOIN locations l ON l.id = s.location_id
              LEFT JOIN prices pr ON pr.printing_id = s.printing_id
             WHERE {where}""", args).fetchone()
    return value, unpriced


def total(lines: Iterable[dict], qty: str = "qty") -> tuple[float, int]:
    """(sum of qty × ``price`` over lines, copies without a price)."""
    value, unpriced = 0.0, 0
    for l in lines:
        if l.get("price") is None:
            unpriced += l[qty]
        else:
            value += l[qty] * l["price"]
    return value, unpriced


def euros(value: float | None) -> str:
    """Jinja filter ``eur``: "€1.23", or "" for an unknown price."""
    return "" if value is None else f"€{value:,.2f}"

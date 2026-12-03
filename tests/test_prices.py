import io
import json

from conftest import ALICE, BOLT, DELVER, FIXTURE, SOL_C21, SOL_CMM, SOL_ORACLE

from franticsearch import decks, ledger, locations, prices, scryfall, wishlist
from franticsearch.ledger import StockKey


def _sync_prices(conn, **by_id):
    """Re-import the fixture with ``prices`` objects, as Scryfall's bulk file has them."""
    with open(FIXTURE, "rb") as fp:
        cards = json.load(fp)
    for c in cards:
        c["prices"] = by_id.get(c["id"], {})
    scryfall.import_stream(conn, io.BytesIO(json.dumps(cards).encode()))
    return cards


def test_sync_stores_prices_and_skips_unchanged(conn):
    cards = _sync_prices(conn, **{SOL_C21: {"eur": "0.85", "usd": "1.53", "eur_foil": None, "tix": "0.04"},
                                  BOLT: {"eur": "bad", "eur_foil": "3.10"}})
    row = conn.execute("SELECT * FROM prices WHERE printing_id = ?", (SOL_C21,)).fetchone()
    assert (row["eur"], row["eur_foil"], row["usd"]) == (0.85, None, 1.53)
    assert prices.of(conn, [(BOLT, "nonfoil"), (BOLT, "foil"), (BOLT, "etched"), (BOLT, None)]) == {
        (BOLT, "nonfoil"): None, (BOLT, "foil"): 3.10, (BOLT, "etched"): 3.10, (BOLT, None): 3.10}
    before = conn.total_changes
    scryfall.import_stream(conn, io.BytesIO(json.dumps(cards).encode()))
    assert conn.total_changes == before        # same prices: nothing rewritten


def test_values_on_pages(client, conn):
    _sync_prices(conn, **{SOL_C21: {"eur": "1.00"}, SOL_CMM: {"eur": "2.50", "eur_foil": "9.00"},
                          DELVER: {"eur": "0.20"}})
    binder = locations.create(conn, "Binder", "binder", owner=ALICE)
    ledger.acquire(conn, binder, StockKey(SOL_C21), 2)
    ledger.acquire(conn, binder, StockKey(SOL_CMM, "foil"), 1)
    ledger.acquire(conn, binder, StockKey(BOLT), 1)            # no price known
    assert prices.stock_value(conn, ALICE) == (11.0, 1)
    assert "€11.00" in client.get("/").text and "(+ 1 without a price)" in client.get("/").text
    assert "Value: €11.00" in client.get(f"/locations/{binder}").text
    page = client.get(f"/card/{SOL_ORACLE}?printing={SOL_CMM}").text
    assert "€2.50 &middot; foil €9.00" in page

    # a deck: the list's value and what isn't in it yet; the buy list counts free copies (2 of 4)
    deck = decks.create(conn, "Rings", owner=ALICE)
    decks.add_slot(conn, deck, StockKey(SOL_C21), "main", 4)
    page = client.get(f"/decks/{deck}").text
    assert "€4.00 &middot; still short: €4.00" in page
    page = client.get("/buy").text
    assert "About €2.00" in page and '<td class="num">€1.00</td>' in page

    # wishlist: a printing's price, or the cheapest printing when any will do
    wishlist.add(conn, SOL_ORACLE, 2, owner=ALICE)
    wishlist.add(conn, SOL_ORACLE, 1, SOL_CMM, "foil", owner=ALICE)
    page = client.get("/wishlist").text
    assert "About €11.00" in page and '<td class="num">€1.00</td>' in page and '<td class="num">€9.00</td>' in page


def test_deck_value_with_and_without_proxies(client, conn):
    _sync_prices(conn, **{SOL_C21: {"eur": "1.00"}, BOLT: {"eur": "2.00"}})
    deck = decks.create(conn, "Mixed", owner=ALICE)
    decks.add_slot(conn, deck, StockKey(SOL_C21), "main", 3, proxy=1)
    decks.add_slot(conn, deck, StockKey(BOLT), "main", 2, proxy=2)
    page = client.get(f"/decks/{deck}").text
    assert "€2.00 without the 3 proxies, €7.00 if they were real" in page
    plain = decks.create(conn, "Plain", owner=ALICE)
    decks.add_slot(conn, plain, StockKey(BOLT), "main", 1)
    assert "without the" not in client.get(f"/decks/{plain}").text

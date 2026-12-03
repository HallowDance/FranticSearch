"""Flask web UI: plain server-rendered forms, POST-redirect-GET, no JavaScript required."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from flask import (
    Flask, abort, flash, g, redirect, render_template, request, session, url_for,
)
from markupsafe import Markup, escape
from werkzeug.middleware.proxy_fix import ProxyFix

from . import (
    __version__, backup, db, deckplan, decks, exports, importer, ledger, locations, prices, queries, scryfall,
    users, wishlist,
)
from .ledger import CONDITION_NAMES, CONDITIONS, FINISHES, LANGUAGES, LedgerError, StockKey

log = logging.getLogger(__name__)

# Reachable without logging in (share links are read-only and unguessable).
PUBLIC_ENDPOINTS = {"login", "static", "shared_link", "shared_wishlist_link"}

# Response headers on every page. No JavaScript anywhere, so scripts are off entirely;
# images come from Scryfall. Same-origin referrers keep share-link tokens (/s/<token>,
# /w/<token>) out of the requests for those images.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'none'; style-src 'self'; "
        "img-src 'self' https://cards.scryfall.io https://svgs.scryfall.io; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}

# How card lists are shown: a text table (with actions) or a grid of card images.
VIEWS = ("text", "images")

UNSORTED = locations.UNSORTED

def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        DATABASE=os.environ.get("FS_DB", os.path.join("data", "franticsearch.db")),
        AUTO_SYNC=os.environ.get("FS_AUTO_SYNC", "1") not in ("0", "false", "no", ""),
        MAX_CONTENT_LENGTH=32 * 1024 * 1024,  # uploaded CSVs
        # Behind a reverse proxy: trust its X-Forwarded-For/-Proto/-Host/-Prefix headers
        # (e.g. nginx serving the app under /franticsearch/). Off by default.
        PROXY=os.environ.get("FS_PROXY", "0") not in ("0", "false", "no", ""),
        CSRF=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # Set FS_SECURE_COOKIE=1 when the app is only reached over HTTPS.
        SESSION_COOKIE_SECURE=os.environ.get("FS_SECURE_COOKIE", "0") not in ("0", "false", "no", ""),
    )
    app.config.update(config or {})
    if app.config["PROXY"]:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    conn = db.connect(app.config["DATABASE"])
    applied = db.migrate(conn)
    if applied:
        log.info("applied migrations: %s", ", ".join(applied))
    db.optimize(conn)
    secret = os.environ.get("FS_SECRET_KEY") or db.get_meta(conn, "secret_key")
    if not secret:
        # Several workers may start at once on a new database: the first key stored
        # wins, and everyone uses that one (else sessions only work on one worker).
        with db.transaction(conn):
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('secret_key', ?)",
                         (secrets.token_hex(32),))
        secret = db.get_meta(conn, "secret_key")
    app.secret_key = secret
    conn.close()

    @app.before_request
    def _open_db() -> None:
        g.db = db.connect(app.config["DATABASE"])
        if request.args.get("view") in VIEWS:  # card list view, remembered for the session
            session["view"] = request.args["view"]

    @app.before_request
    def _auth():
        """The single auth hook: who is logged in, login required, CSRF on every POST."""
        g.user = users.get(g.db, session.get("uid"))
        if g.user is not None and (g.user["disabled"]   # disabled since logging in
                                   or session.get("pw") != password_stamp(g.user)):  # password changed
            session.clear()
            g.user = None
        if request.method == "POST" and app.config["CSRF"]:
            sent = request.form.get("csrf", "")
            if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
                abort(400, "missing or stale form token; reload the page and try again")
        if g.user is None and request.endpoint not in PUBLIC_ENDPOINTS:
            return redirect(url_for("login", next=request.script_root + request.full_path))
        return None

    def _csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    @app.after_request
    def _security_headers(resp):
        for name, value in SECURITY_HEADERS.items():
            resp.headers.setdefault(name, value)
        return resp

    @app.teardown_request
    def _close_db(_exc: BaseException | None) -> None:
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # Cache-buster for style.css, so phones pick up CSS changes after a restart.
    css_version = int(os.path.getmtime(os.path.join(app.static_folder, "style.css")))

    @app.context_processor
    def _globals() -> dict:
        return {
            "version": __version__,
            "css_version": css_version,
            "FINISHES": FINISHES,
            "CONDITIONS": CONDITIONS,
            "CONDITION_NAMES": CONDITION_NAMES,
            "LANGUAGES": LANGUAGES,
            "USER_TYPES": locations.USER_TYPES,
            "BOARDS": decks.BOARDS,
            "BOARD_NAMES": decks.BOARD_NAMES,
            "FORMATS": decks.FORMATS,
            "EXPORT_FORMATS": exports.FORMATS,
            "last_location": session.get("last_location"),
            "last_deck": session.get("last_deck"),
            "view": session.get("view", "text"),
            "user": g.get("user"),
            "csrf_token": _csrf_token,
            "VISIBILITIES": locations.VISIBILITIES,
            "VISIBILITY_NAMES": locations.VISIBILITY_NAMES,
            "COLORS": queries.COLORS,
            "MANA_VALUES": queries.MANA_VALUES,
            "COLOR_MODES": queries.COLOR_MODES,
            "COLOR_FIELDS": queries.COLOR_FIELDS,
            "MV_OPS": queries.MV_OPS,
            "DECK_STATUSES": queries.DECK_STATUSES,
        }

    @app.template_filter("fromjson")
    def _fromjson(value: str | None):
        return json.loads(value) if value else None

    @app.template_filter("when")
    def _when(value: str | None) -> str:
        """An ISO timestamp as ``2026-11-28 20:31 UTC`` (timestamps are stored in UTC)."""
        return f"{value[:16].replace('T', ' ')} UTC" if value else ""

    app.add_template_filter(prices.euros, "eur")

    @app.template_filter("mana")
    def _mana(text: str | None) -> Markup:
        return mana_symbols(text)

    _register_routes(app)
    if app.config["AUTO_SYNC"]:
        _start_auto_sync(app.config["DATABASE"])
    return app


# --------------------------------------------------------------------------- helpers

_SYMBOL = re.compile(r"\{([^{}]{1,8})\}")
_SYMBOL_FILES = {"½": "HALF", "∞": "INFINITY"}
# Spoken names for the common symbols (alt text); others keep their {X} form.
_SYMBOL_NAMES = {"W": "white", "U": "blue", "B": "black", "R": "red", "G": "green", "C": "colorless",
                 "S": "snow", "X": "X", "T": "tap", "Q": "untap", "E": "energy"}


def mana_symbols(text: str | None) -> Markup:
    """Escape ``text`` and render {W}, {2/U}, {T} ... as Scryfall's symbol images."""
    if not text:
        return Markup("")
    out, pos = [], 0
    for m in _SYMBOL.finditer(text):
        sym = m.group(1)
        name = _SYMBOL_FILES.get(sym, sym.replace("/", "").upper())
        out.append(escape(text[pos:m.start()]))
        if name.isascii() and name.isalnum():
            spoken = _SYMBOL_NAMES.get(sym.upper(), sym if sym.isdigit() else m.group(0))
            out.append(Markup(
                '<img class="sym" src="https://svgs.scryfall.io/card-symbols/{}.svg" alt="{}" title="{}">'
            ).format(name, spoken, m.group(0)))
        else:
            out.append(escape(m.group(0)))
        pos = m.end()
    out.append(escape(text[pos:]))
    return Markup("").join(out)


def password_stamp(user: sqlite3.Row) -> str:
    """Kept in the session at login: a password change (own or by an admin) logs out
    every other session of that user, since the cookie no longer matches."""
    return hashlib.sha256(user["password_hash"].encode()).hexdigest()[:16]


def _done(message: str, batch: str | None) -> None:
    """Flash a success message, plus an Undo button for the batch it wrote."""
    flash(message, "ok")
    if batch:
        flash(batch, "undo")


def _remember_location(location_id: int) -> None:
    session["last_location"] = location_id

def _int_arg(name: str, default: int | None = None) -> int | None:
    try:
        return int(request.values.get(name, ""))
    except ValueError:
        return default


def _form_key() -> StockKey:
    f = request.form
    return StockKey(
        printing_id=f.get("printing_id", ""),
        finish=f.get("finish", "nonfoil"),
        condition=f.get("condition", "NM") or "NM",
        lang=(f.get("lang", "en") or "en").strip().lower(),
    )


def _form_qty(name: str = "qty") -> int:
    try:
        qty = int(request.form.get(name, ""))
    except ValueError:
        raise LedgerError("quantity must be a whole number") from None
    return qty


def safe_next(value: str | None, default: str) -> str:
    r"""``value`` if it is a path on this site, else ``default`` (no open redirects).

    Browsers drop tabs/newlines and read ``\`` as ``/`` in URLs, so ``/<tab>/evil.com``
    or ``/\evil.com`` would turn into ``//evil.com``: reject those characters too.
    """
    value = value or ""
    if (not value.startswith("/") or value.startswith("//") or "\\" in value
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)):
        return default
    parts = urlsplit(value)
    return default if parts.scheme or parts.netloc else value


def _back(default: str) -> str:
    """Redirect target: a local 'next' path if given, else ``default``."""
    return safe_next(request.form.get("next") or request.args.get("next"), default)


def _uid() -> int:
    return g.user["id"]


def _manual_locations(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The user's locations offered in manual forms. Deck locations change via pull/return lists."""
    return [l for l in locations.list_all(conn, _uid()) if l["type"] != "deck"]


# Ownership checks: anything that isn't the logged-in user's is "not found".

def _my_location(location_id: int | None) -> sqlite3.Row:
    loc = locations.get(g.db, location_id) if location_id is not None else None
    if loc is None or loc["owner_id"] != _uid():
        abort(404)
    return loc


def _my_location_arg(name: str) -> int:
    """A location id from the form that must belong to the user (LedgerError if missing)."""
    value = _int_arg(name)
    if value is None:
        raise LedgerError("choose a location")
    return _my_location(value)["id"]


def _my_deck(deck_id: int) -> sqlite3.Row:
    deck = decks.get(g.db, deck_id)
    if deck is None:
        abort(404)
    _my_location(deck["location_id"])
    return deck


def _my_import(import_id: int) -> sqlite3.Row:
    imp = importer.get_import(g.db, import_id)
    if imp is None or imp["owner_id"] != _uid():
        abort(404)
    return imp


def _my_unresolved(uid: int) -> tuple[sqlite3.Row, sqlite3.Row]:
    u = importer.get_unresolved(g.db, uid)
    if u is None:
        abort(404)
    return u, _my_import(u["import_id"])


def _my_wish(wish_id: int) -> sqlite3.Row:
    w = wishlist.get(g.db, wish_id)
    if w is None or w["owner_id"] != _uid():
        abort(404)
    return w


def _deck_values(conn: sqlite3.Connection, slots: list) -> dict:
    """The deck list's value with proxies counted as real cards and without them (only
    real copies), each as (value, copies without a price)."""
    lines = [{**l, "real": l["qty_wanted"] - l["qty_proxy"]} for l in prices.for_lines(conn, slots)]
    return {"value": prices.total(lines, qty="qty_wanted"), "real_value": prices.total(lines, qty="real"),
            "n_proxies": sum(l["qty_proxy"] for l in lines)}


def _deck_context(deck: sqlite3.Row, readonly: bool = False) -> dict:
    """Slots filtered, grouped and sorted for the deck page (owner and shared views).
    Filters only narrow the card list: ``st`` and the curve cover the whole deck."""
    sort = request.args.get("sort", "name")
    keys = {"name": lambda s: s["name"].lower(), "cost": lambda s: (s["cmc"] or 0, s["name"].lower()),
            "qty": lambda s: (s["qty_wanted"], s["name"].lower()),
            "tags": lambda s: (not s["tags"], [t.lower() for t in s["tags"]], s["name"].lower())}
    key = keys.get(sort.lstrip("-"), keys["name"])
    st = deckplan.state(g.db, deck, counts=True)
    slots = decks.with_tags(g.db, deck["id"], st["slots"])
    has_tags = any(s["tags"] for s in slots)
    group = "tag" if has_tags and request.args.get("group") == "tag" else "type"
    f = queries.DeckFilter.from_args(request.args)
    if readonly:
        f.status = ""   # what's physically in someone's deck isn't part of the shared view
    shown = [s for s in slots if f.matches(s)]
    boards = {b: [s for s in shown if s["board"] == b] for b in decks.BOARDS}
    return dict(
        deck=deck, slots=slots, sort=sort, st=st, f=f, shown=shown, has_tags=has_tags, group=group,
        facets=queries.stock_facets(slots),
        groups=[(g_, rows[::-1] if sort.startswith("-") else rows)
                for g_, rows in (decks.grouped_by_tag if group == "tag" else decks.grouped)(boards["main"], key)],
        main_slots=boards["main"],
        others={b: sorted(boards[b], key=key, reverse=sort.startswith("-"))
                for b in ("commander", "side", "maybe")},
        curve=decks.mana_curve([s for s in slots if s["board"] in ("main", "commander")]),
    )


def _filtered_stock(location_id: int) -> dict:
    """A location's stock, sorted and filtered by the request args, plus filter choices."""
    rows = queries.location_stock(g.db, location_id, request.args.get("sort", "name"))
    f = queries.StockFilter.from_args(request.args)
    return dict(stock=[r for r in rows if f.matches(r)], all_lines=len(rows),
                all_copies=sum(r["qty"] for r in rows), f=f, facets=queries.stock_facets(rows))


def _admin_only() -> None:
    if not g.user["is_admin"]:
        abort(403)


def _sync_once(db_path: str, force: bool = False, only_if_due: bool = False) -> None:
    """One Scryfall sync from a background thread. Never raises: a failed sync is
    logged and recorded in ``meta`` by ``scryfall.sync``; anything else is logged here."""
    try:
        conn = db.connect(db_path)
    except Exception:
        log.exception("Scryfall sync: can't open the database")
        return
    try:
        if only_if_due and not scryfall.needs_sync(conn):
            return
        log.info("Scryfall sync started%s", " (forced)" if force else "")
        log.info("Scryfall sync: %s", scryfall.sync(conn, force=force))
    except scryfall.SyncFailed:
        pass  # already logged with its traceback by scryfall.sync
    except Exception:
        log.exception("Scryfall sync check failed")
    finally:
        conn.close()


def _run_sync_in_background(db_path: str, force: bool) -> None:
    threading.Thread(target=_sync_once, args=(db_path, force), name="scryfall-sync", daemon=True).start()


def _start_auto_sync(db_path: str) -> None:
    """Sync on first run, then re-check hourly and sync when the cache is a day old."""

    def loop() -> None:
        while True:
            _sync_once(db_path, only_if_due=True)
            time.sleep(3600)

    threading.Thread(target=loop, name="scryfall-auto-sync", daemon=True).start()


# --------------------------------------------------------------------------- routes

def _register_routes(app: Flask) -> None:

    @app.get("/")
    def index():
        conn = g.db
        return render_template(
            "index.html",
            totals=queries.totals(conn, _uid()),
            value=prices.stock_value(conn, _uid()),
            locs=locations.list_all(conn, _uid()),
            decks=[(d, deckplan.status(deckplan.state(conn, d))) for d in decks.list_all(conn, _uid())],
            sync_status=db.get_meta(conn, "sync_status", "never run"),
            last_sync_at=db.get_meta(conn, "last_sync_at"),
        )

    # ---- collection browser

    @app.get("/collection")
    def collection():
        conn = g.db
        f = queries.CollectionFilter.from_args(request.args)
        rows, total, lines = queries.collection(conn, f, _uid())
        return render_template(
            "collection.html", rows=rows, total=total, f=f, facets=queries.stock_facets(lines),
            all_cards=len({r["card_key"] for r in lines}),
            locs=locations.list_all(conn, _uid()), page_size=queries.PAGE_SIZE,
        )

    @app.get("/card/<card_key>")
    def card(card_key: str):
        conn = g.db
        printings = queries.card_printings(conn, card_key)
        if not printings:
            abort(404)
        stock = queries.card_stock(conn, card_key, _uid())
        selected = request.args.get("printing")
        shown = next((p for p in printings if p["scryfall_id"] == selected), None)
        if shown is None and stock:
            shown = next(p for p in printings if p["scryfall_id"] == stock[0]["printing_id"])
        if shown is None:  # the printing adding would pick: a free copy, else the newest regular one
            key = importer.default_key(conn, printings, owner=_uid())
            shown = next((p for p in printings if p["scryfall_id"] == key.printing_id), printings[0])
        return render_template(
            "card.html", printings=printings, stock=stock, shown=shown,
            finish=importer.default_finish(shown),
            price=prices.of(conn, [(shown["scryfall_id"], "nonfoil"), (shown["scryfall_id"], "foil")]),
            card_key=card_key, locs=_manual_locations(conn),
            history=queries.history(conn, _uid(), card_key=card_key)[:20],
            others=queries.shared_stock(conn, card_key, _uid()),
            my_decks=decks.list_all(conn, _uid()),
            my_wishes=[w for w in wishlist.lines(conn, _uid()) if w["card_key"] == card_key],
            wanted_by=wishlist.wanted_by(conn, card_key, _uid()),
        )

    # ---- adding cards

    @app.get("/add")
    def add():
        """Card search (phase 3), with add (ticked or per row) to a location or deck; ?deck=<id>
        preselects that deck; ?go=1 is the nav box's jump-to-card."""
        q = request.args.get("q", "").strip()
        name, syntax, excluded, ignored = queries.parse_syntax(q)
        if request.args.get("go") and not (syntax or excluded):  # nav search: straight to an unambiguous card
            results = queries.search_cards(g.db, q) if q else []
            exact = ([r for r in results if r["name"].lower() == q.lower()]
                     or [r for r in results if r["name"].split(" // ")[0].lower() == q.lower()])
            exact = [r for r in exact if r["layout"] != "art_series"] or exact
            hit = exact[0] if len(exact) == 1 else results[0] if len(results) == 1 else None
            if hit:
                return redirect(url_for("card", card_key=hit["card_key"]))
        f = queries.CardSearch.from_args(request.args)
        target = _my_deck(_int_arg("deck")) if request.args.get("deck") else None
        searched = f.active()
        prefilled = False
        if target and not set(request.args) - {"deck"}:
            # Fresh from a deck: pre-fill the form (commander identity, deck format), search
            # only once it's submitted, so the user can change the pre-filled fields first.
            identity = decks.commander_identity(g.db, target["id"])
            if identity:
                f.colors, f.color_mode, f.color_field = identity, "atmost", "identity"
            f.format = target["format"] if target["format"] in queries.FORMATS else ""
            prefilled = f.active()
        cards, total = queries.search(g.db, f, _uid()) if searched else ([], 0)
        selected = (f"deck:{target['id']}" if target
                    else session.get("add_target") or f"loc:{session.get('last_location')}")
        return render_template("add.html", f=f, cards=cards, total=total, target=target,
                               searched=searched, prefilled=prefilled, ignored=ignored,
                               in_deck=decks.card_counts(g.db, target["id"]) if target else {},
                               page_size=queries.SEARCH_PAGE, locs=_manual_locations(g.db),
                               my_decks=decks.list_all(g.db, _uid()), selected=selected)

    @app.post("/add/selected")
    def add_selected():
        """Add ticked search results (or one row's ``only`` button) in their default printing
        (free owned, else newest paper) to ``target``: ``loc:<id>`` acquires copies (one batch),
        ``deck:<id>`` adds slots on ``board``. Quantities come from ``qty:<card_key>``."""
        conn = g.db
        f = request.form
        back = _back(url_for("add"))
        kind, _, tid = f.get("target", "").partition(":")
        try:
            tid = int(tid)
        except ValueError:
            abort(404)
        if kind == "loc":
            loc = _my_location(tid)
            if loc["type"] == "deck":
                abort(404)
            where = loc["name"]
        elif kind == "deck":
            deck = _my_deck(tid)
            board = f.get("board", "main")
            where = f"{deck['name']} ({decks.BOARD_NAMES.get(board, board)})"
        else:
            abort(404)
        picked = [f["only"]] if f.get("only") else list(dict.fromkeys(f.getlist("pick")))
        try:
            if not picked:
                raise LedgerError("Tick the cards to add first.")
            items = []
            for card_key in picked:
                printings = queries.card_printings(conn, card_key)
                if not printings:
                    raise LedgerError("unknown card")
                qty = _form_qty(f"qty:{card_key}")
                if qty <= 0:
                    raise LedgerError("quantity must be positive")
                key = importer.default_key(conn, printings, owner=_uid())
                items.append((next(p for p in printings if p["scryfall_id"] == key.printing_id), key, qty))
            batch = None
            if kind == "loc":
                batch = ledger.acquire_many(conn, tid, [(k, q) for _, k, q in items], reason="acquire")
                _remember_location(tid)
            else:
                with db.transaction(conn):
                    for _, key, qty in items:
                        decks.add_slot(conn, tid, key, board, qty)
                session["last_deck"] = tid
            session["add_target"] = f"{kind}:{tid}"
            if len(items) == 1:
                p, key, qty = items[0]
                what = (f"{qty}× {p['name']} ({p['set_code'].upper()} #{p['collector_number']}"
                        f"{', ' + key.finish if key.finish != 'nonfoil' else ''})")
            else:
                what = f"{sum(q for _, _, q in items)} copies of {len(items)} cards"
            _done(f"Added {what} to {where}.", batch)
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(back)

    @app.post("/undo")
    def undo():
        batch = request.form.get("batch", "")
        if ledger.batch_owners(g.db, batch) != {_uid()}:
            abort(404)
        try:
            ledger.undo(g.db, batch)
            flash("Undone.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_back(url_for("history")))

    @app.post("/stock/acquire")
    def stock_acquire():
        conn = g.db
        key = _form_key()
        try:
            loc = _my_location_arg("location_id")
            qty = _form_qty()
            batch = ledger.acquire(conn, loc, key, qty, note=request.form.get("note", "").strip())
            _remember_location(loc)
            _done(f"Added {qty} cop{'y' if qty == 1 else 'ies'}.", batch)
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_back(url_for("collection")))

    # ---- moving / adjusting / removing existing stock

    @app.post("/stock/move")
    def stock_move():
        conn = g.db
        key = _form_key()
        try:
            src, dst = _my_location_arg("from_id"), _my_location_arg("to_id")
            qty = _form_qty()
            batch = ledger.move(conn, src, dst, key, qty, note=request.form.get("note", "").strip())
            _done(f"Moved {qty}.", batch)
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_back(url_for("collection")))

    @app.post("/stock/adjust")
    def stock_adjust():
        conn = g.db
        key = _form_key()
        try:
            loc = _my_location_arg("location_id")
            qty = _form_qty()
            batch = ledger.adjust(conn, loc, key, qty, note=request.form.get("note", "").strip())
            if batch:
                _done(f"Count set to {qty}.", batch)
            else:
                flash("Count unchanged.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_back(url_for("collection")))

    @app.post("/stock/sell")
    def stock_sell():
        conn = g.db
        key = _form_key()
        try:
            loc = _my_location_arg("location_id")
            qty = _form_qty()
            batch = ledger.sell(conn, loc, key, qty, note=request.form.get("note", "").strip())
            _done(f"Removed {qty} from the collection.", batch)
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_back(url_for("collection")))

    # ---- locations

    @app.get("/locations")
    def locations_list():
        return render_template(
            "locations.html", locs=locations.list_all(g.db, _uid()),
            archived=locations.list_all(g.db, _uid(), archived=True),
        )

    @app.post("/locations")
    def locations_create():
        f = request.form
        try:
            loc_id = locations.create(g.db, f.get("name", ""), f.get("type", ""), f.get("notes", ""),
                                      owner=_uid())
            flash("Location created.", "ok")
            return redirect(url_for("location_view", location_id=loc_id))
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("locations_list"))

    @app.get("/locations/<int:location_id>")
    def location_view(location_id: int):
        conn = g.db
        loc = locations.get(conn, location_id)
        if loc is None or not locations.can_view(loc, _uid()):
            abort(404)
        if loc["owner_id"] != _uid():  # someone else's shared location: read-only
            return _render_shared(loc)
        deck = decks.by_location(conn, location_id)
        if deck:  # a deck's location is shown as part of the deck (PLAN.md § Decks in the UI)
            return redirect(url_for("deck_view", deck_id=deck["id"]) + "#contents")
        # lines a paste couldn't match: shown (prefilled) once, on this location's page
        paste = session.pop("paste") if (session.get("paste") or {}).get("loc") == location_id else None
        return render_template(
            "location.html", loc=loc, **_filtered_stock(location_id),
            tick_all=request.args.get("all") == "1",
            paste=paste, value=prices.stock_value(conn, _uid(), location_id),
            locs=_manual_locations(conn), has_history=locations.has_history(conn, location_id),
            history=queries.history(conn, _uid(), location_id=location_id)[:20],
        )

    @app.post("/locations/<int:location_id>/move-selected")
    def location_move_selected(location_id: int):
        conn = g.db
        _my_location(location_id)
        back = _back(url_for("location_view", location_id=location_id))
        try:
            dst = _my_location_arg("to_id")
            items = []
            for row in request.form.getlist("row"):
                parts = row.split("|")
                if len(parts) != 4:
                    raise LedgerError("bad selection")
                key = StockKey(*parts)
                qty = ledger.qty_at(conn, location_id, key)
                if qty:
                    items.append((key, qty))
            batch = ledger.move_many(conn, location_id, dst, items)
            _done(f"Moved {sum(q for _, q in items)} copies ({len(items)} lines) to "
                  f"{locations.get(conn, dst)['name']}.", batch)
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(back)

    @app.post("/locations/<int:location_id>/paste")
    def location_paste(location_id: int):
        conn = g.db
        _my_location(location_id)
        session.pop("paste", None)
        try:
            batch, added, left = importer.paste_into(conn, location_id, request.form.get("text", ""))
            if added:
                _remember_location(location_id)
                _done(f"Added {added} cop{'y' if added == 1 else 'ies'}.", batch)
            if left:
                # kept in the (cookie) session for the next page view, so keep it small
                session["paste"] = {"loc": location_id, "text": "\n".join(r for r, _ in left)[:1500],
                                    "problems": [f"{r}: {p}"[:120] for r, p in left][:10]}
                flash(f"{len(left)} line(s) didn't match; they are back in the box below.", "error")
            elif not added:
                flash("Nothing to add.", "error")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("location_view", location_id=location_id) + "#paste")

    @app.post("/locations/<int:location_id>/edit")
    def location_edit(location_id: int):
        f = request.form
        _my_location(location_id)
        try:
            locations.update(g.db, location_id, f.get("name", ""), f.get("type", ""), f.get("notes", ""))
            flash("Location saved.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("location_view", location_id=location_id))

    @app.post("/locations/<int:location_id>/archive")
    def location_archive(location_id: int):
        _my_location(location_id)
        archive = request.form.get("archived") == "1"
        try:
            locations.set_archived(g.db, location_id, archive)
            flash("Location archived." if archive else "Location restored.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("location_view", location_id=location_id))

    @app.post("/locations/<int:location_id>/delete")
    def location_delete(location_id: int):
        _my_location(location_id)
        try:
            locations.delete(g.db, location_id)
            flash("Location deleted.", "ok")
            return redirect(url_for("locations_list"))
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("location_view", location_id=location_id))

    # ---- import

    @app.get("/import")
    def import_index():
        conn = g.db
        locs = _manual_locations(conn)
        return render_template(
            "import.html", imports=importer.list_imports(conn, _uid()), locs=locs,
            has_unsorted=any(l["name"].lower() == UNSORTED.lower() for l in locs),
            unsorted=UNSORTED,
        )

    @app.post("/import/collection")
    def import_collection():
        conn = g.db
        upload = request.files.get("file")
        if request.form.get("location_id") != "new":
            _my_location(_int_arg("location_id"))   # someone else's location: not found
        try:
            if not upload or not upload.filename:
                raise LedgerError("choose a CSV file")
            data = upload.read()
            if request.form.get("location_id") == "new":
                loc_id = locations.unsorted(conn, owner=_uid())
            else:
                loc_id = _my_location_arg("location_id")
            import_id = importer.import_collection(conn, data, loc_id, filename=upload.filename)
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("import_index"))
        imp = importer.get_import(conn, import_id)
        flash(f"Imported {imp['imported']} copies into {imp['location_name']}."
              + (f" {imp['open']} line(s) need a decision below." if imp["open"] else ""), "ok")
        return redirect(url_for("import_view", import_id=import_id))

    @app.post("/import/deck")
    def import_deck():
        conn = g.db
        f = request.form
        upload = request.files.get("file")
        text, filename = f.get("text", ""), ""
        try:
            if upload and upload.filename:
                filename = upload.filename
                try:
                    text = upload.read().decode("utf-8-sig")
                except UnicodeDecodeError:
                    raise LedgerError("the file is not UTF-8 text") from None
            if not text.strip():
                raise LedgerError("paste a deck list or choose a file")
            name = f.get("name", "").strip() or os.path.splitext(filename)[0]
            with db.transaction(conn):
                import_id = importer.import_deck(
                    conn, text, name, f.get("format", ""), f.get("after_blank", "commander"),
                    filename=filename, owner=_uid(),
                )
                imp = importer.get_import(conn, import_id)
                built = deckplan.mark_built(conn, decks.get(conn, imp["deck_id"]))[1] if f.get("built") else None
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("import_index"))
        imp = importer.get_import(conn, import_id)
        cmd = decks.commander_names(conn, imp["deck_id"])
        flash(f"Created deck {imp['deck_name']} with {imp['imported']} cards"
              + (f" (marked as built: {built} added to your collection, in the deck)" if built is not None else "")
              + (f"; commander: {' & '.join(cmd)}." if cmd else "; no commander.")
              + (f" {imp['open']} line(s) need a decision below." if imp["open"] else ""), "ok")
        return redirect(url_for("import_view", import_id=import_id))

    @app.get("/import/<int:import_id>")
    def import_view(import_id: int):
        conn = g.db
        imp = _my_import(import_id)
        return render_template(
            "import_view.html", imp=imp, rows=importer.unresolved(conn, import_id),
            commanders=decks.commander_names(conn, imp["deck_id"]) if imp["deck_id"] else [],
        )

    @app.get("/import/line/<int:uid>")
    def import_fix(uid: int):
        conn = g.db
        u, imp = _my_unresolved(uid)
        q = request.args.get("q", u["name"]).strip()
        card_key = request.args.get("card")
        return render_template(
            "import_fix.html", u=u, imp=imp, q=q,
            results=queries.search_cards(conn, q) if q and not card_key else [],
            printings=queries.card_printings(conn, card_key) if card_key else [],
            card_key=card_key,
        )

    @app.post("/import/line/<int:uid>/fix")
    def import_fix_post(uid: int):
        conn = g.db
        u, _ = _my_unresolved(uid)
        try:
            importer.fix(conn, uid, _form_key(), _form_qty())
            flash("Line fixed.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("import_fix", uid=uid))
        return redirect(url_for("import_view", import_id=u["import_id"]))

    @app.post("/import/line/<int:uid>/dismiss")
    def import_dismiss(uid: int):
        conn = g.db
        u, _ = _my_unresolved(uid)
        try:
            importer.dismiss(conn, uid)
            flash("Line dismissed.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("import_view", import_id=u["import_id"]))

    # ---- decks (phase 4: editor, derived state, pull / return lists)

    @app.get("/decks")
    def decks_list():
        conn = g.db
        rows = [(d, deckplan.status(deckplan.state(conn, d))) for d in decks.list_all(conn, _uid())]
        return render_template("decks.html", decks=rows)

    @app.post("/decks")
    def deck_create():
        f = request.form
        try:
            deck_id = decks.create(g.db, f.get("name", ""), f.get("format", ""), owner=_uid())
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("decks_list"))
        flash("Deck created. Add cards from the search or paste a list.", "ok")
        return redirect(url_for("deck_view", deck_id=deck_id))

    @app.get("/decks/<int:deck_id>")
    def deck_view(deck_id: int):
        conn = g.db
        deck = decks.get(conn, deck_id)
        loc = locations.get(conn, deck["location_id"]) if deck else None
        if not locations.can_view(loc, _uid()):
            abort(404)
        if loc["owner_id"] != _uid():
            return _render_shared(loc)
        session["last_deck"] = deck_id  # card pages offer this deck first
        ctx = _deck_context(deck)
        return render_template(
            "deck.html", **ctx, loc=loc, readonly=False,
            paste=session.pop("paste") if (session.get("paste") or {}).get("deck") == deck_id else None,
            status=deckplan.status(ctx["st"]),
            stats=deckplan.analysis(ctx["st"], deck),
            **_deck_values(conn, ctx["slots"]),
            short_value=prices.total(prices.for_lines(conn, [s for s in ctx["slots"] if s["short"]]), qty="short"),
            contents=deckplan.deck_stock(conn, deck["location_id"]),
            history=queries.history(conn, _uid(), location_id=deck["location_id"])[:20],
        )

    @app.get("/decks/<int:deck_id>/manage")
    def deck_manage(deck_id: int):
        """Deck settings, sharing, export and delete: kept off the deck page."""
        conn = g.db
        deck = _my_deck(deck_id)
        imp = conn.execute("SELECT id FROM imports WHERE deck_id = ?", (deck_id,)).fetchone()
        return render_template(
            "deck_manage.html", deck=deck, loc=locations.get(conn, deck["location_id"]),
            import_id=imp["id"] if imp else None,
            st=deckplan.state(conn, deck), deletable=not locations.has_history(conn, deck["location_id"]),
        )

    @app.post("/decks/<int:deck_id>/edit")
    def deck_edit(deck_id: int):
        _my_deck(deck_id)
        f = request.form
        try:
            decks.update(g.db, deck_id, f.get("name", ""), f.get("format", ""), f.get("notes", ""))
            flash("Deck saved.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("deck_manage", deck_id=deck_id))

    @app.route("/decks/<int:deck_id>/slot", methods=["GET", "POST"])
    def deck_slot(deck_id: int):
        """Edit one slot: qty, proxies, board, printing, finish (or remove it)."""
        conn = g.db
        deck = _my_deck(deck_id)
        sid = request.values.get("slot", "")
        slot = decks.get_slot(conn, deck_id, sid)
        if slot is None:
            abort(404)
        if request.method == "POST":
            f = request.form
            try:
                qty = 0 if f.get("remove") else _form_qty()
                with db.transaction(conn):   # a bad tag saves nothing
                    decks.edit_slot(conn, deck_id, sid, qty=qty, proxy=_form_qty("proxy") if qty else 0,
                                    board=f.get("board", slot["board"]),
                                    printing_id=f.get("printing_id") or None, finish=f.get("finish") or None)
                    if qty and "tags" in f:
                        decks.set_tags(conn, deck_id, decks.card_key(conn, slot["printing_id"]), f["tags"])
                flash("Slot removed." if not qty else "Slot saved.", "ok")
                return redirect(url_for("deck_view", deck_id=deck_id))
            except LedgerError as e:
                flash(str(e), "error")
                return redirect(url_for("deck_slot", deck_id=deck_id, slot=sid))
        p = conn.execute("SELECT * FROM printings WHERE scryfall_id = ?", (slot["printing_id"],)).fetchone()
        card_key = p["oracle_id"] or p["scryfall_id"]
        counts = {(r["printing_id"], r["finish"]): r for r in conn.execute(
            """SELECT s.printing_id, s.finish, SUM(s.qty) AS owned,
                      SUM(CASE WHEN l.type <> 'deck' THEN s.qty ELSE 0 END) AS free
                 FROM stock s JOIN locations l ON l.id = s.location_id
                 JOIN printings p ON p.scryfall_id = s.printing_id
                WHERE l.owner_id = ? AND COALESCE(p.oracle_id, p.scryfall_id) = ?
                GROUP BY s.printing_id, s.finish""", (_uid(), card_key))}
        return render_template("deck_slot.html", deck=deck, slot=slot, sid=sid, p=p, card_key=card_key,
                               tags=decks.tags(conn, deck_id).get(card_key, []),
                               deck_tags=decks.tag_names(conn, deck_id),
                               printings=queries.card_printings(conn, card_key), counts=counts,
                               copies=queries.card_stock(conn, card_key, _uid()))

    # ---- deck edit mode (?edit=1): one-click -1 / +1 / remove, and "put it back"

    def _deck_back(deck_id: int) -> str:
        return _back(url_for("deck_view", deck_id=deck_id, edit=1))

    def _removed(deck: sqlite3.Row, slot: dict) -> None:
        """Flash "Removed ..." with a Put it back button (the slot travels in the message:
        printing, finish, board and counts, nothing private)."""
        p = g.db.execute("SELECT name FROM printings WHERE scryfall_id = ?", (slot["printing_id"],)).fetchone()
        in_deck = g.db.execute(
            "SELECT COALESCE(SUM(qty), 0) FROM stock WHERE location_id = ? AND printing_id = ? AND finish = ?",
            (deck["location_id"], slot["printing_id"], slot["finish"])).fetchone()[0]
        flash(json.dumps({"deck": deck["id"], "printing_id": slot["printing_id"], "finish": slot["finish"],
                          "board": slot["board"], "qty": slot["qty_wanted"], "proxy": slot["qty_proxy"],
                          "name": p["name"] if p else "card", "in_deck": in_deck}), "putback")

    @app.post("/decks/<int:deck_id>/slot/step")
    def deck_slot_step(deck_id: int):
        deck = _my_deck(deck_id)
        delta = {"1": 1, "-1": -1}.get(request.form.get("delta", ""), 0)
        try:
            removed = decks.step_slot(g.db, deck_id, request.form.get("slot", ""), delta)
            if removed:
                _removed(deck, removed)
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_deck_back(deck_id))

    @app.post("/decks/<int:deck_id>/slot/remove")
    def deck_slot_remove(deck_id: int):
        deck = _my_deck(deck_id)
        try:
            _removed(deck, decks.remove_slot(g.db, deck_id, request.form.get("slot", "")))
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_deck_back(deck_id))

    @app.post("/decks/<int:deck_id>/slot/restore")
    def deck_slot_restore(deck_id: int):
        """Put back a card removed in edit mode (merges if it was re-added meanwhile)."""
        _my_deck(deck_id)
        f = request.form
        try:
            decks.add_slot(g.db, deck_id, StockKey(f.get("printing_id", ""), f.get("finish", "nonfoil")),
                           f.get("board", "main"), _form_qty(), _form_qty("proxy"))
            flash("Put back.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_deck_back(deck_id))

    @app.post("/decks/add-card")
    def deck_add_card():
        """Add a card to a deck (``deck_id`` field): a given printing (card page) or the
        default one (search)."""
        conn = g.db
        deck_id = _int_arg("deck_id")
        if deck_id is None:
            abort(404)
        deck = _my_deck(deck_id)
        f = request.form
        try:
            qty = _form_qty()
            if f.get("printing_id"):
                key = StockKey(f["printing_id"], f.get("finish", "nonfoil"))
            else:
                printings = queries.card_printings(conn, f.get("card_key", ""))
                if not printings:
                    raise LedgerError("unknown card")
                key = importer.default_key(conn, printings, owner=_uid())
            decks.add_slot(conn, deck_id, key, f.get("board", "main"), qty)
            p = conn.execute("SELECT name, set_code, collector_number FROM printings WHERE scryfall_id = ?",
                             (key.printing_id,)).fetchone()
            session["last_deck"] = deck_id
            flash(f"Added {qty}× {p['name']} ({p['set_code'].upper()} #{p['collector_number']}"
                  f"{', ' + key.finish if key.finish != 'nonfoil' else ''}) to {deck['name']}"
                  f" ({decks.BOARD_NAMES.get(f.get('board', 'main'), '')}).", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_back(url_for("deck_view", deck_id=deck_id)))

    @app.post("/decks/<int:deck_id>/paste")
    def deck_paste(deck_id: int):
        _my_deck(deck_id)
        session.pop("paste", None)
        try:
            added, left = importer.paste_into_deck(g.db, deck_id, request.form.get("text", ""),
                                                   request.form.get("board", "main"), owner=_uid())
            if added:
                flash(f"Added {added} card{'' if added == 1 else 's'} to the deck.", "ok")
            if left:
                session["paste"] = {"deck": deck_id, "text": "\n".join(r for r, _ in left)[:1500],
                                    "problems": [f"{r}: {p}"[:120] for r, p in left][:10]}
                flash(f"{len(left)} line(s) didn't match; they are back in the box below.", "error")
            elif not added:
                flash("Nothing to add.", "error")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("deck_view", deck_id=deck_id) + "#paste")

    def _pull_page(deck_ids, deck=None):
        lines, shortfalls = deckplan.pull_plan(g.db, _uid(), deck_ids)
        return render_template("pull.html", deck=deck, lines=lines, shortfalls=shortfalls)

    def _pull_post(deck_ids, back: str):
        selected = None if request.form.get("all") else set(request.form.getlist("line"))
        try:
            batch, n = deckplan.confirm_pulls(g.db, _uid(), selected, deck_ids)
            _done(f"Pulled {n} card{'' if n == 1 else 's'}.", batch)
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(back)

    @app.get("/pull")
    def pull_all():
        return _pull_page(None)

    @app.post("/pull")
    def pull_all_post():
        return _pull_post(None, url_for("pull_all"))

    @app.get("/decks/<int:deck_id>/pull")
    def deck_pull(deck_id: int):
        return _pull_page([deck_id], _my_deck(deck_id))

    @app.post("/decks/<int:deck_id>/pull")
    def deck_pull_post(deck_id: int):
        _my_deck(deck_id)
        return _pull_post([deck_id], url_for("deck_pull", deck_id=deck_id))

    @app.post("/decks/<int:deck_id>/retarget")
    def deck_retarget(deck_id: int):
        """Switch (part of) a short slot to another printing of the card."""
        _my_deck(deck_id)
        f = request.form
        if decks.get_slot(g.db, deck_id, f.get("slot", "")) is None:
            abort(404)
        try:
            decks.retarget(g.db, deck_id, f["slot"], StockKey(f.get("printing_id", ""), f.get("finish", "nonfoil")),
                           _form_qty())
            flash("Slot switched to that printing.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_back(url_for("deck_pull", deck_id=deck_id)))

    @app.get("/decks/<int:deck_id>/return")
    def deck_return(deck_id: int):
        conn = g.db
        deck = _my_deck(deck_id)
        return render_template("return.html", deck=deck, lines=deckplan.return_plan(conn, deck),
                               locs=_manual_locations(conn), unsorted=UNSORTED)

    @app.post("/decks/<int:deck_id>/return")
    def deck_return_post(deck_id: int):
        deck = _my_deck(deck_id)
        f = request.form
        picked = None if f.get("all") else set(f.getlist("line"))
        choices = {}
        for name, value in f.items():
            if not name.startswith("to:"):
                continue
            line_id = name[3:]
            if picked is not None and line_id not in picked:
                continue
            choices[line_id] = "unsorted" if value == "unsorted" else _my_location(_int_arg(name))["id"]
        try:
            batch, n = deckplan.confirm_returns(g.db, deck, choices, owner=_uid())
            _done(f"Returned {n} card{'' if n == 1 else 's'}.", batch)
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("deck_return", deck_id=deck_id))

    @app.post("/decks/<int:deck_id>/build")
    def deck_build(deck_id: int):
        """Mark as built: the deck's short cards join the collection as new copies, in the deck."""
        deck = _my_deck(deck_id)
        try:
            batch, n = deckplan.mark_built(g.db, deck)
            if n:
                _done(f"Added {n} card{'' if n == 1 else 's'} to your collection, in {deck['name']}.", batch)
            else:
                flash("Nothing to add: the deck isn't short of anything (proxies count).", "error")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("deck_view", deck_id=deck_id))

    # ---- shortfalls (phase 5): buy list, exports, proxies

    def _text_download(text: str, filename: str, fmt: str):
        """A list as text: shown in the browser, or downloaded with ?download=1."""
        mimetype = "text/csv" if fmt == "csv" else "text/plain"
        resp = app.response_class(text, mimetype=mimetype)
        if request.args.get("download"):
            safe = re.sub(r"[^\w .-]", "", filename, flags=re.ASCII).strip() or "list"
            resp.headers["Content-Disposition"] = f'attachment; filename="{safe}.{"csv" if fmt == "csv" else "txt"}"'
        return resp

    def _export_format() -> str:
        fmt = request.args.get("format", "moxfield")
        if fmt not in exports.FORMATS:
            abort(404)
        return fmt

    def _buy_lines() -> list[dict]:
        lines = prices.for_lines(g.db, deckplan.buy_list(g.db, _uid()))
        return [l for l in lines if not l["alt_free"]] if request.args.get("hide_alt") else lines

    @app.get("/buy")
    def buy_list():
        lines = _buy_lines()
        fmt = request.args.get("format", "moxfield")
        fmt = fmt if fmt in exports.FORMATS else "moxfield"
        return render_template("buy.html", lines=lines, fmt=fmt, text=exports.render(lines, fmt),
                               value=prices.total(lines),
                               hide_alt=bool(request.args.get("hide_alt")))

    @app.get("/buy/export")
    def buy_export():
        fmt = _export_format()
        return _text_download(exports.render(_buy_lines(), fmt), "buy-list", fmt)

    @app.get("/decks/<int:deck_id>/export")
    def deck_export(deck_id: int):
        """The deck's list (``what=list``, by board) or its proxies (``what=proxies``)."""
        deck = _my_deck(deck_id)
        fmt = _export_format()
        slots = decks.slots(g.db, deck_id)
        if request.args.get("what") == "proxies":
            items = [{**dict(s), "qty": s["qty_proxy"]} for s in slots if s["qty_proxy"]]
            return _text_download(exports.render(items, fmt), f"{deck['name']} proxies", fmt)
        items = [{**dict(s), "qty": s["qty_wanted"]} for s in slots]
        return _text_download(exports.render(items, fmt, boards=True), deck["name"], fmt)

    @app.post("/decks/<int:deck_id>/proxy-short")
    def deck_proxy_short(deck_id: int):
        deck = _my_deck(deck_id)
        n = deckplan.proxy_short(g.db, deck)
        flash(f"Marked {n} short card{'' if n == 1 else 's'} as proxies." if n else "Nothing is short.",
              "ok" if n else "error")
        return redirect(url_for("deck_view", deck_id=deck_id))

    # ---- wishlist (separate from decks and the buy list)

    def _wishlist_page(owner: int, readonly: bool = False, anonymous: bool = False):
        lines = prices.for_lines(g.db, wishlist.lines(g.db, owner))
        fmt = request.args.get("format", "moxfield")
        fmt = fmt if fmt in exports.FORMATS else "moxfield"
        return render_template(
            "wishlist.html", lines=lines, fmt=fmt, text="" if readonly else exports.render(lines, fmt), readonly=readonly,
            anonymous=anonymous, owner=users.get(g.db, owner), share=wishlist.settings(g.db, owner),
            value=prices.total(lines),
        )

    @app.get("/wishlist")
    def wishlist_view():
        return _wishlist_page(_uid())

    @app.get("/wishlist/export")
    def wishlist_export():
        fmt = _export_format()
        return _text_download(exports.render(wishlist.lines(g.db, _uid()), fmt), "wishlist", fmt)

    @app.post("/wishlist/add")
    def wishlist_add():
        f = request.form
        try:
            wishlist.add(g.db, f.get("card_key", ""), _form_qty(), f.get("printing_id"), f.get("finish"),
                         f.get("note", ""), owner=_uid())
            flash("Added to your wishlist.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(_back(url_for("wishlist_view")))

    @app.post("/wishlist/paste")
    def wishlist_paste():
        try:
            added, left = wishlist.paste(g.db, request.form.get("text", ""), owner=_uid())
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("wishlist_view"))
        if added:
            flash(f"Added {added} card{'' if added == 1 else 's'} to your wishlist.", "ok")
        for raw, problem in left[:20]:
            flash(f"Skipped {raw!r}: {problem}", "error")
        if not added and not left:
            flash("Nothing to add.", "error")
        return redirect(url_for("wishlist_view"))

    @app.get("/wishlist/<int:wish_id>")
    def wishlist_line(wish_id: int):
        w = _my_wish(wish_id)
        conn = g.db
        printings = queries.card_printings(conn, w["card_key"])
        default = importer.default_key(conn, printings, w["finish"], owner=_uid())
        got_printing = w["printing_id"] or (default.printing_id if default else printings[0]["scryfall_id"])
        if w["finish"]:
            got_finish = w["finish"]
        elif default and default.printing_id == got_printing:
            got_finish = default.finish
        else:
            got_finish = importer.default_finish(next(p for p in printings if p["scryfall_id"] == got_printing))
        return render_template(
            "wish.html", w=wishlist.lines(conn, _uid(), wish_id)[0], printings=printings,
            got_printing=got_printing, got_finish=got_finish, locs=_manual_locations(conn),
            unsorted=UNSORTED,
        )

    @app.post("/wishlist/<int:wish_id>/edit")
    def wishlist_edit(wish_id: int):
        _my_wish(wish_id)
        f = request.form
        try:
            qty = _form_qty()
            wishlist.update(g.db, wish_id, qty, f.get("printing_id"), f.get("finish"), f.get("note", ""))
            flash("Removed from your wishlist." if qty == 0 else "Wishlist line saved.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("wishlist_line", wish_id=wish_id))
        return redirect(url_for("wishlist_view"))

    @app.post("/wishlist/<int:wish_id>/remove")
    def wishlist_remove(wish_id: int):
        _my_wish(wish_id)
        wishlist.remove(g.db, wish_id)
        flash("Removed from your wishlist.", "ok")
        return redirect(_back(url_for("wishlist_view")))

    @app.post("/wishlist/<int:wish_id>/got")
    def wishlist_got(wish_id: int):
        _my_wish(wish_id)
        conn = g.db
        try:
            loc = (_my_location_arg("location_id") if request.form.get("location_id")
                   else locations.unsorted(conn, owner=_uid()))
            qty = _form_qty()
            batch = wishlist.got(conn, wish_id, loc, _form_key(), qty)
            _remember_location(loc)
            _done(f"Added {qty} cop{'y' if qty == 1 else 'ies'} to {locations.get(conn, loc)['name']} "
                  "and took them off your wishlist (undo removes the copies, not the wish).", batch)
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("wishlist_line", wish_id=wish_id))
        return redirect(url_for("wishlist_view"))

    @app.post("/wishlist/visibility")
    def wishlist_visibility():
        try:
            wishlist.set_visibility(g.db, _uid(), request.form.get("visibility", ""),
                                    new_link=request.form.get("new_link") == "1")
            flash("Sharing updated.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("wishlist_view"))

    @app.get("/people/<int:user_id>/wishlist")
    def shared_wishlist(user_id: int):
        if user_id == _uid():
            return redirect(url_for("wishlist_view"))
        if not wishlist.can_view(g.db, user_id, _uid()):
            abort(404)
        return _wishlist_page(user_id, readonly=True)

    @app.get("/w/<token>")
    def shared_wishlist_link(token: str):
        owner = wishlist.by_token(g.db, token)
        if owner is None:
            abort(404)
        return _wishlist_page(owner, readonly=True, anonymous=g.user is None)

    def _render_shared(loc: sqlite3.Row, anonymous: bool = False):
        """Read-only view of a shared location (or deck) for other users / share links."""
        conn = g.db
        owner = users.get(conn, loc["owner_id"])
        deck = decks.by_location(conn, loc["id"])
        if deck:
            return render_template("deck.html", **_deck_context(deck, readonly=True), loc=loc, readonly=True,
                                   owner=owner, anonymous=anonymous)
        return render_template(
            "shared.html", loc=loc, owner=owner, anonymous=anonymous, **_filtered_stock(loc["id"]),
        )

    @app.get("/s/<token>")
    def shared_link(token: str):
        loc = locations.by_token(g.db, token)
        if loc is None or loc["archived"] or loc["owner_disabled"]:
            abort(404)
        return _render_shared(loc, anonymous=g.user is None)

    @app.get("/people")
    def people():
        return render_template("people.html", shared=locations.shared(g.db, _uid()),
                               wishlists=wishlist.shared(g.db, _uid()))

    @app.post("/locations/<int:location_id>/visibility")
    def location_visibility(location_id: int):
        loc = _my_location(location_id)
        try:
            locations.set_visibility(g.db, location_id, request.form.get("visibility", ""),
                                     new_link=request.form.get("new_link") == "1")
            flash("Sharing updated.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        deck = decks.by_location(g.db, loc["id"])
        return redirect(url_for("deck_manage", deck_id=deck["id"]) if deck
                        else url_for("location_view", location_id=location_id))

    # ---- accounts

    @app.route("/login", methods=["GET", "POST"])
    def login():
        conn = g.db
        nxt = safe_next(request.values.get("next"), url_for("index"))
        if request.method == "POST":
            user = users.authenticate(conn, request.form.get("username", ""),
                                      request.form.get("password", ""))
            if user:
                session.clear()  # new session id contents: no fixation, fresh CSRF token
                session["uid"] = user["id"]
                session["pw"] = password_stamp(user)
                log.info("login: %s from %s", user["username"], request.remote_addr)
                return redirect(nxt)
            log.warning("failed login for %r from %s", request.form.get("username", "")[:40],
                        request.remote_addr)
            flash("Wrong username or password.", "error")
        return render_template("login.html", next=nxt, no_users=users.count(conn) == 0)

    @app.post("/logout")
    def logout():
        session.clear()
        flash("Logged out.", "ok")
        return redirect(url_for("login"))

    @app.route("/account", methods=["GET", "POST"])
    def account():
        if request.method == "POST":
            f = request.form
            try:
                if not users.authenticate(g.db, g.user["username"], f.get("current", "")):
                    raise LedgerError("current password is wrong")
                if f.get("new", "") != f.get("repeat", ""):
                    raise LedgerError("the new passwords don't match")
                users.set_password(g.db, _uid(), f.get("new", ""))
                session["pw"] = password_stamp(users.get(g.db, _uid()))   # stay logged in here only
                flash("Password changed.", "ok")
            except LedgerError as e:
                flash(str(e), "error")
            return redirect(url_for("account"))
        return render_template("account.html")

    def _users_page(generated: tuple[str, str] | None = None):
        """The Users page. ``generated`` = (username, password) to show once: it's
        rendered straight into this response, never kept in the (cookie) session."""
        resp = app.make_response(
            render_template("admin_users.html", users=users.list_all(g.db), generated=generated))
        if generated:
            resp.headers["Cache-Control"] = "no-store"   # the password must not land in a cache
        return resp

    @app.route("/admin/users", methods=["GET", "POST"])
    def admin_users():
        _admin_only()
        if request.method == "POST":
            f = request.form
            username = f.get("username", "").strip()
            password = f.get("password", "") or users.generate_password()
            try:
                users.create(g.db, username, password, is_admin=f.get("is_admin") == "1")
            except LedgerError as e:
                flash(str(e), "error")
                return redirect(url_for("admin_users"))
            log.info("admin %s created user %s%s", g.user["username"], username,
                     " (admin)" if f.get("is_admin") == "1" else "")
            if not f.get("password"):
                return _users_page((username, password))
            flash(f"User {username} created.", "ok")
            return redirect(url_for("admin_users"))
        return _users_page()

    def _admin_target(user_id: int) -> sqlite3.Row:
        _admin_only()
        user = users.get(g.db, user_id)
        if user is None:
            abort(404)
        return user

    @app.post("/admin/users/<int:user_id>/password")
    def admin_set_password(user_id: int):
        user = _admin_target(user_id)
        password = request.form.get("password", "") or users.generate_password()
        try:
            users.set_password(g.db, user_id, password)
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("admin_users"))
        if user_id == _uid():   # own password: other sessions end, this one stays
            session["pw"] = password_stamp(users.get(g.db, user_id))
        log.info("admin %s set the password of %s", g.user["username"], user["username"])
        if not request.form.get("password"):
            return _users_page((user["username"], password))
        flash(f"Password set for {user['username']}.", "ok")
        return redirect(url_for("admin_users"))

    @app.post("/admin/users/<int:user_id>/disabled")
    def admin_set_disabled(user_id: int):
        user = _admin_target(user_id)
        disable = request.form.get("disabled") == "1"
        try:
            if disable and user_id == _uid():
                raise LedgerError("you can't disable your own account")
            users.set_disabled(g.db, user_id, disable)
            log.info("admin %s %s user %s", g.user["username"], "disabled" if disable else "enabled",
                     user["username"])
            flash(f"{user['username']} {'disabled: they can no longer log in, and what they shared is hidden' if disable else 'enabled again'}.", "ok")
        except LedgerError as e:
            flash(str(e), "error")
        return redirect(url_for("admin_users"))

    @app.post("/decks/<int:deck_id>/delete")
    def deck_delete(deck_id: int):
        _my_deck(deck_id)
        try:
            decks.delete(g.db, deck_id)
            flash("Deck deleted.", "ok")
            return redirect(url_for("decks_list"))
        except LedgerError as e:
            flash(str(e), "error")
            return redirect(url_for("deck_manage", deck_id=deck_id))

    # ---- history & system

    @app.get("/history")
    def history():
        conn = g.db
        loc = _int_arg("location")
        card_key = request.args.get("card", "")
        printings = queries.card_printings(conn, card_key) if card_key else []
        page = _int_arg("page", 1) or 1
        return render_template(
            "history.html", locs=locations.list_all(conn, _uid(), archived=None), location=loc,
            rows=queries.history(conn, _uid(), location_id=loc, card_key=card_key or None, page=page),
            card_key=card_key, card_name=printings[0]["name"] if printings else "", page=page,
            page_size=queries.PAGE_SIZE,
        )

    @app.get("/system")
    def system():
        _admin_only()
        conn = g.db
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM meta WHERE key <> 'secret_key'")}
        return render_template(
            "system.html", meta=meta, running=scryfall.is_running(),
            schema=db.schema_version(conn), totals=queries.totals(conn, None),
            problems=ledger.check(conn) if request.args.get("check") else None,
            db_path=app.config["DATABASE"], auto_sync=app.config["AUTO_SYNC"],
            backups=[(p.name, p.stat().st_size, time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime)))
                     for p in backup.list_backups(backup.default_dir(app.config["DATABASE"]))],
            backup_dir=backup.default_dir(app.config["DATABASE"]),
        )

    @app.post("/system/sync")
    def system_sync():
        _admin_only()
        if scryfall.is_running():
            flash("A sync is already running.", "error")
        else:
            _run_sync_in_background(app.config["DATABASE"], force=request.form.get("force") == "1")
            flash("Scryfall sync started in the background. Reload this page to follow it.", "ok")
        return redirect(url_for("system"))

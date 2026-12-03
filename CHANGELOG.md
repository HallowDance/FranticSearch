# Changelog

## Unreleased

- Search from a deck pre-fills the commander's colour identity and the deck's format, and
  shows how many copies the deck already has (#38)
- Card pages default to the printing adding would pick, and the deck you looked at last;
  the default printing skips masterpiece sets and showcase extras (#38)
- Search box: Scryfall-style syntax (`t:` `o:` `c:` `id:` `mv` `s:` `f:`, `-` to exclude) (#39)
- Prices (EUR, Cardmarket via Scryfall): collection, location and deck values, card pages,
  buy list and wishlist totals

## 0.2.0 (2026-11-29)

- Search: tick results and add them to a location or deck in one go (#35)
- Security: Content-Security-Policy and other security headers, a password change logs out
  your other sessions, private backup files (#36)
- Accessibility: skip link, labelled form fields, screen-reader names for buttons, visible
  keyboard focus, larger tap targets (#36)
- Overview lists your decks with their status, plus links to the pull and buy lists; the last
  Scryfall sync reads as a plain date
- Locations: each card's Move / Set count / Remove forms fold behind one link, and the
  "Move ticked" bar sits above the list
- Phones: the collection, location and search tables drop secondary columns (type, cost,
  free) so copies and locations fit without scrolling sideways
- Mana symbols have spoken alt text ("blue", "2", "tap")
- A little prettier, still 90s: gradient title and section bars, an accent on the current tab,
  softer buttons and inputs, row highlight on hover, ✔ / ⚠ on messages

## 0.1.0

First prototype: phases 1–6 of PLAN.md (PRs #1–#34).

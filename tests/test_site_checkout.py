"""The storefront: every buy button goes to /buy, and every printed price is the charged one.

Stripe charges what functions/api/_catalog.js says. The pages only PRINT prices,
by hand, in several places — the buy page, the homepage card and its structured
data, the freezer-alarm page — and a price change that misses one of them shows
a buyer one number and charges another. These tests read the catalog and hold
every page to it, so the change has to be made everywhere or not at all.
"""
import json
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
SITE = REPO / "site"
CATALOG = (REPO / "functions" / "api" / "_catalog.js").read_text(encoding="utf-8")


def _kit_field(name):
    block = CATALOG.split('"diy-kit": {', 1)[1].split('\n  },', 1)[0]
    m = re.search(rf"\b{name}: (\d+)", block)
    assert m, f"_catalog.js: diy-kit has no {name} — update this test"
    return int(m.group(1))


KIT_CENTS = _kit_field("unit_amount")
SHIP_FIRST = _kit_field("first")
SHIP_EACH = _kit_field("each_additional")
KIT = f"${KIT_CENTS // 100}"


def _pages():
    return {p.name: p.read_text(encoding="utf-8") for p in SITE.glob("*.html")}


def test_nothing_links_to_tindie_any_more():
    """The site sells the kit itself now. A Tindie link left behind sends a buyer
    to a listing that should be hidden (Tindie's exclusivity rule), and loses the
    customer's email to a marketplace."""
    hits = [n for n, s in _pages().items() if "tindie.com" in s]
    assert not hits, f"still linking to Tindie: {hits}"


def test_every_kit_button_goes_to_the_buy_page():
    pages = _pages()
    linking = [n for n, s in pages.items() if 'href="/buy"' in s]
    for expected in ("index.html", "freezer-alarm.html", "walk-in-cooler.html", "field-test.html"):
        assert expected in linking, f"{expected} no longer links to /buy"


def test_the_buy_page_prints_the_catalog_price_and_shipping():
    html = (SITE / "buy.html").read_text(encoding="utf-8")
    assert f'<div class="price">{KIT}</div>' in html
    assert f"+ ${SHIP_FIRST // 100} tracked US shipping (${SHIP_EACH // 100} for each extra kit" in html
    # The running-total script uses the same three numbers.
    script = html.split("<script>", 1)[1]
    assert f"UNIT = {KIT_CENTS // 100}, SHIP_FIRST = {SHIP_FIRST // 100}, SHIP_EACH = {SHIP_EACH // 100}" in script
    assert f"Total ${KIT_CENTS // 100 + SHIP_FIRST // 100} including shipping" in html


def test_the_homepage_card_and_its_structured_data_match():
    html = (SITE / "index.html").read_text(encoding="utf-8")
    assert f'<div class="price">{KIT}</div>' in html, "homepage kit card shows another price"
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        for node in json.loads(block).get("@graph", []):
            if node.get("@type") == "Product":
                assert node["offers"]["price"] == f"{KIT_CENTS / 100:.2f}", \
                    "search-result price disagrees with checkout"
                assert node["offers"]["url"] == "https://datumlaboratories.com/buy"


@pytest.mark.parametrize("name", ["freezer-alarm.html", "walk-in-cooler.html", "field-test.html"])
def test_secondary_pages_quote_the_same_kit_price(name):
    html = (SITE / name).read_text(encoding="utf-8")
    prices = set(re.findall(r"(?:DIY kit|kit &mdash;|kit —) \$(\d+)", html))
    assert prices <= {str(KIT_CENTS // 100)}, f"{name} prints kit price(s) {prices}, checkout charges {KIT}"


def test_assembled_units_cannot_be_checked_out_yet():
    """site/README.md rule 1 and docs/COMPLIANCE.md: no assembled unit is sold
    before its FCC SDoC. The catalog is where that is enforced now, so pin it."""
    for sku in ("setpoint-fixed", "setpoint-portable"):
        block = CATALOG.split(f'"{sku}": {{', 1)[1].split("\n  },", 1)[0]
        assert "available: false" in block, f"{sku} is purchasable — has the SDoC been signed?"


def test_the_success_and_cancel_pages_exist_at_the_urls_checkout_uses():
    js = (REPO / "functions" / "api" / "checkout.js").read_text(encoding="utf-8")
    assert '"/order-complete?session={CHECKOUT_SESSION_ID}"' in js
    assert '"/buy?sku="' in js
    assert (SITE / "order-complete.html").exists() and (SITE / "buy.html").exists()
    assert 'name="robots" content="noindex"' in (SITE / "order-complete.html").read_text(encoding="utf-8")

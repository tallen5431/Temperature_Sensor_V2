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
    # The setup site (setpoint.datumlaboratories.com, web/) is where kit buyers
    # land from the QR code; its "Store" link was still pointing at Tindie.
    hits += [f"web/{p.relative_to(REPO / 'web')}" for p in (REPO / "web").rglob("*.html")
             if "tindie.com" in p.read_text(encoding="utf-8")]
    assert not hits, f"still linking to Tindie: {hits}"


def test_every_kit_button_goes_to_the_buy_page():
    pages = _pages()
    linking = [n for n, s in pages.items() if 'href="/buy"' in s]
    for expected in ("index.html", "freezer-alarm.html", "walk-in-cooler.html", "field-test.html"):
        assert expected in linking, f"{expected} no longer links to /buy"


def test_the_buy_page_prints_the_catalog_price_and_shipping():
    html = (SITE / "buy.html").read_text(encoding="utf-8")
    # The static price is the fallback shown if the live lookup fails.
    assert re.search(rf'<div class="price"[^>]*>\{KIT}</div>', html), "buy page fallback price changed"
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
    before its FCC SDoC. The catalog is where that is enforced, so this is the
    second key on the launch switch: flipping `available` fails here unless the
    filled-in SDoC record exists (docs/ASSEMBLED_LAUNCH.md, step 2)."""
    sdoc = REPO / "docs" / "compliance" / "SDOC.md"
    for sku in ("setpoint-fixed", "setpoint-portable"):
        block = CATALOG.split(f'"{sku}": {{', 1)[1].split("\n  },", 1)[0]
        if "available: false" in block:
            continue
        assert sdoc.exists(), (
            f"{sku} is for sale but docs/compliance/SDOC.md does not exist. Record the "
            f"signed SDoC first (docs/ASSEMBLED_LAUNCH.md, launch-day step 2).")
        text = sdoc.read_text(encoding="utf-8")
        assert "[" not in text, "docs/compliance/SDOC.md still has unfilled [brackets]"
        for field in ("Test report no.:", "Responsible party", "Signed:", "2AC7Z-ESPC3WROOM02"):
            assert field in text, f"docs/compliance/SDOC.md is missing {field!r}"


def test_the_success_and_cancel_pages_exist_at_the_urls_checkout_uses():
    js = (REPO / "functions" / "api" / "checkout.js").read_text(encoding="utf-8")
    assert '"/order-complete?session={CHECKOUT_SESSION_ID}"' in js
    assert '"/buy?sku="' in js
    assert (SITE / "order-complete.html").exists() and (SITE / "buy.html").exists()
    assert 'name="robots" content="noindex"' in (SITE / "order-complete.html").read_text(encoding="utf-8")


def _unit_cents(sku):
    block = CATALOG.split(f'"{sku}": {{', 1)[1].split("\n  },", 1)[0]
    return int(re.search(r"unit_amount: (\d+)", block).group(1))


def test_the_assembled_estimates_on_the_site_are_the_prices_checkout_will_charge():
    """Not for sale yet, but the homepage shows "$59 est." / "$69 est." and the ROI
    calculator prices a fleet at $69. The catalog once said $55/$65 (from BOM.md),
    so launch day would have charged a different number from the one advertised
    for months. Pinned now so the flag flip is the only change on launch day."""
    html = (SITE / "index.html").read_text(encoding="utf-8")
    shown = re.findall(r'<div class="price">\$(\d+) <small>est\.</small></div>', html)
    want = [str(_unit_cents("setpoint-fixed") // 100), str(_unit_cents("setpoint-portable") // 100)]
    assert shown == want, f"homepage assembled tiers show {shown}, catalog has {want}"
    roi = (SITE / "roi-calculator.html").read_text(encoding="utf-8")
    assert f"around ${want[1]} for an assembled unit" in roi, "ROI calculator's assembled price disagrees"


def test_the_buy_page_previews_with_its_price_when_shared():
    """/buy is the link pasted into forums and texts; without preview tags it
    shows up as a bare URL. Its preview title carries the catalog price."""
    html = (SITE / "buy.html").read_text(encoding="utf-8")
    for tag in ('property="og:title"', 'property="og:image"', 'name="twitter:card"', 'property="og:url"'):
        assert tag in html, f"buy.html is missing {tag}"
    title = re.search(r'property="og:title" content="([^"]+)"', html).group(1)
    assert title.endswith(KIT), f"preview title shows another price: {title}"


def test_security_headers_do_not_break_the_camera_tool():
    """site/_headers blocks the camera everywhere except where it is used. The
    parts page embeds CamScan in an iframe that needs it; a blanket camera=()
    would break the measuring tool with no error a customer could report."""
    headers = (SITE / "_headers").read_text(encoding="utf-8")
    parts = (SITE / "replacement-parts.html").read_text(encoding="utf-8")
    origin = re.search(r'MEASURE_URL = "(https://[^"/]+)', parts).group(1)
    policy = re.search(r"Permissions-Policy: (.+)", headers).group(1)
    camera = re.search(r"camera=\(([^)]*)\)", policy).group(1)
    assert "self" in camera and f'"{origin}"' in camera, \
        f"camera policy ({camera}) no longer allows the CamScan origin {origin}"
    for h in ("X-Content-Type-Options: nosniff", "X-Frame-Options: DENY",
              "frame-ancestors 'none'", "Referrer-Policy:"):
        assert h in headers



def test_launch_emails_quote_the_catalog_prices():
    """docs/LAUNCH_EMAILS.md goes to real people; a price there that checkout
    does not charge is a promise broken at the first click."""
    emails = (REPO / "docs" / "LAUNCH_EMAILS.md").read_text(encoding="utf-8")
    founding = re.search(r"founding: \{ unit_amount: (\d+), units: (\d+)", CATALOG)
    vol = re.search(r"volume: \{ min_qty: (\d+), unit_amount: (\d+)", CATALOG)
    assert f"{founding.group(2)} kits at ${int(founding.group(1)) // 100}" in emails
    assert f"(then {KIT})" in emails
    word = {2: "Two", 3: "Three", 4: "Four", 5: "Five"}[int(vol.group(1))]
    assert f"{word} or more are ${int(vol.group(2)) // 100} each" in emails
    assert f"${SHIP_FIRST // 100}" in emails
    for sku in ("setpoint-fixed", "setpoint-portable"):
        assert f"${_unit_cents(sku) // 100}:" in emails, f"email B shows another price for {sku}"

def test_trial_form_is_wired_and_reachable():
    """Businesses must be able to ask for a free loaner in one step, and every
    request must reach the owner by email (contact.js only stores to KV)."""
    pilot = (SITE / "pilot.html").read_text(encoding="utf-8")
    assert 'id="trialForm"' in pilot and 'fetch("/api/trial"' in pilot
    for field in ("business", "email", "use", "units", "hp_field"):
        assert f'name="{field}"' in pilot, field
    assert "mailto:" in pilot, "keep an email fallback beside the form"
    fn = (REPO / "functions" / "api" / "trial.js").read_text(encoding="utf-8")
    assert "sendEmail(" in fn
    for page in ("index.html", "walk-in-cooler.html"):
        assert 'href="/pilot#book"' in (SITE / page).read_text(encoding="utf-8"), page


def test_policies_page_is_linked_and_matches_the_store():
    """Stripe expects a visible refund, shipping and contact policy, and every
    form collects personal details, so the policies page must be reachable from
    every page a customer lands on, and must not promise different shipping
    than checkout charges."""
    pages = _pages()
    pol = pages["policies.html"]
    for anchor in ("returns", "shipping", "custom", "trials", "privacy", "contact"):
        assert f'id="{anchor}"' in pol, anchor
    assert f"${SHIP_FIRST // 100} for the first kit and ${SHIP_EACH // 100} for each extra" in pol
    assert "3&ndash;5 business days" in pol and "3–5 business days" in pages["order-complete.html"]
    missing = [n for n in pages if n not in ("404.html", "policies.html")
               and 'href="/policies' not in pages[n]]
    assert not missing, f"no link to /policies on: {missing}"
    assert 'href="/policies#privacy"' in pages["pilot.html"], "trial form needs a privacy link"

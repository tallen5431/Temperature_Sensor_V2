"""Static guards for the firmware 2.9.6 fixes (December 2026 review).

The firmware can't run in CI, so these pin the source shape of each fix; the
behaviour itself is checked on the bench (CHANGELOG 2.9.6, "Bench checks").
"""
import pathlib
import re

SRC = (pathlib.Path(__file__).resolve().parent.parent
       / "esp32_temp_probe" / "esp32_temp_probe.ino").read_text(encoding="utf-8")
CODE = re.sub(r"//[^\n]*", "", SRC)      # comments describe the old code too


def _body(name):
    m = re.search(r"\n[\w<>:&\s\*]+\b" + name + r"\([^)]*\)\s*\{", SRC)
    assert m, name
    i, depth = m.end(), 1
    while depth:
        depth += {"{": 1, "}": -1}.get(SRC[i], 0)
        i += 1
    return SRC[m.end():i]


def test_web_server_only_begins_with_the_radio_on():
    """http.begin() on a radio-off wake opens a socket before lwIP exists."""
    begins = re.findall(r"\bhttp\.begin\(\)", CODE)
    assert len(begins) == 1 and "http.begin()" in _body("startHttpIfRadio")
    assert "WiFi.getMode() == WIFI_OFF" in _body("startHttpIfRadio")
    unguarded = re.findall(r"(?<!if \(g_httpStarted\) )http\.handleClient\(\)", CODE)
    assert not unguarded


def test_failed_report_backs_off_instead_of_every_sample():
    assert "reportAttemptFailed();" in _body("loop")
    assert "rtc_msSinceReport = cfg_interval - retry;" in _body("reportAttemptFailed")


def test_cold_fail_count_clears_on_any_connection():
    assert SRC.count("clearColdFailOnConnect();") >= 4
    assert "rtc_coldFailPending = (loadColdFail() > 0);" in SRC


def test_clock_kept_across_sleep_when_valid():
    assert "rtc_timeValid && clockLooksValid()" in _body("setup")


def test_provision_needs_json_and_sends_no_cors():
    body = _body("handleProvision")
    assert 'http.header("Content-Type")' in body and "415" in body
    assert "sendJSON(" not in body, "use sendProvisionJSON: no CORS on /provision"
    assert 'http.on("/provision", HTTP_OPTIONS, handleProvisionOptions)' in SRC
    assert 'http.on("/provision", HTTP_OPTIONS, handleOptions)' not in SRC
    assert "collectHeaders" in SRC


def test_status_page_escapes_server_url():
    assert "htmlEscape(cfg_server_url)" in _body("handleRoot")


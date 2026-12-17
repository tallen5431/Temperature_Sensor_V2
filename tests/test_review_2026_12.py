"""Regression tests for the December 2026 codebase review (hub backend).

Each test reproduces a defect the review confirmed: data or alerts silently
lost, or the device token sent somewhere it shouldn't go.
"""
import datetime
import os
import sqlite3
import sys
import time

import pytest
from flask import Flask

import alert_monitor
import provisioning
from alert_monitor import AlertMonitor
from api.routes import _redact, create_api
from core.config import Config
from core.db import Database


class Cfg(dict):
    def set(self, k, v):
        self[k] = v


def _ts(epoch):
    return datetime.datetime.fromtimestamp(epoch).isoformat(timespec="milliseconds")


def _now_ts():
    return datetime.datetime.now().isoformat(timespec="milliseconds")


def test_back_to_back_untimestamped_chunks_are_all_stored(tmp_path):
    """A probe with no clock drains 100-row chunks faster than 100 ms apart;
    each chunk was stamped from "now" 1 ms apart, overlapped the last, and the
    unique index dropped the overlap while the hub answered 200."""
    db = Database(tmp_path / "a.db")
    app = Flask(__name__)
    app.register_blueprint(create_api(Config(tmp_path / "c.json"), db, None, lambda: "http://h:1", ""))
    c = app.test_client()
    for _ in range(5):
        body = "".join(f",{-18 + (i % 7) * 0.1:.2f},0,Setpoint-ABCDEF\n" for i in range(100))
        r = c.post("/api/ingest_csv", data=body,
                   headers={"Content-Type": "text/csv", "X-Probe-ID": "Setpoint-ABCDEF"})
        assert r.status_code == 200
    assert db.count() == 500


def test_manual_provision_refuses_an_off_lan_discovered_name(tmp_path, monkeypatch):
    """Discovery blanks `ip` when a .local name answered off-LAN; provisioning
    all probes then re-resolved the name and sent the token to it."""
    class Disc:
        def list_probes(self):
            return {"evil.local": {"name": "Setpoint-AAAAAA", "host": "evil.local", "ip": "",
                                   "port": 80, "properties": {"id": "Setpoint-AAAAAA"},
                                   "last_seen": time.time()}}
    db = Database(tmp_path / "a.db")
    app = Flask(__name__)
    app.register_blueprint(create_api(Config(tmp_path / "c.json"), db, Disc(),
                                      lambda: "http://192.168.1.5:8088", "TOKEN123"))
    monkeypatch.setattr(provisioning.socket, "gethostbyname", lambda h: "203.0.113.7")
    sent = []

    class R:
        ok = True
        status_code = 200
    monkeypatch.setattr(provisioning.requests, "post",
                        lambda url, json=None, timeout=None: (sent.append(url), R())[1])
    app.test_client().post("/api/provision", headers={"X-Token": "TOKEN123"}, json={})
    assert sent == []


def test_heartbeat_url_is_redacted():
    out = _redact({"heartbeat": {"enabled": True, "url": "https://hc-ping.com/secret-uuid"}})
    assert out["heartbeat"]["url"] == "***set***"


def test_backlog_excursion_ending_at_a_chunk_edge_is_reported(tmp_path):
    db = Database(tmp_path / "t.db")
    cfg = Cfg(alert_thresholds={"default": {"min": -25, "max": -15}},
              notifications={"enabled": False, "offline_alerts": False})
    m = AlertMonitor(db, cfg)
    db.append(_now_ts(), -18, 0, "P1")
    m.check_once()
    base = time.time() - 7200
    db.bulk_insert([(_ts(base + i * 60), t, 0, "P1") for i, t in enumerate([-18, -18, -10, -9])])
    m.check_once()
    db.bulk_insert([(_ts(base + (4 + i) * 60), t, 0, "P1") for i, t in enumerate([-18, -18])])
    events = m.check_once()
    missed = [e for e in events if e["kind"] == "missed"]
    assert len(missed) == 1 and missed[0]["temperature_c"] == -9.0


def test_db_error_in_offline_check_does_not_swallow_a_breach(tmp_path):
    db = Database(tmp_path / "a.db")
    cfg = Cfg(alert_thresholds={"default": {"max": 8}},
              notifications={"enabled": True, "offline_alerts": True})
    sent = []

    class N:
        def dispatch(self, ev):
            sent.append(ev["kind"])
            return [("email", True, "")]
    m = AlertMonitor(db, cfg, notifier=N())
    now = time.time()
    # Distinct stamps: two appends in the same millisecond collide on the
    # unique index and the second (the breach) would be dropped.
    db.append(_ts(now - 2), 5, 41, "P1")
    m.check_once()
    db.append(_ts(now - 1), 12, 53.6, "P1")

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    db.last_reading_epoch_per_probe = boom
    m.check_once()
    assert "high" in sent
    assert any(e["kind"] == "high" for e in db.list_events())


def test_restoring_thresholds_does_not_report_unmonitored_readings_as_missed(tmp_path):
    db = Database(tmp_path / "a.db")
    cfg = Cfg(alert_thresholds={"default": {"max": 8}},
              notifications={"enabled": False, "offline_alerts": False})
    m = AlertMonitor(db, cfg)
    now = time.time()
    db.append(_ts(now - 90000), 5, 41, "P1")
    m.check_once()
    cfg["alert_thresholds"] = {}
    for i, t in enumerate([5, 5, 12, 13, 5, 5, 15, 5, 5]):
        db.append(_ts(now - 86000 + i * 600), t, 0, "P1")
        m.check_once()
    db.append(_ts(now), 5, 41, "P1")
    cfg["alert_thresholds"] = {"default": {"max": 10}}
    assert [e for e in m.check_once() if e["kind"] == "missed"] == []


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_live_alerts_keep_working_in_the_repeated_dst_hour(tmp_path, monkeypatch):
    from core.storage import absolute_epoch, normalize_payload
    import core.db as core_db
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        db = Database(tmp_path / "a.db")
        raw = "2026-11-01T06:30:00Z"            # 01:30 EST, the SECOND 01:30
        now = absolute_epoch(raw) + 5
        ts, c, f = normalize_payload({"timestamp": raw, "temperature_c": 12.0})
        db.append(ts, c, f, "P1", epoch=absolute_epoch(raw))
        monkeypatch.setattr(alert_monitor.time, "time", lambda: now)
        monkeypatch.setattr(core_db.time, "time", lambda: now)
        cfg = Cfg(alert_thresholds={"default": {"max": 8}},
                  notifications={"enabled": False, "offline_alerts": False})
        events = AlertMonitor(db, cfg).check_once()
        assert any(e["kind"] == "high" for e in events)
    finally:
        monkeypatch.delenv("TZ", raising=False)
        time.tzset()


# --- dashboard UI ---------------------------------------------------------

def test_fahrenheit_limits_survive_the_round_trip():
    from components.devices_panel import temp_c_to_unit, temp_unit_to_c
    for f in (40, 0, -10, 33, 32, 35.6):
        back = temp_c_to_unit(temp_unit_to_c(f, "F"), "F")
        assert back == f and str(back) != "-0.0", f


def test_blank_webhook_url_keeps_the_saved_one():
    from components.settings_panel import build_notifications_config
    conf = build_notifications_config(True, 30, True, False, "", 587, True, "", "", "",
                                      True, "", "", existing_webhook_url="https://hooks/x/SECRET")
    assert conf["webhook"]["url"] == "https://hooks/x/SECRET"
    conf = build_notifications_config(True, 30, True, False, "", 587, True, "", "", "",
                                      True, "https://new", "", existing_webhook_url="https://old")
    assert conf["webhook"]["url"] == "https://new"


def test_blank_heartbeat_url_keeps_the_saved_one():
    from components.settings_panel import build_reliability_config
    updates, err = build_reliability_config(
        True, "", 5, True, False, "", "",
        existing={"heartbeat": {"url": "https://hc-ping.com/abc-123"}})
    assert err is None and updates["heartbeat"]["url"] == "https://hc-ping.com/abc-123"


def test_min_max_times_name_the_day_when_not_today():
    from components.dashboard_view import _fmt_clock
    old = (datetime.datetime.now() - datetime.timedelta(days=3)).isoformat()
    assert "," in _fmt_clock(old, date_if_not_today=True)
    assert "," not in _fmt_clock(datetime.datetime.now().isoformat(), date_if_not_today=True)

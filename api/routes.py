from __future__ import annotations

import datetime
import ipaddress
import time
from typing import Any, Callable, Dict, List, Tuple

from flask import Blueprint, jsonify, request

from provisioning import provision_probe, resolve_host, desired_probe_config
from core.diagnostics import build_diagnostics
from core.units import c_to_f
from core.secret_compare import constant_time_eq
from core.storage import (normalize_payload, extract_humidity, compute_vpd,
                          sanitize_probe_id, sanitize_site, is_future_stamp,
                          absolute_epoch, storage_probe_id)
try:  # battery telemetry helper — may be absent on an older core.storage build
    from core.storage import extract_battery
except ImportError:
    def extract_battery(payload):
        return None
from core.netaddr import is_lan_address
from core.probes import discovered_probes
from core.status import reporting_probe_ids, hub_health_window
from core.version import HUB_VERSION, PRODUCT_NAME
from core.applog import HEALTH, get_logger
from core.metrics import LATEST
from core.mqtt_publish import MQTT
from core.audit import AUDIT
from core.protocol import DEEP_SLEEP_MIN_MS, MAX_BATCH_ROWS, MAX_INGEST_BYTES

log = get_logger("api")

# A probe is considered "online" if it has been seen within this many seconds.
DEFAULT_ONLINE_TIMEOUT_SEC = 60

# The two ingest limits (a 64 KB body for DoS/disk-fill protection, and the
# ≤1000-rows/request contract in PROTOCOL.md §7) live in core.protocol because
# the forwarder is the other side of this contract and has to respect them when
# it builds a batch. Re-declaring them here is how a sender and a receiver drift
# into "head office rejects every batch".

# Named rolling windows accepted by ``GET /api/readings`` (mirrors the CSV
# download's ?window= values in app.py). ``all`` / unknown -> no window.
_WINDOW_SECONDS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "30d": 2592000}

# Probes reporting within this window are considered "present" for
# ``/api/readings/latest`` (matches the dashboard's 7-day per-probe view), so a
# long-retired probe doesn't linger in the latest-values feed.
_LATEST_PRESENCE_SEC = 7 * 86400


def _num(v):
    """Coerce a DB/pandas value to a JSON-safe float, mapping NaN/None -> None.

    ``jsonify`` renders a float NaN as the bare token ``NaN`` (invalid JSON), so
    a missing humidity/VPD must become ``null`` instead."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # NaN != NaN


def _reading_row(r) -> Dict[str, Any]:
    """Normalise one reading (pandas Series or dict) to a JSON object."""
    def g(k):
        try:
            return r[k] if k in r else None
        except (KeyError, TypeError):
            return None
    pid = g("probe_id")
    ts = g("timestamp")
    return {
        "probe_id": ("" if pid is None else str(pid)),
        "timestamp": (None if ts is None else str(ts)),
        "temperature_c": _num(g("temperature_c")),
        "temperature_f": _num(g("temperature_f")),
        "humidity_pct": _num(g("humidity_pct")),
        "vpd_kpa": _num(g("vpd_kpa")),
        "battery_pct": _num(g("battery_pct")),
    }


def _parse_date_epoch(s, end_of_day=False):
    """Parse a hub-local ``YYYY-MM-DD`` (or full ISO) string to a unix epoch.
    A bare date maps to the start (or, for ``end_of_day``, the last second) of
    that day. Returns None for blank/invalid input so the filter is skipped."""
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = datetime.datetime.fromisoformat(s.replace("Z", ""))
        if len(s) == 10 and end_of_day:
            # Include sub-second rows in the final second: readings can carry
            # fractional (ms) epochs, so a bound of ...59 with `epoch <= bound`
            # would drop 23:59:59.001–.999 on the `to` date. Return a fractional
            # bound at the very end of the day.
            d = d.replace(hour=23, minute=59, second=59, microsecond=999999)
            return d.timestamp()
        return int(d.timestamp())
    except (ValueError, TypeError):
        return None

# Last receipt stamp handed out per probe by bulk ingest (see ingest_csv). A
# probe drains its buffer in back-to-back chunks; stamping each chunk from "now"
# 1 ms apart made a chunk arriving <100 ms after the previous one reuse the same
# milliseconds, and the UNIQUE(probe_id, epoch, site) index dropped the overlap
# while the hub still answered 200. Each chunk now starts after the last stamp.
import threading as _threading
_synth_lock = _threading.Lock()
_last_synth: Dict[str, datetime.datetime] = {}

_UNAUTH_WARN_EVERY_SEC = 60.0
_unauth_last_warn = [0.0, 0]     # [last warn monotonic, suppressed since]


def _deny_unauthorized():
    """Standard 401 response, counted and (rate-limited) logged.

    A silent 401 is the worst failure mode at this seam: a probe whose device
    token went stale posts, is rejected, buffers, and sleeps — every wake,
    forever — while the hub showed nothing at all and the Devices grid just said
    "offline". Counting it makes the cause visible in /api/health and
    /api/diagnostics; the log line names the probe so it can be re-provisioned.
    Rate-limited because a mis-tokened probe fleet could otherwise flood the log.
    """
    total = HEALTH.record_unauthorized()
    now = time.monotonic()
    _unauth_last_warn[1] += 1
    if now - _unauth_last_warn[0] >= _UNAUTH_WARN_EVERY_SEC:
        pid = sanitize_probe_id(request.headers.get("X-Probe-ID") or "")
        log.warning("unauthorized API request from %s probe=%r (%d in the last "
                    "%ds, %d total) — token mismatch; re-provision the probe",
                    request.remote_addr, pid or "?", _unauth_last_warn[1],
                    int(_UNAUTH_WARN_EVERY_SEC), total)
        _unauth_last_warn[0] = now
        _unauth_last_warn[1] = 0
    return jsonify(ok=False, error="unauthorized"), 401


def _json_body() -> dict:
    """The request's parsed JSON as a dict, or ``{}`` for a missing, unparseable,
    or non-object body. A top-level JSON array/number/string is not a valid
    payload for these endpoints; coercing it to ``{}`` keeps ``.get()`` safe so a
    malformed body takes the normal validation path (a clean 400/401) instead of
    an unhandled ``AttributeError`` -> 500."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


# Config keys whose values must never be returned over the API.
_SECRET_KEYS = ("provision_token", "server_token", "token", "secret", "password",
                "api_key", "apikey")


def _redact(data, _parent: str = ""):
    """Return a deep copy with secret values masked.

    Recurses into nested dicts/lists so secrets that live in sub-trees
    (``notifications.email.smtp_password``, ``notifications.webhook.url`` — a
    bearer token in the path) are masked, not just top-level keys. The dashboard
    is open on the LAN by default, so ``GET /api/config`` must never echo a secret.
    """
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            kl = str(k).lower()
            is_secret = any(s in kl for s in _SECRET_KEYS)
            # A webhook URL carries its auth in the path/query — treat as a secret.
            # So does a heartbeat check-in URL: on healthchecks.io the path IS
            # the credential, and whoever holds it can ping away an outage.
            if kl == "url" and any(p in str(_parent).lower() for p in ("webhook", "heartbeat")):
                is_secret = True
            if is_secret:
                # Mask the whole value — including a dict/list — so a secret
                # stored under a secret-named key can't leak via its leaves.
                out[k] = "***set***" if v else ""
            elif isinstance(v, (dict, list)):
                out[k] = _redact(v, kl)
            else:
                out[k] = v
        return out
    if isinstance(data, list):
        return [_redact(x, _parent) for x in data]
    return data


def _is_safe_provision_target(host: str) -> bool:
    """Reject SSRF-style provision targets. Probes live on the private LAN, so
    only private addresses are valid — this blocks loopback, link-local (incl.
    the 169.254.169.254 cloud-metadata endpoint), and public/off-LAN hosts the
    hub could otherwise be tricked into POSTing to."""
    return _checked_provision_target(host) is not None


def _checked_provision_target(host: str):
    """The address ``POST /api/provision`` may send to, or ``None``.

    Returns the ADDRESS, not just a verdict, so the caller provisions the exact
    thing that was checked — resolving here and again at the point of sending is
    two answers to one question, and a hostile responder only has to make them
    differ.

    ``core.netaddr`` owns the definition of "a range a probe can live on", and
    this used ``ipaddress.is_private`` instead — the test that module documents
    at length as answering a different question and getting BOTH ends of this
    one wrong: it calls 203.0.113.0/24 (RFC 5737 documentation space) private,
    and it calls 100.64.0.0/10 public, which is the range Tailscale hands out.
    So the two provisioning paths disagreed about the same host: the
    auto-provisioner refused a documentation address this endpoint accepted, and
    accepted an ordinary overlay probe this endpoint refused.

    Stricter than the provisioner in one way, deliberately: that path only ever
    targets mDNS-discovered probes, while this one takes a host out of the
    request body — so loopback, link-local (169.254.169.254, the cloud-metadata
    endpoint), multicast and the unspecified address stay refused. That is the
    SSRF this guard exists for.
    """
    resolved = resolve_host(host)  # bounded — never blocks the request thread
    if not resolved or not is_lan_address(resolved):
        return None
    try:
        ip = ipaddress.ip_address(resolved)
    except ValueError:
        return None
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return None
    return resolved


def _batch_events(req) -> list:
    """Optional ``events`` array from a bulk-ingest body. ``[]`` if absent.

    JSON only, and deliberately so: the CSV form is the probe's on-flash buffer
    format, and probes have no event log. Only a forwarding hub sends these.
    """
    if "application/json" not in (req.headers.get("Content-Type") or "").lower():
        return []
    body = req.get_json(silent=True)
    if not isinstance(body, dict):
        return []
    events = body.get("events")
    return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []


def _parse_batch(req):
    """Parse a bulk-ingest body into ``(rows, unparseable)``, or ``None`` if the
    body itself is unusable.

    Two wire formats, both accepted so the probe sends whichever is cheapest:
      * ``text/csv`` (default) — the probe's on-flash buffer format, one reading
        per line: ``timestamp,temp_c,temp_f,probe_id``. No per-reading JSON to
        build on the MCU; it just POSTs a chunk of the buffer file verbatim.
      * ``application/json`` — ``{"readings": [ {..}, .. ]}`` or a bare array
        (handy for tests and other clients).
    Each element comes back as a dict ``normalize_payload`` understands.

    ``unparseable`` is the count of elements/lines this dropped on the way — a
    JSON element that is not an object, or a CSV line with fewer than four
    fields. They used to be filtered out here and never counted, so the reply
    said ``rejected: 0`` for a chunk it had partly thrown away, and PROTOCOL.md
    §7 documents ``rejected`` as "rows the hub refused". The truncated-buffer
    case this is for (a probe whose battery died mid-append) is precisely the one
    where a operator needs the number to be true.
    """
    ctype = (req.headers.get("Content-Type") or "").lower()
    if "application/json" in ctype:
        body = req.get_json(silent=True)
        if isinstance(body, dict):
            body = body.get("readings")
        if not isinstance(body, list):
            return None
        rows = [r for r in body if isinstance(r, dict)]
        return rows, len(body) - len(rows)
    rows = []
    unparseable = 0
    for line in (req.get_data(as_text=True) or "").splitlines():
        line = line.strip()
        if not line:
            continue          # blank padding is not a dropped reading
        parts = line.split(",")
        if len(parts) < 4:
            unparseable += 1  # structurally corrupt line — skip, but say so
            continue
        rows.append({"timestamp": parts[0], "temperature_c": parts[1],
                     "temperature_f": parts[2], "probe_id": parts[3]})
    return rows, unparseable


def _hub_has_data(db) -> bool:
    """Has this hub ever stored a reading? Feeds HealthState.expect_data, so a
    brand-new hub is not reported unhealthy merely for being new."""
    try:
        return bool(db.has_any())
    except Exception:  # noqa: BLE001 - health must never raise
        return True     # assume data exists: the stricter, safer reading


def create_api(cfg: Any, db: Any, discovery: Any, public_base: Callable[[], str],
               server_token: str = "") -> Blueprint:
    bp = Blueprint("api", __name__, url_prefix="/api")

    TOKEN = (server_token or "").strip()

    # --- authentication helper (constant-time comparison) ---
    def _check_auth() -> bool:
        if not TOKEN:
            return True
        tok = request.headers.get("X-Token") or request.args.get("token")
        if not tok and request.is_json:
            tok = _json_body().get("token")
        # constant_time_eq rather than hmac.compare_digest: the latter raises
        # TypeError on a non-ASCII str, so a hostile client could turn its own
        # 401 into a 500 by sending a non-ASCII X-Token, and a hand-set
        # SERVER_TOKEN with an accented character would 500 every probe's ingest.
        return bool(tok) and constant_time_eq(tok, TOKEN)

    def _online_timeout() -> int:
        try:
            return int(cfg.get("probe_online_timeout_sec", DEFAULT_ONLINE_TIMEOUT_SEC))
        except Exception:
            return DEFAULT_ONLINE_TIMEOUT_SEC

    # --- discovery listing ---
    def _iter_probes() -> List[Dict[str, Any]]:
        timeout = _online_timeout()
        now = time.time()
        out: List[Dict[str, Any]] = []
        for p in discovered_probes(discovery):
            last_seen = p["last_seen"]
            age = None if last_seen is None else max(0.0, now - last_seen)
            out.append({
                "host": p["host"],
                "ip": p["ip"],
                "port": p["port"],
                "name": p["name"],
                "probe_id": p["probe_id"] or p["name"],
                "last_seen": last_seen,
                "age_sec": round(age, 1) if age is not None else None,
                "online": (age is not None and age <= timeout),
            })

        # Overlay database-reporting freshness (the same interval-aware window the
        # dashboard/Diagnostics use) so this endpoint agrees with the built-in UI:
        #  * a probe posting on its own (possibly slow deep-sleep) cadence counts
        #    as online even when mDNS hasn't seen it inside the fixed timeout, and
        #  * a DB-only probe (deep-sleep radio off, never mDNS-discovered) is still
        #    listed here instead of vanishing from the API between wakes.
        try:
            reporting = reporting_probe_ids(cfg, db)
        except Exception:
            reporting = set()
        seen = set()
        for p in out:
            if p["probe_id"]:
                seen.add(p["probe_id"])
                if p["probe_id"] in reporting:
                    p["online"] = True
        for pid in sorted(reporting - seen):
            out.append({
                "host": None, "ip": None, "port": None, "name": pid,
                "probe_id": pid, "last_seen": None, "age_sec": None,
                "online": True, "source": "readings",
            })
        return sorted(out, key=lambda p: (p.get("name") or "", p.get("ip") or ""))

    # --- endpoints ---
    @bp.get("/health")
    def health():
        probes = _iter_probes()
        try:
            readings = db.count()
        except Exception:
            readings = None  # DB momentarily locked/unreadable — stay a 200 health surface
        return jsonify(
            ok=True,
            version=HUB_VERSION,
            product=PRODUCT_NAME,
            probes=len(probes),
            probes_online=sum(1 for p in probes if p["online"]),
            readings=readings,
            base=public_base(),
            time=datetime.datetime.now().isoformat(timespec="seconds"),
            **HEALTH.snapshot(hub_health_window(cfg),
                              expect_data=_hub_has_data(db)),
        )

    @bp.get("/diagnostics")
    def diagnostics():
        """A single, secret-free snapshot of hub health for self-service support."""
        return jsonify(build_diagnostics(cfg, db, discovery, public_base(),
                                         HUB_VERSION, PRODUCT_NAME))

    @bp.get("/config")
    def get_config():
        """Return config as JSON with secret values redacted (auth required).

        Even redacted, the config exposes SMTP host/recipients, MQTT host and
        thresholds, so it is gated by the device token like the write path.
        """
        if not _check_auth():
            return _deny_unauthorized()
        if isinstance(cfg, dict):
            return jsonify(_redact(cfg))
        if hasattr(cfg, "to_dict"):
            try:
                return jsonify(_redact(cfg.to_dict()))
            except Exception:
                pass
        if hasattr(cfg, "data"):
            try:
                lock = getattr(cfg, "lock", None)
                data_obj = getattr(cfg, "data") or {}
                if lock:
                    with lock:
                        return jsonify(_redact(dict(data_obj)))
                return jsonify(_redact(dict(data_obj)))
            except Exception:
                pass
        return jsonify({})

    @bp.post("/config")
    def set_config():
        """Update config values and persist (auth required)."""
        if not _check_auth():
            return _deny_unauthorized()
        # No `or {}`: that mapped an UNPARSEABLE body to an empty dict, so the
        # guard below only ever fired for a body that was valid JSON but not an
        # object. A truncated or corrupt body -- the case this error was written
        # for -- reached cfg.update({}), did nothing, and was answered ok:true.
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(ok=False, error="invalid_json"), 400

        if isinstance(cfg, dict):
            cfg.update(data)
            return jsonify(ok=True, config=_redact(cfg))

        if hasattr(cfg, "update"):
            try:
                cfg.update(data)
                snapshot = cfg.to_dict() if hasattr(cfg, "to_dict") else dict(getattr(cfg, "data", {}))
                return jsonify(ok=True, config=_redact(snapshot))
            except Exception as e:
                return jsonify(ok=False, error=str(e)), 400

        return jsonify(ok=True)

    @bp.get("/probes")
    def list_probes():
        return jsonify(_iter_probes())

    @bp.get("/readings/latest")
    def readings_latest():
        """Latest reading per probe as JSON — the JSON twin of ``/metrics`` and
        the 90% case for "poll the current temperatures into another process".

        Returns ``{"count", "readings": [{probe_id, timestamp, temperature_c,
        temperature_f, humidity_pct, vpd_kpa}, ...]}``. Unauthenticated, matching
        ``/api/health`` and ``/api/probes`` — it exposes readings, not secrets.
        Bounded to probes seen in the last 7 days so retired probes drop out.
        """
        try:
            df = db.latest_per_probe(window_seconds=_LATEST_PRESENCE_SEC)
            rows = [_reading_row(r) for _, r in df.iterrows()
                    if str(r.get("probe_id") or "").strip()]
        except Exception:
            log.exception("readings/latest failed")
            return jsonify(ok=False, error="unavailable"), 503
        rows.sort(key=lambda r: r["probe_id"])
        return jsonify(count=len(rows), readings=rows)

    @bp.get("/readings")
    def readings():
        """Historical readings as JSON. Same filters as the CSV download:
        ``?window=24h`` (rolling), ``?probe=<id>``, an absolute
        ``?from=YYYY-MM-DD&to=YYYY-MM-DD`` range, and ``?limit=N``.

        The ``readings`` list is capped (newest kept) so a months-long store
        can't return an unbounded body; ``stats`` (when present) is computed over
        the FULL window, not just the returned rows — the same split the
        dashboard uses between its downsampled chart and exact statistics.
        """
        args = request.args
        window_label = (args.get("window") or "").strip().lower()
        window = _WINDOW_SECONDS.get(window_label)
        probe = (args.get("probe") or args.get("probe_id") or "").strip() or None
        start_epoch = _parse_date_epoch(args.get("from"), end_of_day=False)
        end_epoch = _parse_date_epoch(args.get("to"), end_of_day=True)
        try:
            limit = int(args.get("limit")) if args.get("limit") else None
        except (TypeError, ValueError):
            limit = None
        try:
            rows = db.fetch_readings(window_seconds=window, probe_id=probe,
                                     start_epoch=start_epoch, end_epoch=end_epoch,
                                     limit=limit)
        except Exception:
            log.exception("readings query failed")
            return jsonify(ok=False, error="unavailable"), 503
        readings_out = [_reading_row(r) for r in rows]
        # Attach exact stats only for a plain rolling-window query; window_stats
        # has no from/to filter, so pairing it with an absolute range would report
        # numbers that don't match the returned rows. Omit it there instead.
        stats = None
        if start_epoch is None and end_epoch is None:
            try:
                s = db.window_stats(window_seconds=window, probe_id=probe)
                if s and s.get("count"):
                    stats = {"count": s["count"], "min_c": s["min"], "max_c": s["max"],
                             "avg_c": s["avg"], "min_ts": s["min_ts"], "max_ts": s["max_ts"]}
            except Exception:
                stats = None
        return jsonify(probe=probe, window=window_label or "all",
                       count=len(readings_out), stats=stats, readings=readings_out)

    @bp.get("/audit/verify")
    def audit_verify():
        """Report tamper-evident audit-chain integrity (auth required)."""
        if not _check_auth():
            return _deny_unauthorized()
        return jsonify(AUDIT.verify())

    @bp.post("/provision")
    def provision():
        if not _check_auth():
            return _deny_unauthorized()
        data = _json_body()
        host = (data.get("host") or "").strip()
        try:
            port = int(data.get("port") or 80)
            if not (1 <= port <= 65535):
                raise ValueError
        except (ValueError, TypeError):
            return jsonify(ok=False, error="invalid port"), 400
        # Guarded like `port` above, which sits three lines up: both come out of
        # the same untrusted body, and a non-numeric interval or a non-string
        # token escaped as an unhandled exception and 500ed.
        try:
            interval_ms = int(float(data.get("interval_ms") or data.get("interval") or 5000))
        except (ValueError, TypeError, OverflowError):
            return jsonify(ok=False, error="invalid interval"), 400
        # Clamped to what the probe accepts: uint32 milliseconds, floored at the
        # firmware's own minimum (esp32_temp_probe.ino: `interval < 500 ? 500`).
        interval_ms = max(500, min(interval_ms, 4_294_967_295))
        # Optional per-probe DS18B20 resolution (9..12); omitted -> probe keeps its own.
        res_bits = data.get("resolution_bits")
        raw_tok = data.get("token")
        if raw_tok is not None and not isinstance(raw_tok, str):
            # Refused rather than str()-coerced: silently sending a probe the
            # text of a JSON object as its device token would provision it with
            # a credential that can never authenticate, and report success.
            return jsonify(ok=False, error="invalid token"), 400
        tok = (raw_tok or TOKEN or "").strip()
        base = public_base().rstrip("/")

        # (host, port, probe_id). The id rides along so the threshold watch can be
        # resolved per probe below — without it this endpoint could not send the
        # watch at all, so the documented manual push was unable to arm or
        # disarm it in any firmware, whatever Settings showed.
        discovered = _iter_probes()
        targets: List[Tuple[str, int, str]] = []
        if host:
            # An explicit host comes straight from the request body; validate it
            # so /provision can't be used to SSRF the hub's own local services or
            # the cloud-metadata endpoint. (The host-less branch below only uses
            # mDNS-discovered probes, which are already trusted LAN targets.)
            checked = _checked_provision_target(host)
            if checked is None:
                return jsonify(ok=False, error="host must be a private LAN address"), 400
            # Match the checked address back to a discovered probe so an explicit
            # host still gets ITS OWN limits; "" falls back to the `default`
            # threshold, which is the right answer for an unknown target.
            pid = ""
            for pr in discovered:
                if (pr.get("ip") or "").rstrip(".") == checked or \
                        (pr.get("host") or "").rstrip(".") == host.rstrip("."):
                    pid = pr.get("probe_id") or ""
                    break
            # The checked ADDRESS, not the name: re-resolving at send time is a
            # second answer to the same question, and only one of them was
            # validated. See _checked_provision_target.
            targets.append((checked, port, pid))
        else:
            for pr in discovered:
                target = (pr.get("ip") or pr.get("host") or "").rstrip(".")
                if not target:
                    continue
                # Same LAN check as an explicit host and the auto-provisioner:
                # discovery blanks the ip when a .local name answered off-LAN,
                # and re-resolving that name here could send the token anywhere.
                checked = _checked_provision_target(target)
                if checked is None:
                    log.warning("provision: skipping %s, not a private LAN address", target)
                    continue
                targets.append((checked, int(pr.get("port") or 80),
                                pr.get("probe_id") or ""))

        succeeded: List[str] = []
        failed: List[str] = []
        for h, prt, pid in targets:
            # desired_probe_config owns the watch rule, including the refusal to
            # arm it below DEEP_SLEEP_MIN_MS — so the manual push and the
            # auto-provisioner cannot disagree about what a probe should run.
            # No id, no watch. An explicit host that matches nothing in
            # discovery — a hub restarted before mDNS re-saw the probe, one
            # prune_stale evicted, one whose .local resolved off-LAN — would
            # otherwise be handed alert_thresholds["default"], i.e. this hub's
            # FRIDGE limits pushed onto whatever appliance that address is.
            # The auto-provisioner guards the same way (`if ... and probe_id`),
            # and watch=None makes provision_probe omit the three keys, so the
            # probe keeps what it has.
            watch = None
            if pid:
                want = desired_probe_config(cfg, pid)
                sample_ms = want.get("sample_ms", 0)
                if interval_ms < DEEP_SLEEP_MIN_MS:
                    # desired_probe_config applies this rule to the interval in
                    # CONFIG; this request may be sending a different one. Below
                    # the threshold the probe stays always-on and cannot skip the
                    # radio on a sample wake, so a cadence here would promise
                    # behaviour it will not perform — the exact thing the hub
                    # stopped doing when DEEP_SLEEP_MIN_MS moved into
                    # core/protocol.py.
                    sample_ms = 0
                watch = (want.get("alert_min_c"), want.get("alert_max_c"), sample_ms)
            try:
                if provision_probe(h, prt, base, token=tok, interval_ms=interval_ms,
                                   resolution_bits=res_bits, watch=watch):
                    succeeded.append(f"{h}:{prt}")
                else:
                    failed.append(f"{h}:{prt}")
            except Exception:
                failed.append(f"{h}:{prt}")
        return jsonify(
            ok=bool(succeeded),
            provided_to=succeeded,
            failed=failed,
            total=len(targets),
            success_count=len(succeeded),
            server_base=base,
        )

    def _calibration_offset(probe_id: str) -> float:
        if not probe_id:
            return 0.0
        try:
            return float((cfg.get("calibration_offsets", {}) or {}).get(probe_id, 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _friendly(probe_id: str) -> str:
        try:
            names = cfg.get("probe_names", {}) or {}
            return names.get(probe_id, probe_id) if isinstance(names, dict) else probe_id
        except Exception:
            return probe_id

    def _store(data: dict, remote_addr: str, probe_id: str):
        # Bound the probe id to a safe token before it reaches the DB / CSV / MQTT,
        # and give a reading with no usable id somewhere VISIBLE to land — storing
        # it under "" filed it where no screen shows it and no button removes it.
        probe_id = storage_probe_id(probe_id)
        ts, t_c, t_f = normalize_payload(data)
        # Apply per-probe calibration so the stored value is the corrected
        # temperature (DS18B20 sensors vary by up to ~0.5 °C).
        offset = _calibration_offset(probe_id)
        if offset:
            t_c += offset
            t_f = c_to_f(t_c)

        # Optional humidity -> Vapour Pressure Deficit (grow variant). A
        # temperature-only probe simply omits humidity and stores NULL.
        humidity = extract_humidity(data)
        vpd = None
        if humidity is not None:
            try:
                leaf_offset = (cfg.get("settings", {}) or {}).get("vpd_leaf_offset_c", 0.0)
            except Exception:
                leaf_offset = 0.0
            vpd = compute_vpd(t_c, humidity, leaf_offset)

        # Optional battery level from mains-free probes; missing/invalid -> NULL.
        battery = extract_battery(data)

        # Carry the unambiguous instant when the probe sent one (it stamps in
        # UTC), so the DST fall-back hour doesn't collapse two readings onto one
        # epoch — but NOT when normalize_payload just clamped that stamp for
        # being implausibly far ahead. Keeping the probe's bad epoch beside the
        # clamped ts defeated the clamp entirely: every read orders and filters
        # on epoch, so one drifted probe pinned `latest`, could never be called
        # offline (now - epoch is negative), and kept out-sorting its own
        # corrected readings once its clock synced. is_future_stamp is the same
        # test the clamp uses, floor and all, so an unsynced HUB clock still
        # keeps the probe's true epoch.
        raw_ts = data.get("timestamp") or data.get("ts")
        # None when the stamp was clamped, so append() derives the epoch from
        # the `ts` it actually stored — one value, one clock read, and the two
        # columns cannot disagree. (_clamp_future stamps to microseconds
        # precisely so that derived epoch is still unique per reading; taking a
        # second clock read here instead would have made `ts` and `epoch`
        # describe two different instants a few statements apart.)
        exact_epoch = None if is_future_stamp(raw_ts) else absolute_epoch(raw_ts)
        db.append(ts, t_c, t_f, probe_id=probe_id, humidity=humidity, vpd=vpd,
                  battery=battery, site=sanitize_site(request.headers.get("X-Site")),
                  epoch=exact_epoch)
        HEALTH.record_write()

        if probe_id:
            # In-memory latest-reading registry powers the Prometheus /metrics endpoint.
            LATEST.record(probe_id, t_c, humidity=humidity, vpd=vpd)
            # Optional MQTT publish (Home Assistant auto-discovery); never fatal.
            try:
                MQTT.publish_reading(probe_id, t_c, _friendly(probe_id), humidity=humidity, vpd=vpd)
            except Exception:
                pass
        if discovery and probe_id:
            try:
                # Use ONLY the transport-observed peer address — never a `host`
                # from the body. A body-supplied hostname lands in the discovery
                # registry, and the auto-provisioner then resolves it and POSTs
                # the hub's device token to whatever it points at, which would
                # let any client that can reach /api/ingest exfiltrate the token
                # to an off-LAN address (and hijack a real probe's entry by
                # colliding on its id). The bulk path already did this correctly.
                discovery.update_last_seen(probe_id, host=remote_addr or "",
                                           ip=remote_addr or "")
            except Exception:
                pass

    @bp.post("/ingest")
    def ingest():
        if not _check_auth():
            return _deny_unauthorized()
        if request.content_length and request.content_length > MAX_INGEST_BYTES:
            return jsonify(ok=False, error="payload too large"), 413
        data = _json_body()
        probe_id = request.headers.get("X-Probe-ID") or (data.get("probe_id") or "")
        try:
            _store(data, request.remote_addr or "", probe_id)
        except (ValueError, KeyError, TypeError):
            HEALTH.record_reject()
            return jsonify(ok=False, error="temperature value required"), 400
        except Exception:
            # A genuine storage failure (disk full, DB locked) must surface in the
            # health snapshot, not masquerade as a rejected reading or a bare 500.
            HEALTH.record_failure()
            log.exception("ingest write failed")
            return jsonify(ok=False, error="storage error"), 503
        # Respect the operator's off-switch. `auto_provision: false` means "do not
        # let the hub manage my probes" — it gated only the background pusher, so
        # this reply would have kept overwriting a probe configured by hand (via
        # POST /api/provision or the captive portal) with the hub's global
        # interval, and unlike the pusher there was no way to opt out. Omitting
        # the key is a no-op on the probe (applyHubConfig ignores an absent
        # `config`), so this is safe in both directions.
        if not cfg.get("auto_provision", True):
            return jsonify(ok=True)
        # Ride the hub's desired config home on the reply so a probe can PULL it.
        # The auto-provisioner's push (POST /provision on the probe) only lands if
        # it catches the probe awake, and a deep-sleeping probe serves its HTTP
        # window for ~3 s every Nth wake — on a long interval that is a fraction
        # of a percent of the time, so a settings change could sit undelivered
        # indefinitely. This POST, by contrast, happens every wake and always
        # succeeds. Costs no extra radio time and older firmware ignores the key.
        # Look the override up under the id the row was FILED under. That is
        # storage_probe_id, not sanitize_probe_id: the two agree for every real
        # probe id, but a sender with no usable X-Probe-ID is filed under
        # "unidentified" (so it lands somewhere a screen can show it and a button
        # can remove it) while sanitize_probe_id gives "". Every per-probe lookup
        # in desired_probe_config is guarded by `if probe_id:`, so that "" quietly
        # skipped the settings the operator had just saved on the unidentified
        # probe's own card.
        return jsonify(ok=True,
                       config=desired_probe_config(cfg, storage_probe_id(probe_id)))

    @bp.get("/ingest")
    def ingest_query():
        # Ingest is POST-only (PROTOCOL.md §6). A GET that mutates the log is a
        # drive-by CSRF/poisoning vector (<img src=".../api/ingest?...">) and would
        # leak any ?token= into browser history / server logs / Referer headers.
        return jsonify(ok=False, error="method not allowed; use POST"), 405

    @bp.post("/ingest_csv")
    def ingest_csv():
        # Bulk backlog drain (PROTOCOL.md §7). A probe recovering from an outage
        # (weak freezer Wi-Fi, hub down) can hold thousands of buffered readings;
        # uploading them one-POST-per-reading is slow and burns radio/battery.
        # This takes a whole chunk in one round-trip — CSV (the probe's on-flash
        # buffer format) or JSON — validates each reading exactly like /ingest,
        # and writes them in a single transaction (db.bulk_insert). The
        # single-reading /ingest stays for live readings, so older firmware is
        # unaffected.
        if not _check_auth():
            return _deny_unauthorized()
        if request.content_length and request.content_length > MAX_INGEST_BYTES:
            return jsonify(ok=False, error="payload too large"), 413
        parsed = _parse_batch(request)
        if parsed is None:
            return jsonify(ok=False, error="unparseable batch body"), 400
        rows, unparseable = parsed
        if len(rows) > MAX_BATCH_ROWS:
            return jsonify(ok=False, error="too many rows (max %d)" % MAX_BATCH_ROWS), 413

        header_pid = request.headers.get("X-Probe-ID") or ""
        # Read once. A non-empty label means, by definition, that this batch came
        # from another HUB rather than from a probe -- which changes what
        # request.remote_addr means, and so what may be done with it below.
        site = sanitize_site(request.headers.get("X-Site"))
        valid = []        # (ts, t_c, t_f, probe_id) tuples for bulk_insert
        newest = {}       # probe_id -> (ts, t_c): most-recent accepted reading
        # Rows the parser could not even shape into a reading count as refused
        # too — they are exactly as un-storable as one that fails validation
        # below, and reporting them as zero told a probe draining a truncated
        # buffer that every line had been fine.
        rejected = unparseable
        # Receipt-stamp bulk rows the hub must stamp itself, spread 1 ms apart.
        # Two cases need this, and both are silent data loss without it, because
        # every such row would otherwise land on the SAME millisecond and all but
        # the first would be dropped by the UNIQUE(probe_id, epoch, site) index while
        # the endpoint still answered 200 — so the probe advances its checkpoint
        # and deletes the buffer it just lost:
        #   1. a row with NO timestamp at all, and
        #   2. a row stamped implausibly far in the FUTURE, which normalize_payload
        #      would clamp to "now" independently per row. A probe whose clock ran
        #      ahead during the very outage that filled its buffer drains a whole
        #      backlog of such rows, so this is the common case, not a corner one.
        recv_base = datetime.datetime.now()
        recv_now = recv_base.timestamp()
        synth_key = sanitize_probe_id(header_pid) if header_pid else ""
        with _synth_lock:
            last = _last_synth.get(synth_key)
            if last is not None and last >= recv_base:
                recv_base = last + datetime.timedelta(milliseconds=1)
        synth = 0
        restamped = 0
        for row in rows:
            raw_ts = row.get("timestamp") or row.get("ts")
            if not raw_ts or is_future_stamp(raw_ts, recv_now):
                if raw_ts:
                    restamped += 1
                row = dict(row)
                row["timestamp"] = (recv_base + datetime.timedelta(
                    milliseconds=synth)).isoformat(timespec="milliseconds")
                synth += 1
            try:
                pid = storage_probe_id(row.get("probe_id") or header_pid)
                ts, t_c, t_f = normalize_payload(row)
            except (ValueError, KeyError, TypeError):
                rejected += 1
                continue
            # A buffer line truncated mid-write (a probe whose battery died while
            # appending) still splits into 4 fields — the cut lands in the LAST
            # one, the probe id — so it would be accepted as a real reading filed
            # under a mangled id like "Setpo", inventing a phantom probe. A probe
            # only ever drains its OWN buffer, so a row whose id disagrees with
            # the request's X-Probe-ID is corrupt, not merely unexpected.
            if header_pid and pid and pid != sanitize_probe_id(header_pid):
                rejected += 1
                continue
            offset = _calibration_offset(pid)
            if offset:
                t_c += offset
                t_f = c_to_f(t_c)
            # Carry the optional telemetry the live path stores, so a grow probe
            # draining a backlog doesn't come back as temperature-only.
            humidity = extract_humidity(row)
            vpd = None
            if humidity is not None:
                try:
                    leaf = (cfg.get("settings", {}) or {}).get("vpd_leaf_offset_c", 0.0)
                    vpd = compute_vpd(t_c, humidity, leaf)
                except Exception:  # noqa: BLE001 - VPD is derived; never fail a row
                    vpd = None
            valid.append((ts, t_c, t_f, pid, humidity, vpd, extract_battery(row),
                          absolute_epoch(row.get("timestamp") or row.get("ts"))))
            prev = newest.get(pid)
            if prev is None or ts > prev[0]:
                newest[pid] = (ts, t_c)

        accepted = 0
        if valid:
            try:
                # Batch-level site (X-Site), not per-row: a forwarding hub sends
                # only its own readings, so one label per batch cannot disagree
                # with itself, and it works for the CSV body format too. Empty
                # for a probe posting directly — every reading on a single-site
                # hub — which is what keeps those rows eligible to forward.
                accepted = db.bulk_insert(valid, site=site)
            except Exception:
                HEALTH.record_failure()
                log.exception("batch ingest write failed")
                return jsonify(ok=False, error="storage error"), 503
            for _ in range(accepted):
                HEALTH.record_write()
            # Backfilled breaches used to be recorded HERE, one "worst in this
            # batch" per probe. AlertMonitor._check_missed owns them now, and the
            # move fixes three things this could not:
            #
            #   * one incident, one event. This fired per BATCH, and a probe
            #     drains a backlog in 100-row chunks — a twelve-hour outage at a
            #     7 s cadence is 62 chunks, so one thawing freezer produced up to
            #     62 event rows, each labelled "worst in this chunk".
            #   * it is alerted, not just logged. The old comment called a
            #     backfilled breach "old news by definition" and deliberately did
            #     not notify. A freezer that spent thirteen minutes above its
            #     limit last night is not old news, and the only reason not to
            #     send it was that this runs on a request thread — which is an
            #     argument for moving it to the monitor, not for staying quiet.
            #   * it covers the drip path too. This endpoint is the bulk drain;
            #     a probe reconnecting one reading at a time through /api/ingest
            #     was never covered at all.
            #
            # The rule that kept this from double-logging with the live engine —
            # skip the excursion when it IS the probe's newest row, which mattered
            # on an HQ hub where every forwarded batch comes through here — is
            # preserved there as "a run still open at the newest reading belongs
            # to evaluate()".
            # Reflect current state ONCE per probe (its newest reading) in the
            # Prometheus registry + last-seen, rather than replaying the backlog.
            # MQTT is deliberately left to the live /ingest path so historical
            # rows aren't (re)published to Home Assistant out of order.
            for pid, (_, t_c) in newest.items():
                if not pid:
                    continue
                try:
                    LATEST.record(pid, t_c)
                except Exception:
                    pass
                # ...but only for a probe posting to THIS hub. On a forwarded
                # batch remote_addr is the sending hub, not a probe, so every
                # store's probe ids were being filed in head office's local mDNS
                # registry pointing at that store's hub -- which put them on the
                # Devices grid and in /api/probes as local devices, and handed
                # them to the auto-provisioner, which then POSTed this hub's
                # device token to another hub's address.
                if discovery and not site:
                    try:
                        discovery.update_last_seen(pid, host="", ip=request.remote_addr or "")
                    except Exception:
                        pass
        if synth:
            with _synth_lock:
                end = recv_base + datetime.timedelta(milliseconds=synth - 1)
                if _last_synth.get(synth_key) is None or end > _last_synth[synth_key]:
                    _last_synth[synth_key] = end
        for _ in range(rejected):
            HEALTH.record_reject()
        if restamped:
            # Surface it: a probe whose clock ran ahead is silently having its
            # chronology rewritten to drain time, and neither side would
            # otherwise report anything. Also returned so the probe (and a
            # support transcript) can see it happened.
            log.warning("ingest_csv: re-stamped %d/%d future-dated row(s) from probe=%r "
                        "— check the probe's clock (NTP) or the hub's",
                        restamped, len(rows), header_pid or "?")
        # Alert-lifecycle events, optional and JSON-only. A probe never sends
        # these — only a forwarding hub does, carrying what its OWN alert engine
        # decided against its OWN thresholds. That is a different record from the
        # readings beside them and the one an auditor asks for, so it rides the
        # same request rather than needing its own endpoint, auth path and
        # failure mode: one round trip, and either both land or neither does.
        events_in = _batch_events(request)
        events_ok = 0
        if events_in:
            for ev in events_in[:MAX_BATCH_ROWS]:
                try:
                    # `epoch` is hub-to-hub only (PROTOCOL.md §5.2) and a probe
                    # never sends events at all. Absent -> derived from the
                    # stamp exactly as before.
                    db.record_event(str(ev.get("kind") or ""),
                                    sanitize_probe_id(ev.get("probe_id") or ""),
                                    temperature_c=ev.get("temperature_c"),
                                    limit=ev.get("limit_c"),
                                    ts=ev.get("timestamp") or ev.get("ts"),
                                    epoch=ev.get("epoch"),
                                    site=site)
                    events_ok += 1
                except Exception:  # noqa: BLE001 - an event must never fail readings
                    pass
        return jsonify(ok=True, accepted=accepted, rejected=rejected,
                       restamped=restamped, events=events_ok)

    return bp

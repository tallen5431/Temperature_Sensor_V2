"""Background thread that evaluates threshold alerts and runs DB maintenance.

This runs independently of the dashboard, so notifications fire even when no
browser is open — which is the whole point of an alerting product.  It also
applies the data-retention policy on a slow cadence.
"""
from __future__ import annotations

import datetime
import logging
import queue
import threading
import time

from core.alerts import (HELD, evaluate, evaluate_offline, evaluate_rate,
                         find_missed_excursions, format_event)
from core.applog import HEALTH
from core.db import iso_to_epoch
from core.heartbeat import Heartbeat
from core.notifications import Notifier, send_email
from core.status import (REPORTING_LOOKBACK_SEC, probe_fresh_window,
                         probe_prune_window)

log = logging.getLogger("hub.alert_monitor")

# Track probes for offline detection if they reported within this window.
#
# It is NOT what stops a long-retired probe alerting forever — the state machine
# does that: `offline` fires only on the online->offline transition, so a
# permanently silent probe produces exactly one event however long it is tracked.
# What the bound actually did was lose the ALL-CLEAR. evaluate_offline rebuilds
# its state from the probes it is given, so once a probe had been silent longer
# than the window it fell out of the set, `committed="offline"` was forgotten,
# and its return was re-seeded as "online" with no transition — no event, no
# notification, no row in the event log. A walk-in freezer whose hub lost the
# network for a weekend came back with nobody told it was back.
#
# So it matches core.status.REPORTING_LOOKBACK_SEC instead: the alert monitor
# now agrees with the Devices grid, Diagnostics and the /api probe counts about
# which probes still exist. Probes that are genuinely gone are dropped by
# _forget_deleted_probes, which is an explicit rule rather than an age.
OFFLINE_MONITOR_WINDOW_SEC = REPORTING_LOOKBACK_SEC

# Alerting judges THIS hub's own probes only. '' is the site label a locally
# ingested reading carries; a forwarded one carries its store's name.
#
# Head office holds every store's readings but none of their configuration —
# thresholds, reporting intervals and calibration are per hub and are not
# forwarded. Re-deriving alarms from them therefore applies the WRONG config, and
# does it confidently:
#
#   * an HQ that runs fridges (0..8 C) mailed a LOW alarm for every healthy store
#     freezer sitting at -19 C;
#   * a store probe on a 15-minute deep-sleep cadence was judged against HQ's own
#     300 s window and flagged offline while it was working perfectly;
#   * and every genuine store breach landed in HQ's event log twice — once
#     forwarded from the store, once re-derived here.
#
# The store hub is the authority on its own probes: it has the limits, the
# cooldown and the deadband, and it forwards the resulting events. Head office
# aggregates and displays them. Forwarded readings stay fully visible on the
# dashboard, chart, exports and event log — they are simply not re-judged.
OWN_SITE = ""


# The hub's own "still watching" mark, kept in the durable meta table so it
# survives the outage it is there to measure. Written at most once a minute,
# after a clean cycle, so its age on the next start is how long nothing was
# watching (to within about a minute).
ALIVE_KEY = "monitor_alive_epoch"
ALIVE_EVERY_SEC = 60
# Shorter gaps are an ordinary restart (an update, a settings change) and not
# worth interrupting anyone for.
GAP_ALERT_SEC = 300


class AlertMonitor(threading.Thread):
    def __init__(self, db, cfg, notifier=None, period_sec: int = 30, discovery=None):
        super().__init__(daemon=True)
        self.db = db
        self.cfg = cfg
        self.notifier = notifier or Notifier(cfg)
        self.period_sec = int(period_sec)
        # Optional discovery handle so registry pruning runs on this always-on
        # thread — otherwise prune only happens when the auto-provisioner is on.
        self.discovery = discovery
        self._stop_event = threading.Event()
        self._states: dict = {}
        self._rate_states: dict = {}
        self._offline_states: dict = {}
        self._offline_seeded = False
        # Highest readings.id examined for excursions that came and went between
        # two cycles (see _check_missed). None until the first sweep, which seeds
        # it at the end of the table and scans nothing, so restarting the hub does
        # not re-announce history already on disk.
        self._scanned_id = None
        # Per-probe trailing condition of the last backfill sweep, so a breach
        # that spans two sweeps is not re-detected as new in the second (see
        # core.alerts.find_missed_excursions' ``state`` argument).
        self._missed_states: dict = {}
        self._last_purge = 0.0
        self._last_prune = 0.0
        # Date of a daily summary already handed to the notification worker, so
        # a wedged SMTP host cannot queue one every cycle until midnight.
        self._summary_inflight: str | None = None
        # Notifications are sent on a dedicated worker so a slow/black-holed SMTP
        # or webhook (whose timeouts don't even bound DNS resolution) can't stall
        # alert evaluation, offline detection, and retention on the monitor loop.
        self._notify_q: "queue.Queue" = queue.Queue(maxsize=500)
        self._notify_thread: threading.Thread | None = None
        # Outbound dead man's switch (core/heartbeat.py). Ticked from run() only
        # after a clean cycle, so a monitor that is wedged or erroring stops
        # pinging exactly as a dead PC does.
        self.heartbeat = Heartbeat(cfg, HEALTH)
        self._last_alive_mark = 0.0

    def stop(self):
        self._stop_event.set()
        # Non-blocking: if the queue is full (worker wedged on a slow SMTP send),
        # don't block shutdown — the worker also exits on _stop_event.
        try:
            self._notify_q.put_nowait(None)  # unblock the dispatch worker
        except queue.Full:
            pass

    def _dispatch(self, ev: dict) -> None:
        """Hand an event to the async worker when the monitor is running; fall
        back to an inline send when called directly (e.g. unit tests) so the
        behaviour stays synchronous and observable there."""
        if self._notify_thread and self._notify_thread.is_alive():
            try:
                self._notify_q.put_nowait(ev)
            except queue.Full:
                HEALTH.record_notify_dropped()
                log.warning("notification queue full; dropping %s alert for %s",
                            ev.get("kind"), ev.get("probe_id"))
        else:
            self._send(ev)

    def _send(self, ev: dict) -> None:
        """Dispatch to the channels and COUNT anything that did not get through.

        Notifier.dispatch reports a dead channel by returning ``ok=False`` rather
        than raising — send_email/send_webhook catch their own errors — so a
        bare try/except sees a clean run and the operator is never told. That is
        the failure this counter exists for: the dashboard still shows the
        breach and the event log still records it, so an undelivered alert looks
        exactly like a delivered one.
        """
        if ev.get("kind") == "_daily_summary":
            self._send_daily_summary(ev)
            return
        try:
            results = self.notifier.dispatch(ev) or []
        except Exception as e:  # noqa: BLE001 - a channel error must not kill the worker
            HEALTH.record_notify_failure()
            log.warning("notification dispatch error: %s", e)
            return
        failed = [ch for ch, ok, _ in results if not ok]
        if failed:
            HEALTH.record_notify_failure(len(failed))
            log.warning("notification for %s not delivered via %s",
                        ev.get("probe_id"), ", ".join(failed))

    def _dispatch_loop(self) -> None:
        while True:
            ev = self._notify_q.get()
            if ev is None:  # sentinel from stop()
                return
            try:
                self._send(ev)
            except Exception:  # noqa: BLE001 - one bad item must not end the worker
                # _send guards its own channel errors, but everything it reaches
                # runs on this thread, and a worker that dies leaves every later
                # alert to the inline fallback on the monitor loop — the exact
                # stall this thread exists to prevent, and silently.
                log.exception("notification dispatch failed for %s", ev.get("kind"))

    def _readings(self) -> dict:
        """Latest reading per probe, limited to recent data so we don't alert on
        a stale value from a probe that has gone offline.

        Freshness is judged PER PROBE. ``alert_freshness_sec`` (600 s) is a flat
        global, but a deep-sleeping probe legitimately reports only every
        interval — on a 15-minute cadence it is "stale" by that flat rule for a
        third of every cycle, so it flickers in and out of the alert engine while
        every other surface (dashboard, cards, offline detection) correctly calls
        it online via ``probe_fresh_window``. Each probe now gets the larger of
        the flat window and its own fresh window, so the alert engine agrees with
        the rest of the hub instead of contradicting it.
        """
        flat = int(self.cfg.get("alert_freshness_sec", 600) or 600)
        # Query wide enough to cover the slowest probe, then filter per probe.
        try:
            widest = max([flat] + [int(probe_fresh_window(self.cfg, pid))
                                   for pid in ((self.cfg.get("probe_intervals") or {}).keys())]
                         + [int(probe_fresh_window(self.cfg, None))])
        except Exception:  # noqa: BLE001 - config is user-editable
            widest = flat
        df = self.db.latest_per_probe(window_seconds=widest, site=OWN_SITE)
        now = time.time()
        out = {}
        for _, row in df.iterrows():
            pid = row["probe_id"]
            if pid is None or str(pid).strip() == "":
                continue
            try:
                allowed = max(flat, float(probe_fresh_window(self.cfg, pid)))
            except Exception:  # noqa: BLE001
                allowed = flat
            # From the stored epoch, not the wall-clock ``ts`` string: in the
            # repeated DST fall-back hour that string reads as the FIRST 01:30,
            # every fresh reading looked an hour old, and live alerts stopped.
            try:
                ep = row.get("epoch")
                if ep is None or ep != ep:          # missing or NaN
                    ep = iso_to_epoch(str(row["timestamp"]))
                age = now - float(ep)
            except Exception:  # noqa: BLE001 - a bad stamp shouldn't drop the probe
                age = 0.0
            if age > allowed:
                continue
            try:
                out[pid] = float(row["temperature_c"])
            except (TypeError, ValueError):
                continue
        return out

    def check_once(self) -> list:
        # Evaluation, the durable event log and the held-breach registry always
        # run so the dashboard stays truthful even with notifications switched
        # off — only Notifier dispatch is gated on the master switch.
        conf = self.cfg.get("notifications", {}) or {}
        notify = bool(conf.get("enabled"))
        cooldown = int(conf.get("cooldown_sec", 1800) or 1800)

        names = self.cfg.get("probe_names", {}) or {}
        all_events: list = []

        # --- threshold alerts ---
        thresholds = self.cfg.get("alert_thresholds", {}) or {}
        readings = self._readings()
        # Captured BEFORE evaluate revises it: "which probes was the live engine
        # holding a breach for when this cycle began?". That is the question the
        # backfill sweep needs answered to know whose incident a carried-in run
        # is — after evaluate runs, a breach it just cleared already reads 'ok'.
        live_open = {pid for pid, st in self._states.items()
                     if st.get("condition") in ("high", "low")}
        events, self._states = evaluate(
            readings, thresholds, self._states,
            cooldown_sec=cooldown,
            notify_recovery=bool(conf.get("notify_recovery", True)),
            hysteresis=self._hysteresis(),
        )
        all_events.extend(events)

        # --- excursions that came and went between cycles (backfill) ---
        # After evaluate(), so a run still open at the newest reading is reported
        # by the live path and this one leaves it alone — they can never both
        # claim the same incident.
        all_events.extend(self._check_missed(live_open))

        # --- rate-of-change alerts ---
        all_events.extend(self._check_rate(readings, cooldown))

        # --- offline / back-online alerts ---
        # Guarded like the backfill and rate checks. evaluate() has already
        # committed this cycle's new states, so an exception here used to abort
        # the cycle before its HIGH event was logged or sent, and the next cycle
        # saw no transition: the breach went unannounced until the cooldown.
        if conf.get("offline_alerts", True):
            try:
                all_events.extend(self._check_offline())
            except Exception:  # noqa: BLE001 - must not swallow this cycle's alerts
                log.exception("offline check failed; skipping it this cycle")

        # Publish which probes are currently held in a breach so the dashboard
        # can explain a banner that outlives the raw limit (hysteresis hold).
        HELD.set_states({pid: st.get("condition") for pid, st in self._states.items()
                         if st.get("condition") in ("high", "low")})

        for ev in all_events:
            # State TRANSITIONS go to the durable event log; threshold cooldown
            # reminders do not (one sustained problem would flood it with
            # duplicates). Rate events are already cooldown-bounded, so every
            # emitted one is recorded.
            if ev.get("kind") == "rate" or ev.get("transition", True):
                self._record_event(ev)
            if notify:
                subject, message = format_event(ev, names)
                self._dispatch({**ev, "subject": subject, "message": message})
        return all_events

    def _record_event(self, ev: dict) -> None:
        """Persist an event to the database's event log.

        Guarded so a DB hiccup (or a store without event support) can never
        kill the monitor loop — the log is best-effort, alerting is not.
        """
        try:
            # Backfilled events are stamped when they HAPPENED, not when they were
            # discovered. Recorded at discovery, a freezer that went out of range
            # during a two-hour outage appears in Recent events as "just now" —
            # which is both false and the one detail that makes the row
            # actionable. Every other kind is judged live, so now is correct.
            ts = None
            if ev.get("kind") == "missed" and ev.get("start_epoch"):
                try:
                    ts = datetime.datetime.fromtimestamp(
                        float(ev["start_epoch"])).isoformat(timespec="seconds")
                except (TypeError, ValueError, OSError, OverflowError):
                    ts = None
            self.db.record_event(ev.get("kind", ""), ev.get("probe_id", ""),
                                 temperature_c=ev.get("temperature_c"),
                                 limit=ev.get("limit"), ts=ts)
        except Exception as e:  # noqa: BLE001
            log.debug("could not record %s event: %s", ev.get("kind"), e)

    def _check_rate(self, readings: dict, cooldown_sec: int) -> list:
        """Rate-of-change alerts: pair each fresh probe's latest reading with
        the one closest to ``rate_window_min`` ago and hand both to the pure
        :func:`core.alerts.evaluate_rate`."""
        try:
            rate_c = float(self.cfg.get("rate_alert_c", 0.0) or 0.0)
        except (TypeError, ValueError):
            rate_c = 0.0
        if rate_c <= 0:
            self._rate_states = {}
            return []
        try:
            window_min = max(1, int(self.cfg.get("rate_window_min", 10) or 10))
        except (TypeError, ValueError):
            window_min = 10
        pairs = {}
        for pid, latest_c in readings.items():
            try:
                # The true window-old sample (index-backed, exact). Do NOT use
                # fetch_readings()[0]: it caps to the most-recent N rows first, so
                # on a high-cadence probe its oldest row is only ~N-old, not
                # window-old, which understates the delta and misses a rate alert.
                past_c = self.db.oldest_temp_c_in_window(pid, window_min * 60)
            except Exception:  # noqa: BLE001 - a read error must not kill the cycle
                continue
            if past_c is not None:
                pairs[pid] = (latest_c, past_c)
        events, self._rate_states = evaluate_rate(
            pairs, rate_c, window_min, self._rate_states, cooldown_sec=cooldown_sec)
        return events

    def _hysteresis(self) -> float:
        """Deadband (°C) a probe must clear before a breach is considered over —
        stops a noisy sensor at the limit from flapping high→ok→high."""
        try:
            return max(0.0, float(self.cfg.get("alert_hysteresis_c", 0.5)))
        except (TypeError, ValueError):
            return 0.5

    def _recover_holds(self, windows: dict) -> dict:
        """Per-probe back-online confirmation window (see ``evaluate_offline``).

        Read from ``notifications.flap_grace_sec``: absent/None self-tunes to each
        probe's own offline window (a probe is trusted "back" once it has been
        steady for as long as it took to call it offline — damps a spotty link
        without extra tuning); a positive number pins the hold for every probe;
        ``0`` disables damping (recovery reported on the first fresh reading).
        """
        conf = self.cfg.get("notifications", {}) or {}
        raw = conf.get("flap_grace_sec")
        if raw is None:
            return dict(windows)
        try:
            sec = max(0, int(raw))
        except (TypeError, ValueError):
            return dict(windows)
        return {pid: sec for pid in windows}

    # A hub that has been off for a week must not wake up and send a hundred
    # e-mails. Take at most this many newly-arrived rows in one sweep, and report
    # at most this many runs per probe; anything beyond is logged, because
    # silently dropping it would read as "nothing happened".
    MISSED_SCAN_MAX_ROWS = 50_000
    MISSED_MAX_PER_CYCLE = 3

    def _check_missed(self, live_open=frozenset()) -> list:
        """Excursions that began AND ended without the live evaluator seeing one.

        ``evaluate`` judges one reading per probe per cycle — the latest. A breach
        that starts and clears in between is stored, drawn on the chart, and never
        alerted. The threshold watch makes that the normal shape of a hub outage:
        the probe buffers every sample to flash while it cannot reach the hub,
        then flushes the lot, so a freezer that failed and recovered inside the
        outage arrives purely as history.

        Keyed on ``readings.id`` — ARRIVAL — rather than on the newest timestamp.
        A watermark on time cannot see a backlog at all: those readings are old by
        timestamp and new by arrival, so "nothing newer than last time" is exactly
        what a flush looks like. That is not an edge case either; the hub restart
        that ends an outage is followed immediately by the flush that outage
        caused, so the timestamp watermark missed the single case this exists for.

        The first sweep seeds the watermark at the current end of the table and
        scans nothing, so restarting the hub does not re-announce history already
        on disk — while anything that lands afterwards is examined however old it
        claims to be.
        """
        thresholds = self.cfg.get("alert_thresholds", {}) or {}
        try:
            if self._scanned_id is None or not thresholds:
                # With no limits set, keep the watermark moving: otherwise
                # restoring limits later scans everything that arrived while
                # unmonitored and reports it as "missed while the hub was not
                # watching", which it wasn't.
                self._scanned_id = self.db.max_reading_id()
                return []
            rows = self.db.readings_since_id(self._scanned_id,
                                             limit=self.MISSED_SCAN_MAX_ROWS,
                                             site=OWN_SITE)
        except Exception:  # noqa: BLE001 - a read error must not kill the cycle
            return []
        if not rows:
            return []
        self._scanned_id = rows[-1][0]

        by_probe: dict = {}
        for _row_id, pid, epoch, temp_c in rows:
            if not pid or str(pid).startswith("DEMO-"):
                continue
            by_probe.setdefault(pid, []).append((epoch, temp_c))

        events: list = []
        for pid, probe_rows in by_probe.items():
            thr = thresholds.get(pid) or thresholds.get("default") or {}
            if thr.get("min") is None and thr.get("max") is None:
                continue
            found = find_missed_excursions(
                probe_rows, thr, probe_id=pid, hysteresis=self._hysteresis(),
                # Carried across cycles: the sweep sees rows a chunk at a time,
                # so an excursion that spans two chunks would otherwise look
                # brand new in the second and be reported as "missed" on
                # recovery — an incident the live path had already alerted.
                state=self._missed_states.setdefault(pid, {}),
                # Only suppress a carried-in run when the live engine really is
                # holding this probe's breach. A backfilled excursion is old
                # enough that _readings() keeps it out of evaluate() entirely,
                # so nothing else would ever report it.
                live_open=(pid in live_open))
            if len(found) > self.MISSED_MAX_PER_CYCLE:
                log.warning("%s: %d missed excursions in one backfill; reporting the "
                            "first %d — see the chart for the rest",
                            pid, len(found), self.MISSED_MAX_PER_CYCLE)
                found = found[:self.MISSED_MAX_PER_CYCLE]
            events.extend(found)
        return events

    def _check_offline(self) -> list:
        last_epochs = self.db.last_reading_epoch_per_probe(
            window_seconds=OFFLINE_MONITOR_WINDOW_SEC, site=OWN_SITE)
        # Synthetic demo probes stop "reporting" the moment demo mode is turned
        # off — never alert on them.
        last_epochs = {pid: ep for pid, ep in last_epochs.items()
                       if not str(pid).startswith("DEMO-")}
        # Judge each probe against its own fresh window (floored at
        # offline_after_sec) so a slow deep-sleep cadence is not flagged
        # offline between wakes — the same rule every UI surface uses.
        windows = {pid: probe_fresh_window(self.cfg, pid) for pid in last_epochs}
        events, self._offline_states = evaluate_offline(
            last_epochs, self._offline_states, offline_after_sec=windows,
            recover_hold_sec=self._recover_holds(windows))
        # The first cycle just records current state so we don't emit a burst of
        # "offline" for probes that were already silent when the hub started.
        if not self._offline_seeded:
            self._offline_seeded = True
            return []
        return events

    def maybe_purge(self):
        try:
            days = int(self.cfg.get("retention_days", 0) or 0)
        except (TypeError, ValueError):
            days = 0
        if days <= 0:
            return
        now = time.time()
        if now - self._last_purge < 3600:  # at most hourly
            return
        self._last_purge = now
        try:
            removed = self.db.purge_older_than(days)
            if removed:
                log.info("retention: purged %d reading(s) older than %d days", removed, days)
        except Exception as e:  # noqa: BLE001
            log.warning("retention purge failed: %s", e)

    def maybe_prune_probes(self):
        """Evict long-gone probes from the discovery registry on a slow cadence,
        independent of whether the auto-provisioner is running."""
        now = time.time()
        if now - self._last_prune < 3600:  # at most hourly
            return
        self._last_prune = now
        self._forget_deleted_probes()
        if self.discovery is None or not hasattr(self.discovery, "prune_stale"):
            return
        try:
            # Same rule the provisioner's pruner uses — a flat window here would
            # evict a deep-sleeping probe between posts and undo that protection.
            self.discovery.prune_stale(int(probe_prune_window(self.cfg)))
        except Exception as e:  # noqa: BLE001
            log.warning("probe prune failed: %s", e)

    def _forget_deleted_probes(self) -> None:
        """Drop alert state for probes whose data is no longer in the store.

        ``evaluate`` copies the previous states forward and only revises probes
        that reported this cycle, which is deliberate — it is what keeps a breach
        held while a probe is silent, so the cards can say ALARM · NO SIGNAL.
        But it also means "remove device" left the probe's ``high``/``low`` state
        behind forever: ``HELD`` kept publishing an alarm for a device that no
        longer exists, and the same id re-added later would start life already in
        breach. Deleting the readings is the operator saying this probe is gone,
        so take them at their word — on the same hourly cadence as the registry
        prune, and only for probes with no rows at all, so a merely-silent probe
        keeps its open incident.

        This is also the ONLY thing bounding the connectivity and backfill maps
        now that offline tracking is no longer capped at a day (see
        ``OFFLINE_MONITOR_WINDOW_SEC``) — an explicit "the operator deleted it"
        rule in place of an age that was silently dropping the all-clear.
        """
        maps = (self._states, self._rate_states, self._offline_states,
                self._missed_states)
        if not any(maps):
            return
        try:
            known = set(self.db.probe_ids() or ())
        except Exception as e:  # noqa: BLE001 - never break the monitor on a read
            log.debug("could not list probe ids for state prune: %s", e)
            return
        for states in maps:
            for pid in [p for p in states if p not in known]:
                states.pop(pid, None)

    def maybe_daily_summary(self, now: datetime.datetime | None = None) -> bool:
        """Send the once-a-day summary email when due. Returns True when sent.

        Gated on ``notifications.daily_summary.enabled`` and the email channel
        being enabled; the last-sent date persisted in the config keeps it to
        one email per day across restarts. A failed send is not recorded, so
        it retries on the next cycle instead of silently skipping a day.

        The SMTP call goes to the ``alert-dispatch`` worker, for the reason
        every other notification does: a black-holed mail host blocks for the
        connect timeout plus an unbounded DNS resolve, and this is called from
        ``run()``. Because the date is only written on SUCCESS, a permanently
        failing host was retried EVERY cycle from the configured hour until
        midnight — ~1900 blocking attempts a day, each one delaying threshold
        evaluation, the backfill sweep and offline detection. ``_summary_inflight``
        keeps at most one attempt outstanding while preserving that retry.

        Returns True when the summary was sent, or handed to the worker to send.
        """
        conf = self.cfg.get("notifications", {}) or {}
        ds = conf.get("daily_summary", {}) or {}
        if not ds.get("enabled"):
            return False
        email = conf.get("email", {}) or {}
        if not email.get("enabled"):
            return False
        try:
            hour = int(ds.get("hour", 8))
        except (TypeError, ValueError):
            hour = 8
        now_dt = now if now is not None else datetime.datetime.now()
        if now_dt.hour < hour:
            return False
        today = now_dt.strftime("%Y-%m-%d")
        if self.cfg.get("daily_summary_last_sent") == today:
            return False
        if self._summary_inflight == today:
            return False              # one attempt at a time; it clears on finish
        subject, body = self._compose_daily_summary(today)
        item = {"kind": "_daily_summary", "date": today, "email": dict(email),
                "subject": subject, "message": body}
        if self._notify_thread and self._notify_thread.is_alive():
            # Set BEFORE the hand-off, cleared if the hand-off fails. The other
            # order is a race the worker wins often enough to matter: it can
            # drain the item and clear the flag (a no-op, because the flag is
            # still None) before this thread assigns it — and then nothing ever
            # clears it again, so the day's retry is wedged for good.
            self._summary_inflight = today
            try:
                self._notify_q.put_nowait(item)
            except queue.Full:
                self._summary_inflight = None
                HEALTH.record_notify_dropped()
                log.warning("notification queue full; dropping the daily summary")
                return False
            return True
        # No worker (unit tests, or a monitor driven directly): send inline so
        # the result is synchronous and observable, exactly as it used to be.
        return self._send_daily_summary(item)

    def _send_daily_summary(self, item: dict) -> bool:
        """Actually send one composed summary and record the outcome.

        Runs on the notification worker in production. The last-sent date is
        written HERE, not by the caller, because an async send cannot report
        back to it.
        """
        date = item.get("date") or ""
        try:
            ok, info = send_email(item.get("email") or {}, item.get("subject", ""),
                                  item.get("message", ""))
        except Exception as e:  # noqa: BLE001 - must not kill the worker
            ok, info = False, str(e)
        finally:
            if self._summary_inflight == date:
                self._summary_inflight = None
        if not ok:
            # Counted, not just logged: a summary that has silently failed for a
            # week was invisible to /api/health and the Diagnostics page.
            HEALTH.record_notify_failure()
            log.warning("daily summary email failed: %s", info)
            return False
        try:
            # cfg.set writes config.json. On a full or read-only disk it raises,
            # and this runs ON the notification worker — an escape here would
            # take that thread down and leave every later alert to the inline
            # fallback on the monitor loop, which is the stall the worker exists
            # to prevent. The mail did go out; failing to record that is worth a
            # duplicate summary tomorrow, not a dead worker.
            self.cfg.set("daily_summary_last_sent", date)
        except Exception as e:  # noqa: BLE001
            log.warning("daily summary sent but not recorded (%s); it may repeat", e)
        log.info("daily summary sent for %s", date)
        return True

    def _compose_daily_summary(self, date_str: str) -> tuple:
        """Per-probe min/avg/max over the last 24 h plus the current reading."""
        names = self.cfg.get("probe_names", {}) or {}
        try:
            stats = self.db.stats_per_probe(86400) or {}
        except Exception:  # noqa: BLE001
            stats = {}
        current: dict = {}
        try:
            df = self.db.latest_per_probe(window_seconds=86400)
            for _, row in df.iterrows():
                try:
                    current[row["probe_id"]] = float(row["temperature_c"])
                except (TypeError, ValueError):
                    continue
        except Exception:  # noqa: BLE001
            pass
        lines = [f"Setpoint daily summary for {date_str}", ""]
        for pid in sorted(stats):
            s = stats[pid]
            label = names.get(pid, pid) or "(unlabelled)"
            line = (f"{label}: min {s['min']:.1f}°C / avg {s['avg']:.1f}°C / "
                    f"max {s['max']:.1f}°C over 24 h ({s['count']} readings)")
            if pid in current:
                line += f"; now {current[pid]:.1f}°C"
            lines.append(line)
        if not stats:
            lines.append("No readings in the last 24 hours.")
        return f"Setpoint daily summary — {date_str}", "\n".join(lines)

    def mark_alive(self, now: float | None = None) -> None:
        """Record that monitoring is working right now (rate-limited)."""
        now = time.time() if now is None else now
        if now - self._last_alive_mark < ALIVE_EVERY_SEC:
            return
        try:
            self.db.meta_set(ALIVE_KEY, f"{now:.0f}")
            self._last_alive_mark = now
        except Exception as e:  # noqa: BLE001 - the mark is a nicety, monitoring is not
            log.debug("could not record monitor alive mark: %s", e)

    def check_restart_gap(self, now: float | None = None) -> dict | None:
        """On startup: was the hub away long enough that someone should know?

        Every alarm comes from this loop, so the time it was not running is time
        nobody was protected — after a power cut, a Windows Update restart, or a
        sleep. The heartbeat tells an outside service while it happens; this
        tells the operator afterwards, with the window to go and check. Returns
        the event it raised, or None.
        """
        now = time.time() if now is None else now
        try:
            last = float(self.db.meta_get(ALIVE_KEY, "") or 0)
        except Exception:  # noqa: BLE001 - unreadable mark: nothing to report
            last = 0.0
        if not last or now - last < GAP_ALERT_SEC:
            return None
        ev = {"probe_id": "", "kind": "hub_down", "start_epoch": last, "end_epoch": now}
        try:
            self.db.record_event("hub_down", "", epoch=last)
            self.db.record_event("hub_up", "", epoch=now)
        except Exception as e:  # noqa: BLE001
            log.warning("could not record hub outage: %s", e)
        log.warning("hub was not monitoring for %d min (since %s)",
                    int(now - last) // 60, datetime.datetime.fromtimestamp(last))
        conf = self.cfg.get("notifications", {}) or {}
        if conf.get("enabled"):
            subject, message = format_event(ev, {})
            self._dispatch({**ev, "subject": subject, "message": message})
        return ev

    def run(self):
        log.info("alert monitor started (checking every %s s)", self.period_sec)
        self._notify_thread = threading.Thread(
            target=self._dispatch_loop, name="alert-dispatch", daemon=True)
        self._notify_thread.start()
        try:
            self.check_restart_gap()
        except Exception as e:  # noqa: BLE001 - must never stop monitoring starting
            log.warning("restart-gap check failed: %s", e)
        while not self._stop_event.is_set():
            try:
                self.check_once()
                self.maybe_purge()
                self.maybe_prune_probes()
                self.maybe_daily_summary()
            except Exception as e:  # noqa: BLE001
                log.warning("alert monitor cycle error: %s", e)
            else:
                try:
                    self.heartbeat.tick()
                except Exception as e:  # noqa: BLE001 - never let it end the loop
                    log.warning("heartbeat error: %s", e)
                self.mark_alive()
            self._stop_event.wait(self.period_sec)
        self._notify_q.put(None)  # ensure the worker exits even without stop()

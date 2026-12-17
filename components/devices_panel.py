import datetime
import logging

import pandas as pd
from dash import html, dcc, Output, Input, State, no_update, ALL
import dash_bootstrap_components as dbc

from components.probe_details import (checked_at, fetch_probe_status, find_probe,
                                      not_answering_message, probe_page_url,
                                      status_rows)
from core.probes import discovered_probes, probe_address
from core.protocol import DEEP_SLEEP_MIN_MS
from core.status import limits_for, probe_fresh_window, probe_state
from core.metrics import LATEST
from core.alerts import HELD
from core.storage import UNIDENTIFIED_PROBE_ID
from core import units

log = logging.getLogger("hub.devices")


# --- Unit conversion helpers -------------------------------------------------
# The dashboard's unit toggle (temp-unit-store) affects DISPLAY only; config
# always stores Celsius. The arithmetic lives in core.units; these thin aliases
# pin the 2-decimal rounding the edit form wants, so an operator sees 35.6 in a
# number input rather than 35.60000000000001. Absolute temperatures (thresholds)
# and temperature DELTAS (the calibration offset) convert differently -- see
# core.units for why.

def _unit_symbol(unit):
    return units.unit_symbol(unit)


def temp_c_to_unit(temp_c, unit):
    """Convert an absolute Celsius temperature to ``unit`` for display."""
    v = units.to_unit(temp_c, unit, ndigits=2)
    return v + 0.0 if isinstance(v, float) else v      # never show "-0.0"


def temp_unit_to_c(value, unit):
    """Convert an absolute temperature entered in ``unit`` back to Celsius.

    Stored to 4 decimals, displayed to 2: storing at 2 made °F limits drift on
    the round trip (40 °F -> 4.44 °C -> 39.99 °F, 0 °F -> -0.0)."""
    return units.from_unit(value, unit, ndigits=4)


def delta_c_to_unit(delta_c, unit):
    """Convert a Celsius temperature DELTA (calibration offset) to ``unit``."""
    return units.delta_to_unit(delta_c, unit, ndigits=2)


def delta_unit_to_c(value, unit):
    """Convert a temperature DELTA entered in ``unit`` back to Celsius."""
    return units.delta_from_unit(value, unit, ndigits=2)


def _humanize_seconds(seconds):
    """Render a reporting interval the way an operator would say it.

    Intervals here span 0.5 s to hours, so a bare seconds count stops being
    readable fast ("reports every 3600 s"). Pure and module-level so it can be
    unit-tested alongside the conversion helpers above.
    """
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return "a while"
    if s < 60:
        return f"{s:g} s"
    if s < 3600:
        m = s / 60.0
        return f"{m:g} minute" + ("" if m == 1 else "s")
    h = s / 3600.0
    return f"{h:g} hour" + ("" if h == 1 else "s")


def cadence_note(plan, check_sec):
    """One line: which of the two cadences this probe is on, and why.

    ``plan`` comes from :func:`provisioning.reporting_plan`, so this cannot
    describe a probe differently from how the hub configures it. ``check_sec`` is
    the between-report cadence as CONFIGURED (Settings → Probes) — needed only for
    the case where it is set but cannot apply, which is silent otherwise and is
    the easiest of the three states to land in by accident: the default check is
    60 s and the default reporting interval is 5 s, so out of the box the watch is
    off no matter how the limits are set.

    Returns ``(text, css_class)``.
    """
    report = _humanize_seconds(plan["report_sec"])
    if plan["watching"]:
        return (f"Checks every {_humanize_seconds(plan['sample_sec'])}, sends every "
                f"{report}. An alert goes out the moment a limit is crossed. The "
                f"readings in between are saved on the probe and arrive with the "
                f"next send.", "text-success d-block mt-2")
    if not plan["has_limit"]:
        return (f"Sends a reading every {report}. Set a limit above to also check "
                f"between sends, so an alert does not wait for the next one.",
                "text-muted d-block mt-2")
    # Below the always-on threshold the probe never sleeps, so there is no radio
    # time to save and the firmware ignores the check cadence entirely. Say that
    # plainly rather than pointing at a setting that cannot help.
    if plan["report_sec"] * 1000 < DEEP_SLEEP_MIN_MS:
        return (f"Sends a reading every {report}, so it is already checking that "
                f"often. Checking between sends applies to probes that send every "
                f"{_humanize_seconds(DEEP_SLEEP_MIN_MS / 1000)} or slower.",
                "text-muted d-block mt-2")
    return (f"Sends a reading every {report}, with no checks in between. To add "
            f"them, the between-send check (Settings → Probes) must be shorter "
            f"than this — it is currently {_humanize_seconds(check_sec)}.",
            "text-warning d-block mt-2")


DevicesLayout = html.Div([
    html.H4('Connected Probes'),
    # NO temp-unit-store here. This page used to carry its own copy, back when the
    # store lived in DashboardLayout and "only one page renders at a time, so the
    # id never collides" was true. The store has since moved to the app shell
    # (components/layout_main.py), which mounts it on EVERY page -- so the copy
    # here became a second component with the same id, live at the same time.
    #
    # That blanked the dashboard. Dash's renderer keys components by id, so the
    # copy inside page-content overwrote the shell's entry; navigating away from
    # Devices tore that subtree down and deleted the entry with it, leaving the
    # still-mounted shell store unreachable ("a nonexistent object was used in an
    # Input"). update_dashboard takes temp-unit-store as an Input, so it never
    # fired again and the dashboard rendered empty until a manual reload. Read the
    # shell's store instead -- it is on this page too, which is why it was moved up.
    dcc.Interval(id='device-refresh', interval=5000, n_intervals=0),
    html.Div(id='device-grid', className='row g-3'),
    # Modal for editing a probe. What almost every edit is actually for — the
    # name and the two alert limits — is visible; the sensor-level tuning that
    # only a handful of deployments ever touch (resolution, calibration) is
    # folded behind "Advanced". The fields stay mounted either way, so the Save
    # callback's States resolve whether or not it was opened.
    dbc.Modal([
        dbc.ModalHeader(dbc.ModalTitle("Edit Probe")),
        dbc.ModalBody([
            html.Div([
                html.Label("Probe ID:", className='fw-bold mb-2'),
                html.Div(id='edit-probe-id-display', className='mb-3 text-muted'),
                html.Label("Friendly Name:", className='fw-bold mb-2'),
                dbc.Input(id='edit-probe-name-input', type='text', placeholder='Enter friendly name...', className='mb-2'),
                html.Small("Leave empty to use probe ID as display name", className='text-muted'),
                html.Hr(),
                html.Label("Alert Thresholds (°C):", id='edit-probe-thresholds-label',
                           className='fw-bold mb-2 mt-1 d-block'),
                dbc.Row([
                    dbc.Col([
                        html.Small("Min Temperature", className='text-muted d-block mb-1'),
                        dbc.Input(
                            id='edit-probe-min-input',
                            type='number',
                            step=0.5,
                            placeholder='e.g. 1',
                            className='mb-1'
                        ),
                        html.Small("Alert when below this value", className='text-muted'),
                    ], width=6),
                    dbc.Col([
                        html.Small("Max Temperature", className='text-muted d-block mb-1'),
                        dbc.Input(
                            id='edit-probe-max-input',
                            type='number',
                            step=0.5,
                            placeholder='e.g. 5',
                            className='mb-1'
                        ),
                        html.Small("Alert when above this value", className='text-muted'),
                    ], width=6),
                ]),
                html.Small("Leave blank to disable threshold alerts for this probe", className='text-muted d-block mt-1'),
                html.Small(
                    "Breaches always show on the dashboard; email/webhook "
                    "notifications are configured in Settings → Alerts & notifications.",
                    id='edit-probe-alerts-breadcrumb', className='text-muted d-block mt-1'),
                html.Hr(),
                # "Read Interval" was the wrong name for this. It is how often the
                # probe TRANSMITS. With alert limits set the probe reads far more
                # often than this and keeps the radio off in between, which is the
                # entire point of the threshold watch — so a field called "read"
                # that set the reporting cadence made the two indistinguishable,
                # and left no way to ask what the probe was really doing.
                html.Label("Reporting Interval (seconds):", className='fw-bold mb-2 mt-1 d-block'),
                dbc.Input(
                    id='edit-probe-interval-input',
                    type='number',
                    min=0.5,
                    step=0.5,
                    placeholder='e.g. 5',
                    className='mb-2'
                ),
                html.Small("How often the probe sends a reading to this hub "
                           "(minimum 0.5 s). On battery, this is what sets how long "
                           "it runs — sending costs far more power than measuring.",
                           className='text-muted'),
                # Filled when the modal opens. Says which of the two cadences this
                # probe is actually on, so "does the watch apply to me?" is
                # answered here instead of inferred.
                html.Small(id='edit-probe-cadence-note', className='d-block mt-2'),

                html.Label("Check between sends every (seconds):",
                           className='fw-bold mb-2 mt-3 d-block'),
                dbc.Input(
                    id='edit-probe-sample-input',
                    type='number',
                    min=5,
                    step=1,
                    placeholder='inherit',
                    className='mb-2'
                ),
                # Per probe, because one number for the fleet forces the slowest
                # acceptable cadence on everything: a walk-in on mains can afford
                # to look every 10 s, a battery probe in a remote freezer cannot.
                # Blank inherits, exactly like the reporting interval above, so a
                # fleet-wide change still lands everywhere it should.
                html.Small("Leave blank to use the hub default (Settings → Probes). "
                           "Needs a limit set above, and a value shorter than the "
                           "send interval.", className='text-muted'),

                # Wrapped so the toggle starts its own line rather than tucking
                # itself onto the end of the interval field's help text.
                html.Div(dbc.Button("▸ Advanced", id='device-advanced-toggle',
                                    color='link', size='sm',
                                    className='p-0 advanced-toggle'),
                         className='mt-3'),
                dbc.Collapse(html.Div([
                    html.Label("Sensor Resolution:", className='fw-bold mb-2 mt-1 d-block'),
                    dbc.Select(
                        id='edit-probe-resolution-input',
                        options=[
                            {'label': '9-bit — 0.5 °C steps (fastest, ~94 ms)', 'value': '9'},
                            {'label': '10-bit — 0.25 °C steps (~188 ms)', 'value': '10'},
                            {'label': '11-bit — 0.125 °C steps (default, ~375 ms)', 'value': '11'},
                            {'label': '12-bit — 0.0625 °C steps (finest, ~750 ms)', 'value': '12'},
                        ],
                        value='11',
                        className='mb-1',
                    ),
                    html.Small("Higher resolution resolves finer detail but converts slower. "
                               "12-bit (750 ms) exceeds a 0.5 s interval and caps the max sample "
                               "rate. Changes the step size, not absolute accuracy (~±0.5 °C).",
                               className='text-muted'),
                    html.Hr(),
                    html.Label("Calibration Offset (°C):", id='edit-probe-cal-label',
                               className='fw-bold mb-2 mt-1 d-block'),
                    dbc.Input(
                        id='edit-probe-cal-input',
                        type='number',
                        step=0.1,
                        placeholder='e.g. -0.5',
                        className='mb-1'
                    ),
                    html.Small("Added to every reading from this probe to correct sensor error", className='text-muted'),
                ], className='advanced-body'), id='device-advanced-collapse', is_open=False),
            ])
        ]),
        dbc.ModalFooter([
            dbc.Button("🗑 Remove device", id='edit-probe-remove', color='danger',
                       outline=True, className='me-auto'),
            dbc.Button("Cancel", id='edit-probe-cancel', className='me-2', color='secondary'),
            dbc.Button("Save", id='edit-probe-save', color='primary')
        ])
    ], id='edit-probe-modal', is_open=False),
    dcc.Store(id='edit-probe-id-store', data=None),
    dcc.Store(id='remove-probe-id-store', data=None),
    # Confirmation dialog for the destructive "remove device" action.
    dbc.Modal([
        dbc.ModalHeader(dbc.ModalTitle("Remove device?")),
        dbc.ModalBody(id='remove-confirm-text'),
        dbc.ModalFooter([
            dbc.Button("Cancel", id='remove-confirm-cancel', color='secondary', className='me-2'),
            dbc.Button("Remove", id='remove-confirm-yes', color='danger'),
        ]),
    ], id='remove-confirm-modal', is_open=False),
    html.Div(id='device-remove-status', className='mt-3'),
    # Filled by report_save_delivery(). A settings change is delivered by the
    # probe PULLING it off an /api/ingest reply, so on a long deep-sleep interval
    # it lands on the probe's next check-in, not on Save. Without this the modal
    # just closes and the operator has no way to tell a slow delivery from a
    # broken one -- the hub cannot query a sleeping probe to confirm.
    html.Div(id='device-save-status', className='mt-3'),
    # What the probe itself reports, fetched by the hub (components/probe_details.py).
    dbc.Modal([
        dbc.ModalHeader(dbc.ModalTitle(id='probe-details-title')),
        dbc.ModalBody(id='probe-details-body'),
        dbc.ModalFooter(dbc.Button("Close", id='probe-details-close', color='secondary')),
    ], id='probe-details-modal', is_open=False, scrollable=True),
])


def register_devices_callbacks(app, finder, cfg, db=None, public_base_func=None, token=""):
    @app.callback(
        Output('device-advanced-collapse', 'is_open'),
        Output('device-advanced-toggle', 'children'),
        Input('device-advanced-toggle', 'n_clicks'),
        State('device-advanced-collapse', 'is_open'),
        prevent_initial_call=True,
    )
    def toggle_device_advanced(_n, is_open):
        return (not is_open), ('▾ Advanced' if not is_open else '▸ Advanced')

    @app.callback(
        Output('edit-probe-cadence-note', 'children'),
        Output('edit-probe-cadence-note', 'className'),
        Input('edit-probe-id-store', 'data'),
        Input('edit-probe-interval-input', 'value'),
        Input('edit-probe-min-input', 'value'),
        Input('edit-probe-max-input', 'value'),
        Input('edit-probe-sample-input', 'value'),
    )
    def _cadence_note(_probe_id, interval, lo, hi, sample):
        """Answer "what will this probe actually do" from the form, live.

        Driven by the FIELDS, not by saved config, so typing 900 into the
        reporting interval shows the watch arming before Save rather than after —
        the between-report check is the one setting whose effect depends on
        another setting, and it is invisible until it isn't.

        Its own callback rather than three more outputs on toggle_edit_modal:
        that one matches 14 outputs to a hand-built tuple positionally, and an
        Output added in the middle there has already silently taken a
        neighbour's value once.
        """
        from provisioning import reporting_plan
        try:
            check_sec = float(cfg.get('probe_sample_sec', 60) or 60)
        except (TypeError, ValueError):
            check_sec = 60.0
        if sample not in (None, ''):
            try:
                check_sec = max(5.0, float(sample))   # this probe's own override
            except (TypeError, ValueError):
                pass
        try:
            interval_sec = float(interval) if interval not in (None, '') else \
                float(cfg.get('interval_sec', 5) or 5)
        except (TypeError, ValueError):
            interval_sec = 5.0
        # Only whether a limit exists matters here, and that is the same answer in
        # any unit -- so the form's displayed values need no conversion.
        limits = {k: v for k, v in (('min', lo), ('max', hi)) if v not in (None, '')}
        if not limits:
            # Blank fields mean "inherit", not "unwatched". Reading them as no
            # limit made this note say nothing was being checked about a probe
            # the card behind the modal was showing as alarming.
            #
            # The `default` entry ONLY, not limits_for: that would return the
            # probe's own per-probe entry first, and clearing both fields is how
            # the operator DELETES that entry (Save pops it). Re-reading it here
            # would have this live note describe the limits being removed, which
            # is the one direction its "driven by the FIELDS, not saved config"
            # contract must hold in.
            limits = (cfg.get('alert_thresholds') or {}).get('default') or {}
        plan = reporting_plan({'interval_sec': interval_sec,
                               'probe_sample_sec': check_sec,
                               'alert_thresholds': {'default': limits}})
        text, css = cadence_note(plan, check_sec)
        return text, css

    @app.callback(Output('device-grid', 'children'),
                  Input('device-refresh', 'n_intervals'),
                  Input('temp-unit-store', 'data'))
    def update_devices(_, temp_unit):
        try:
            now = datetime.datetime.now()
            probe_names = cfg.get('probe_names', {})
            probe_intervals = cfg.get('probe_intervals', {})
            # Verdicts other hubs reached about their own probes, for the cards
            # this hub holds readings for but no thresholds. One query, not one
            # per card; empty on a single-site hub, which is every hub until
            # someone runs a roll-up.
            try:
                remote_alarms = db.latest_alarm_state_per_probe(
                    window_seconds=7 * 86400) if db is not None else {}
            except Exception:  # noqa: BLE001 - a missing verdict must not drop the grid
                remote_alarms = {}

            # Normalise every mDNS-discovered probe into a plain dict, keyed by id.
            # core.probes owns the dict-or-dataclass reading rule for every
            # surface, so this grid can never disagree with /api/probes or
            # Diagnostics about which probe it is looking at.
            merged = {}
            for p in discovered_probes(finder):
                nm = p['name'] or 'Unknown'
                pid = p['probe_id'] or None
                merged[pid or nm] = {'name': nm, 'probe_id': pid,
                                     'ip': probe_address(p) or 'N/A',
                                     'port': p['port'], 'last_seen': p['last_seen']}

            # The latest reading for EVERY probe, not just the ones mDNS missed.
            # This page is where an operator looks after a probe, and it could
            # not tell them the one thing they came to find out — what it reads
            # right now — so every question sent them back to the dashboard.
            if db is not None:
                try:
                    for _, r in db.latest_per_probe(window_seconds=7 * 86400).iterrows():
                        pid = r['probe_id']
                        if not str(pid).strip():
                            continue
                        last = None
                        try:
                            last = datetime.datetime.fromisoformat(
                                str(r['timestamp']).rstrip('Z')).timestamp()
                        except Exception:
                            pass
                        # `site` rides along so the card knows whether this hub
                        # is even entitled to judge the reading — a forwarded one
                        # belongs to another hub's thresholds. See status.limits_for.
                        reading = {'temperature_c': r.get('temperature_c'),
                                   'battery_pct': r.get('battery_pct'),
                                   'site': str(r.get('site') or '')}
                        if pid in merged:
                            merged[pid].update(reading)
                            # A probe reporting by ingest is live even when mDNS
                            # last saw it minutes ago (deep sleep); take the newer
                            # of the two so the status word matches the reading.
                            if last and (not merged[pid].get('last_seen')
                                         or last > merged[pid]['last_seen']):
                                merged[pid]['last_seen'] = last
                        else:
                            merged[pid] = {'name': pid, 'probe_id': pid,
                                           'ip': '', 'port': '', 'last_seen': last,
                                           **reading}
                except Exception:
                    log.debug('devices: DB probe merge failed', exc_info=True)

            cards = []
            for info in merged.values():
                name = info['name']
                probe_id = info['probe_id']
                ip = info['ip']
                last = info['last_seen']

                delta = ''
                status_color = 'secondary'
                if last:
                    try:
                        if isinstance(last, (int, float)):
                            dt = datetime.datetime.fromtimestamp(last)
                        else:
                            dt = datetime.datetime.fromisoformat(str(last).rstrip('Z'))
                        seconds = (now - dt).total_seconds()
                        # Colour by the SAME interval-aware freshness window the
                        # dashboard/footer/Diagnostics use, so a probe reporting on
                        # its normal (possibly slow deep-sleep) cadence is not shown
                        # red here while every other view calls it online.
                        fresh = seconds <= probe_fresh_window(cfg, probe_id)
                        status_color = 'success' if fresh else 'danger'
                        if seconds < 15:
                            delta = 'Just now'
                        elif seconds < 60:
                            delta = f'{int(seconds)} s ago'
                        elif seconds < 3600:
                            delta = f'{int(seconds // 60)} min ago'
                        else:
                            delta = f'{int(seconds // 3600)} h ago'
                    except Exception:
                        pass

                # Build display elements with friendly names and edit button
                friendly_name = probe_names.get(probe_id, None) if probe_id else None

                # Create edit button (only if we have a probe_id)
                edit_button = dbc.Button(
                    'Edit',
                    id={'type': 'edit-probe-btn', 'index': probe_id or name},
                    n_clicks=0,
                    size='sm',
                    outline=True,
                    color='secondary',
                    className='ms-2',
                    title='Edit probe'
                ) if probe_id else html.Span()

                display_name = probe_id or name
                if friendly_name:
                    title_elements = [
                        html.Div([
                            html.H6([friendly_name, edit_button], className='fw-bold mb-1 d-inline-flex align-items-center')
                        ])
                    ]
                    title_elements.append(html.Small(display_name, className='text-info d-block mb-1'))
                else:
                    title_elements = [
                        html.Div([
                            html.H6([display_name, edit_button], className='fw-bold mb-1 d-inline-flex align-items-center')
                        ])
                    ]

                # --- the reading, which is why anyone opens this page ---------
                t_c = info.get('temperature_c')
                # Shared with the Dashboard card (core.status.limits_for). This
                # looked up the per-probe entry ONLY, while the Dashboard and the
                # alert engine both fall back to `default` — so a hub configured
                # with a default rendered "▼ LOW" there and "Alarm range not set"
                # here, and this side's answer reads as "nothing is watching this
                # probe" about one that will alarm.
                row_site = str(info.get('site') or '')
                thr = limits_for(cfg, probe_id, site=row_site)
                reading_row = None
                if t_c is not None and pd.notna(t_c):
                    # A forwarded probe is judged by the hub that owns it, which
                    # forwards the verdict -- so use that rather than showing
                    # "no alarm set" about a probe another hub has in alarm.
                    held = HELD.get(probe_id) if probe_id else None
                    if row_site:
                        held = remote_alarms.get(probe_id)
                    # One shared verdict (core.status.probe_state) so this card
                    # and the Dashboard card can never contradict each other
                    # about the same probe -- they used to, in opposite
                    # directions, whenever a probe was BOTH in breach and silent.
                    state = probe_state(t_c, thr,
                                        stale=(status_color != 'success'),
                                        held=held,
                                        watched=True if (row_site and held) else None)
                    if state['alarm']:
                        # Both facts, because a breach you have lost sight of is
                        # worse than one you are watching -- not a reason to drop
                        # the word ALARM, and not a reason to imply the number
                        # beside it is live.
                        badge = 'ALARM · NO SIGNAL' if state['stale'] else 'ALARM'
                        val_cls, badge_cls = 'text-danger', 'text-danger'
                    elif state['stale']:
                        val_cls, badge, badge_cls = 'text-muted', 'STALE', 'text-warning'
                    elif not state['watched']:
                        # "OK" means "inside its limits". With no limits set,
                        # nothing is checking this probe, and calling it OK is a
                        # judgement the hub is not in a position to make -- it is
                        # also the exact case an operator most wants flagged.
                        val_cls, badge, badge_cls = 'text-body', 'NO ALARM SET', 'text-muted'
                    else:
                        val_cls, badge, badge_cls = 'text-success', 'OK', 'text-success'
                    reading_row = html.Div([
                        html.Span(f'{temp_c_to_unit(t_c, temp_unit):.1f} {_unit_symbol(temp_unit)}',
                                  className=f'probe-reading {val_cls}'),
                        html.Span(f'● {badge}',
                                  className=f'{badge_cls} small fw-bold ms-2 align-middle'),
                    ], className='d-flex align-items-baseline justify-content-between mt-1 mb-2')

                # --- the range it is held to, and how often it reports ---------
                facts = []
                lo, hi = thr.get('min'), thr.get('max')
                if lo is not None or hi is not None:
                    lo_s = (f'{temp_c_to_unit(lo, temp_unit):.1f}' if lo is not None else '—')
                    hi_s = (f'{temp_c_to_unit(hi, temp_unit):.1f}' if hi is not None else '—')
                    facts.append(('Alarm range', f'{lo_s} to {hi_s} {_unit_symbol(temp_unit)}'))
                else:
                    facts.append(('Alarm range', 'not set'))
                # Always shown. Previously only a per-probe OVERRIDE appeared, so
                # the common case — every probe on the global interval — showed
                # nothing, and the page looked like it did not know.
                try:
                    secs = float(probe_intervals.get(probe_id, cfg.get('interval_sec', 5)))
                    facts.append(('Sends', f'every {_humanize_seconds(secs)}'))
                except (TypeError, ValueError):
                    pass
                # A probe checking between reports and one that is not looked
                # identical here, which is the difference between a freezer
                # watched to the minute and one watched to the quarter hour --
                # and it is now per-probe, so it cannot be inferred from a single
                # hub-wide setting either. Shown only when armed: an "off" row on
                # every card of every hub that never uses the watch is noise.
                try:
                    from provisioning import reporting_plan
                    plan = reporting_plan(cfg, probe_id)
                    if plan['watching']:
                        facts.append(('Checks',
                                      f"every {_humanize_seconds(plan['sample_sec'])}"))
                except Exception:  # noqa: BLE001 - a card must render regardless
                    pass
                offset = (cfg.get('calibration_offsets', {}) or {}).get(probe_id)
                if offset:
                    try:
                        facts.append(('Calibration',
                                      f'{delta_c_to_unit(float(offset), temp_unit):+.2f} '
                                      f'{_unit_symbol(temp_unit)}'))
                    except (TypeError, ValueError):
                        pass

                card_body_children = [*title_elements]
                if reading_row is not None:
                    card_body_children.append(reading_row)
                # The catch-all card. Readings arrive here when the sender does
                # not identify itself, which is a configuration mistake at the
                # other end — so the card has to say what it is, or it reads as a
                # mystery device on the operator's network.
                if probe_id == UNIDENTIFIED_PROBE_ID:
                    card_body_children.append(dbc.Alert(
                        ['Something is sending readings without a probe ID, so '
                         'they are all collected here. A Setpoint probe always '
                         'sends one — this is usually a script or a third-party '
                         'integration missing the ',
                         html.Code('X-Probe-ID'), ' header.'],
                        color='warning', className='py-2 px-2 small mb-2'))
                card_body_children.append(html.Div([
                    html.Div([html.Span(k, className='probe-fact-k'),
                              html.Span(v, className='probe-fact-v')],
                             className='probe-fact')
                    for k, v in facts
                ], className='mb-2'))
                # Identity last and muted: useful when it matters, never the
                # headline. "via readings" was internal jargon for "mDNS never
                # saw this one", which is not a fact a customer needs on a card.
                # The IP only, never ip:port. core.probes.probe_port defaults to 80,
                # so a probe the hub knows only from its ingest posts rendered
                # "127.0.0.1:80" — a port it has never advertised, shown as fact.
                addr = str(ip).strip() if ip else ''
                if addr in ('N/A', 'via readings'):
                    addr = ''
                card_body_children.append(
                    html.Small(addr or 'Reporting over Wi-Fi', className='text-muted d-block'))
                # The probe's own page and status — only for a probe the hub has
                # actually discovered on the LAN, because that is the only kind
                # either can reach.
                page_url = probe_page_url(addr, info.get('port')) if probe_id else None
                if page_url:
                    card_body_children.append(html.Div([
                        dbc.Button('Details', id={'type': 'probe-details-btn',
                                                  'index': probe_id},
                                   n_clicks=0, size='sm', color='secondary',
                                   outline=True, className='me-2',
                                   title='Ask the probe for its firmware, power mode '
                                         'and upload backlog'),
                        html.A('Probe page ↗', href=page_url, target='_blank',
                               rel='noopener', className='small',
                               title='Opens the probe\'s own page. Works from a device '
                                     'on the same Wi-Fi; battery probes only answer '
                                     'for a few seconds after each report.'),
                    ], className='mt-2'))
                # Battery level rides along DB-merged rows (latest_per_probe);
                # mDNS-only entries have no reading and therefore no battery.
                # Same presentation as the dashboard probe cards.
                batt = info.get('battery_pct')
                if batt is not None and pd.notna(batt):
                    batt_cls = 'text-warning' if float(batt) < 20 else 'text-muted'
                    card_body_children.append(
                        html.Small(f'Batt {float(batt):.0f}%', className=f'd-block {batt_cls}'))
                # Label the state in WORDS, not colour alone (WCAG 1.4.1) — and
                # consistently with Diagnostics ("online"/"offline") and the
                # Dashboard cards ("OK"/"stale"). A colourblind user (or anyone on
                # a poor display) could otherwise not tell two "5 min ago" probes
                # apart when one is offline.
                state_word = {'success': 'Online', 'danger': 'Offline',
                              'secondary': 'Unknown'}.get(status_color, '')
                status_text = f'{state_word} · {delta}' if (state_word and delta) \
                    else (state_word or delta or 'Unknown')
                card_body_children.append(
                    html.Div(html.Span(f'● {status_text}', className=f'status-dot text-{status_color} fw-bold mt-2'))
                )

                card = dbc.Col(dbc.Card(dbc.CardBody(card_body_children), className='h-100 probe-card'), width=12, lg=4, md=6)
                cards.append(card)

            if not cards:
                return [dbc.Alert([
                    html.H6('No probes discovered yet', className='alert-heading'),
                    html.P('Power on a probe on the same Wi-Fi network — it appears here '
                           'within ~20 seconds.', className='mb-1'),
                    html.Small('First-time setup? See Settings → Set up a new probe.',
                               className='text-muted'),
                ], color='secondary')]
            return cards
        except Exception as e:
            log.exception('Discovery service error')
            return [dbc.Alert(f'Discovery service error: {e}', color='danger')]

    @app.callback(
        Output('probe-details-modal', 'is_open'),
        Output('probe-details-title', 'children'),
        Output('probe-details-body', 'children'),
        Input({'type': 'probe-details-btn', 'index': ALL}, 'n_clicks'),
        Input('probe-details-close', 'n_clicks'),
        prevent_initial_call=True,
    )
    def show_probe_details(_clicks, _close):
        from dash import ctx
        trig = ctx.triggered_id
        if trig == 'probe-details-close':
            return False, no_update, no_update
        # The grid re-renders every few seconds, which re-creates these buttons
        # with n_clicks=0 and fires this callback — only a real click opens it.
        if not isinstance(trig, dict) or not (ctx.triggered and ctx.triggered[0].get('value')):
            return no_update, no_update, no_update
        probe_id = trig.get('index')
        name = (cfg.get('probe_names', {}) or {}).get(probe_id) or probe_id
        title = f'{name} — details'
        where = find_probe(finder, probe_id)
        if where is None:
            return True, title, dbc.Alert(
                'The hub cannot see this probe on the network right now, so it '
                'cannot ask it for details.', color='warning')
        st = fetch_probe_status(*where)
        if not st:
            return True, title, dbc.Alert(not_answering_message(name), color='warning')
        rows = status_rows(st)
        return True, title, html.Div([
            html.Table(html.Tbody([
                html.Tr([html.Td(k, className='text-muted pe-3'), html.Td(v)])
                for k, v in rows
            ]), className='table table-sm mb-2'),
            html.Small(f'Reported by the probe at {checked_at()}.', className='text-muted'),
        ])

    # Open modal when edit button clicked, close on cancel/save
    @app.callback(
        Output('edit-probe-modal', 'is_open'),
        Output('edit-probe-id-store', 'data'),
        Output('edit-probe-id-display', 'children'),
        Output('edit-probe-name-input', 'value'),
        Output('edit-probe-interval-input', 'value'),
        Output('edit-probe-min-input', 'value'),
        Output('edit-probe-max-input', 'value'),
        Output('edit-probe-cal-input', 'value'),
        Output('edit-probe-resolution-input', 'value'),
        Output('edit-probe-thresholds-label', 'children'),
        Output('edit-probe-cal-label', 'children'),
        Output('edit-probe-alerts-breadcrumb', 'children'),
        # Dash matches Outputs to the returned tuple POSITIONALLY, so an Output
        # added in the middle silently takes a neighbour's value -- which is
        # exactly what happened here once: the placeholders received the
        # calibration label. Anything new goes on the END of this list and on the
        # END of every return tuple below (there are three), and `noup` has to
        # match the count or every save 500s.
        Output('edit-probe-min-input', 'placeholder'),
        Output('edit-probe-max-input', 'placeholder'),
        Output('edit-probe-sample-input', 'value'),
        Input({'type': 'edit-probe-btn', 'index': ALL}, 'n_clicks'),
        Input('edit-probe-cancel', 'n_clicks'),
        Input('edit-probe-save', 'n_clicks'),
        State('edit-probe-modal', 'is_open'),
        State('edit-probe-id-store', 'data'),
        State('edit-probe-name-input', 'value'),
        State('edit-probe-interval-input', 'value'),
        State('edit-probe-min-input', 'value'),
        State('edit-probe-max-input', 'value'),
        State('edit-probe-cal-input', 'value'),
        State('edit-probe-resolution-input', 'value'),
        State('edit-probe-sample-input', 'value'),
        State('temp-unit-store', 'data'),
        prevent_initial_call=True
    )
    def toggle_edit_modal(edit_clicks, cancel_clicks, save_clicks, is_open,
                          stored_probe_id, name_value, interval_value,
                          min_value, max_value, cal_value, resolution_value,
                          sample_value, temp_unit):
        from dash import callback_context
        # Config always stores Celsius; the modal displays/accepts the unit the
        # dashboard is currently showing so users never convert by hand.
        unit = temp_unit or 'celsius'
        # Must equal the Output count of this callback.
        noup = (no_update,) * 15
        if not callback_context.triggered:
            return noup

        button_id = callback_context.triggered[0]['prop_id']

        # Edit button clicked — open modal pre-populated with current values
        if 'edit-probe-btn' in button_id:
            try:
                triggered_val = callback_context.triggered[0].get('value', None)
                if not triggered_val:
                    return noup
            except Exception:
                return noup

            import json
            try:
                button_dict = json.loads(button_id.split('.')[0])
                probe_id = button_dict['index']

                probe_names = cfg.get('probe_names', {})
                current_name = probe_names.get(probe_id, '')

                # Per-probe interval in seconds, falling back to the global default
                probe_intervals = cfg.get('probe_intervals', {})
                global_interval_sec = cfg.get('interval_sec', 5)
                current_interval_sec = probe_intervals.get(probe_id, global_interval_sec)

                # Per-probe alert thresholds. The VALUE fields stay the
                # per-probe entry only: Save treats a filled field as an
                # override, so pre-filling an inherited limit would silently pin
                # it to this probe the next time any field is saved. What was
                # wrong is that a probe inheriting `default` looked completely
                # unmonitored here — blank fields, and a live cadence note
                # derived from them saying no limit was set — while the card
                # directly behind the modal, which resolves through
                # core.status.limits_for, correctly showed it alarming. The
                # inheritance is now shown in the placeholders instead (below).
                alert_thresholds = cfg.get('alert_thresholds', {})
                probe_thresholds = alert_thresholds.get(probe_id, {})
                current_min = probe_thresholds.get('min', None)
                current_max = probe_thresholds.get('max', None)

                # Per-probe calibration offset
                current_cal = (cfg.get('calibration_offsets', {}) or {}).get(probe_id, None)

                # Per-probe DS18B20 resolution (Select value is a string), else global default
                from provisioning import clamp_resolution_bits
                probe_resolutions = cfg.get('probe_resolutions', {})
                global_res = cfg.get('resolution_bits', 11)
                current_res = str(clamp_resolution_bits(
                    probe_resolutions.get(probe_id, global_res), default=global_res))

                # Per-probe between-report check. Left BLANK when there is no
                # override, unlike the interval field above, which pre-fills the
                # effective value: blank is what "inherit the hub default" looks
                # like, and pre-filling the default here would make every probe
                # that had merely been opened look individually pinned.
                current_sample = (cfg.get('probe_samples', {}) or {}).get(probe_id)

                # Display the stored Celsius values in the dashboard's active
                # unit; note the offset is a DELTA (different F conversion).
                disp_min = temp_c_to_unit(current_min, unit)
                disp_max = temp_c_to_unit(current_max, unit)
                disp_cal = delta_c_to_unit(current_cal, unit)
                sym = _unit_symbol(unit)
                thresholds_label = f"Alert Thresholds ({sym}):"
                cal_label = f"Calibration Offset ({sym}):"

                # What is this probe reading RIGHT NOW? Setting a safety limit
                # without it means doing arithmetic in your head against a number
                # on the page behind the modal — and a range typed in the wrong
                # unit looks perfectly reasonable until it is next to the reading.
                now_note = ''
                row_site = ''
                if db is not None:
                    try:
                        df = db.latest_per_probe(window_seconds=7 * 86400)
                        row = df[df['probe_id'] == probe_id]
                        if not row.empty:
                            # Carried out of this query for the threshold
                            # resolution below — a forwarded probe is judged by
                            # the hub that owns it, not by this one.
                            row_site = str(row.iloc[0].get('site') or '')
                            t_c = row.iloc[0]['temperature_c']
                            if t_c is not None and pd.notna(t_c):
                                now_note = (f"This probe currently reads "
                                            f"{temp_c_to_unit(float(t_c), unit):.1f} {sym}. ")
                    except Exception:  # noqa: BLE001 - a hint must not block editing
                        now_note = ''

                # Breadcrumb: where notifications live + the LIVE master-switch
                # state, read from config at open so it is never stale.
                alerts_on = bool((cfg.get('notifications', {}) or {}).get('enabled', False))
                breadcrumb = (now_note +
                              "Breaches always show on the dashboard; email/webhook "
                              "notifications are configured in Settings → Alerts & notifications — "
                              f"currently {'On' if alerts_on else 'Off'}.")

                # A walk-in cooler, in whichever unit the operator reads. Rounded:
                # it is an EXAMPLE, and "e.g. 33.8" reads like a measurement
                # someone should match rather than a number to replace.
                ph_min = f"e.g. {round(temp_c_to_unit(1.0, unit)):g}"
                ph_max = f"e.g. {round(temp_c_to_unit(5.0, unit)):g}"
                # ...unless this probe inherits a hub-wide limit. Then say so —
                # the same rule the card behind the modal used, so the two agree
                # about whether anything is watching this probe.
                # Guarded: alert_thresholds is user-editable (hand-edited
                # config.json, and POST /api/config takes arbitrary JSON), so a
                # non-numeric limit here would raise into the modal's outer
                # except and return fifteen no-updates — the dialog would simply
                # never open, with nothing on screen and nothing in the log.
                inherited = limits_for(cfg, probe_id, site=row_site)
                for bound, current in (('min', current_min), ('max', current_max)):
                    if current is not None or inherited.get(bound) is None:
                        continue
                    try:
                        shown = temp_c_to_unit(float(inherited[bound]), unit)
                    except (TypeError, ValueError):
                        continue          # keep the plain "e.g. 1" example
                    if bound == 'min':
                        ph_min = f"inherits {shown:g}"
                    else:
                        ph_max = f"inherits {shown:g}"
                return (True, probe_id, probe_id, current_name, current_interval_sec,
                        disp_min, disp_max, disp_cal, current_res,
                        thresholds_label, cal_label, breadcrumb, ph_min, ph_max,
                        current_sample)
            except Exception:
                return noup

        # Cancel button clicked
        elif 'edit-probe-cancel' in button_id:
            return (False, None, '', '', no_update, no_update, no_update, no_update,
                    no_update, no_update, no_update, no_update, no_update, no_update,
                    no_update)

        # Save button clicked
        elif 'edit-probe-save' in button_id:
            if stored_probe_id:
                # --- Save friendly name ---
                probe_names = cfg.get('probe_names', {})
                if name_value and name_value.strip():
                    probe_names[stored_probe_id] = name_value.strip()
                else:
                    probe_names.pop(stored_probe_id, None)
                cfg.update({'probe_names': probe_names})

                # --- Save alert thresholds (entered in the display unit,
                # stored in Celsius) ---
                alert_thresholds = cfg.get('alert_thresholds', {})
                probe_thresholds = {}
                try:
                    if min_value not in (None, ''):
                        probe_thresholds['min'] = temp_unit_to_c(float(min_value), unit)
                except (TypeError, ValueError):
                    pass
                try:
                    if max_value not in (None, ''):
                        probe_thresholds['max'] = temp_unit_to_c(float(max_value), unit)
                except (TypeError, ValueError):
                    pass
                # Guard against an inverted range (min > max): threshold_breach
                # checks 'value > max' first, so with min=30/max=10 essentially
                # EVERY reading is classified as a breach and the probe alerts
                # forever. Swap so the stored range is always valid.
                if ('min' in probe_thresholds and 'max' in probe_thresholds
                        and probe_thresholds['min'] > probe_thresholds['max']):
                    probe_thresholds['min'], probe_thresholds['max'] = (
                        probe_thresholds['max'], probe_thresholds['min'])
                    log.warning('Probe %s: min > max on save, swapped to %s',
                                stored_probe_id, probe_thresholds)
                if probe_thresholds:
                    alert_thresholds[stored_probe_id] = probe_thresholds
                else:
                    alert_thresholds.pop(stored_probe_id, None)
                cfg.update({'alert_thresholds': alert_thresholds})

                # --- Save per-probe calibration offset (a DELTA: convert with
                # the scale factor only — no +32 shift for Fahrenheit) ---
                calibration_offsets = cfg.get('calibration_offsets', {})
                try:
                    if cal_value not in (None, ''):
                        calibration_offsets[stored_probe_id] = delta_unit_to_c(
                            float(cal_value), unit)
                    else:
                        calibration_offsets.pop(stored_probe_id, None)
                except (TypeError, ValueError):
                    calibration_offsets.pop(stored_probe_id, None)
                cfg.update({'calibration_offsets': calibration_offsets})

                # --- Save per-probe interval (only when it actually differs) ---
                # The modal pre-fills this field with the EFFECTIVE interval
                # (override if present, else the global default), so writing it
                # unconditionally created a spurious per-probe override the first
                # time only a name/threshold was edited — silently decoupling the
                # probe from the global default and re-provisioning it every save.
                # Persist an override only when the value truly differs from global.
                global_interval_sec = cfg.get('interval_sec', 5)
                probe_intervals = cfg.get('probe_intervals', {})
                prev_override = probe_intervals.get(stored_probe_id)
                try:
                    prev_effective = float(prev_override if prev_override is not None
                                           else global_interval_sec)
                except (TypeError, ValueError):
                    prev_effective = float(global_interval_sec)

                if interval_value in (None, ''):
                    new_interval_sec = float(global_interval_sec)  # blank = inherit global
                else:
                    try:
                        new_interval_sec = max(0.5, float(interval_value))
                    except (TypeError, ValueError):
                        new_interval_sec = prev_effective

                if new_interval_sec == float(global_interval_sec):
                    probe_intervals.pop(stored_probe_id, None)  # inherit, no override stored
                else:
                    probe_intervals[stored_probe_id] = new_interval_sec
                cfg.update({'probe_intervals': probe_intervals})
                interval_changed = new_interval_sec != prev_effective
                if interval_changed:
                    log.info('Saved interval for %s: %s s', stored_probe_id, new_interval_sec)

                # --- Save per-probe DS18B20 resolution (only when it differs from
                # the global default), mirroring the interval logic so a
                # name/threshold-only edit never writes a spurious override. ---
                from provisioning import clamp_resolution_bits
                global_res = int(cfg.get('resolution_bits', 11) or 11)
                probe_resolutions = cfg.get('probe_resolutions', {})
                prev_res_bits = clamp_resolution_bits(
                    probe_resolutions.get(stored_probe_id, global_res), default=global_res)
                new_res_bits = clamp_resolution_bits(resolution_value, default=global_res)
                if new_res_bits == global_res:
                    probe_resolutions.pop(stored_probe_id, None)  # inherit global
                else:
                    probe_resolutions[stored_probe_id] = new_res_bits
                cfg.update({'probe_resolutions': probe_resolutions})
                resolution_changed = new_res_bits != prev_res_bits
                if resolution_changed:
                    log.info('Saved resolution for %s: %s-bit', stored_probe_id, new_res_bits)

                # --- Save the per-probe between-report check ---
                # Blank means inherit, and is stored by REMOVING the key rather
                # than by writing the current global: a stored copy would silently
                # stop following a later fleet-wide change, which is the failure
                # the interval field's "only when it differs" rule exists to avoid.
                probe_samples = cfg.get('probe_samples', {}) or {}
                prev_sample = probe_samples.get(stored_probe_id)
                if sample_value in (None, ''):
                    new_sample = None
                else:
                    try:
                        new_sample = max(5.0, float(sample_value))
                    except (TypeError, ValueError):
                        new_sample = prev_sample
                if new_sample is None:
                    probe_samples.pop(stored_probe_id, None)
                else:
                    probe_samples[stored_probe_id] = new_sample
                cfg.update({'probe_samples': probe_samples})
                sample_changed = new_sample != prev_sample
                if sample_changed:
                    log.info('Saved between-report check for %s: %s',
                             stored_probe_id, new_sample if new_sample else 'inherit')

                # --- Push the new settings to the probe immediately (best-effort) ---
                # Only when the interval, resolution or check cadence actually
                # changed — a name-only edit must not trigger an HTTP
                # re-provision. Threshold edits are not listed because the
                # provisioner's own cycle (~10 s) pushes the watch tuple, so they
                # already reach a reachable probe without this.
                if (interval_changed or resolution_changed or sample_changed) \
                        and public_base_func is not None:
                    try:
                        from provisioning import desired_probe_config, provision_probe
                        # The watch tuple comes from desired_probe_config -- the
                        # same function the /api/ingest reply answers with -- so a
                        # probe reached by this push and one that pulls on its next
                        # check-in cannot end up configured differently. It was
                        # omitted here, which meant a check-cadence change was the
                        # one edit this push could not deliver.
                        want = desired_probe_config(cfg, stored_probe_id)
                        for p in discovered_probes(finder):
                            pid = p['probe_id']
                            host = probe_address(p)
                            port = p['port']
                            # The same LAN check as /api/provision and the
                            # auto-provisioner, sending to the address it checked:
                            # re-resolving a .local name that once answered
                            # off-LAN could hand the token to anyone.
                            from core.netaddr import checked_lan_target
                            target = checked_lan_target(host.rstrip('.')) if host else None
                            if pid == stored_probe_id and host and target is None:
                                log.warning('Not pushing settings to %s: %s is not a LAN address',
                                            pid, host)
                            if pid == stored_probe_id and target:
                                base = public_base_func()
                                ok = provision_probe(
                                    target, port, base,
                                    token=token or '',
                                    interval_ms=int(new_interval_sec * 1000),
                                    resolution_bits=new_res_bits,
                                    watch=(want.get('alert_min_c'),
                                           want.get('alert_max_c'),
                                           want.get('sample_ms', 0)),
                                )
                                if ok:
                                    log.info('Provisioned %s with interval=%s s, res=%s-bit, '
                                             'sample=%s ms', stored_probe_id,
                                             new_interval_sec, new_res_bits,
                                             want.get('sample_ms', 0))
                                else:
                                    # Not a failure: a deep-sleeping probe is
                                    # unreachable almost all the time. The hub
                                    # returns the desired config on every
                                    # /api/ingest reply, so the probe applies it
                                    # on its own next check-in without the hub
                                    # ever having to catch it awake.
                                    log.info('Could not reach %s now (likely asleep) — '
                                             'the change will be applied on its next '
                                             'check-in, within one reporting interval',
                                             stored_probe_id)
                                break
                    except Exception as e:
                        log.warning('Provision-on-save failed: %s', e)

            # Same shape as the Cancel branch above, and it has to stay that way:
            # a tuple one short here is a SchemaLengthValidationError that 500s
            # the save and leaves the modal open on a change that was in fact
            # written, so the operator saves again and again against a hub that
            # already has the value.
            return (False, None, '', '', no_update, no_update, no_update, no_update,
                    no_update, no_update, no_update, no_update, no_update, no_update,
                    no_update)

        return noup

    # --- Remove device: confirm, then delete readings + config + discovery ----
    @app.callback(
        Output('remove-confirm-modal', 'is_open'),
        Output('remove-confirm-text', 'children'),
        Output('remove-probe-id-store', 'data'),
        Output('edit-probe-modal', 'is_open', allow_duplicate=True),
        Input('edit-probe-remove', 'n_clicks'),
        State('edit-probe-id-store', 'data'),
        prevent_initial_call=True,
    )
    def open_remove_confirm(n_clicks, probe_id):
        if not n_clicks or not probe_id:
            return no_update, no_update, no_update, no_update
        friendly = (cfg.get('probe_names', {}) or {}).get(probe_id, probe_id)
        heading = friendly if friendly == probe_id else f'{friendly} ({probe_id})'
        text = html.Div([
            html.P(html.Strong(heading), className='mb-2'),
            html.P("This permanently deletes all of this probe's readings and its saved "
                   "name, alert thresholds, calibration and interval. This cannot be undone.",
                   className='mb-2'),
            html.Small("If the probe is still powered on it will reappear on its next "
                       "reading — power it off first to remove it for good.",
                       className='text-muted'),
        ])
        # Close the edit modal and open the confirmation dialog for this probe.
        return True, text, probe_id, False

    @app.callback(
        Output('remove-confirm-modal', 'is_open', allow_duplicate=True),
        Output('device-remove-status', 'children'),
        Input('remove-confirm-yes', 'n_clicks'),
        Input('remove-confirm-cancel', 'n_clicks'),
        State('remove-probe-id-store', 'data'),
        prevent_initial_call=True,
    )
    def do_remove_device(yes_clicks, cancel_clicks, probe_id):
        from dash import callback_context
        trig = callback_context.triggered[0]['prop_id'] if callback_context.triggered else ''
        if 'remove-confirm-cancel' in trig:
            return False, no_update
        if 'remove-confirm-yes' not in trig or not probe_id:
            return no_update, no_update
        try:
            deleted = db.delete_probe(probe_id) if db is not None else 0
            # Drop this probe's entry from every per-probe config dict.
            # Every per-probe table, or removing a probe leaves an orphan entry
            # that silently re-applies if a probe with the same id ever returns.
            for key in ('probe_names', 'probe_intervals', 'alert_thresholds',
                        'calibration_offsets', 'probe_resolutions', 'probe_samples'):
                d = cfg.get(key, {}) or {}
                if probe_id in d:
                    d.pop(probe_id, None)
                    cfg.update({key: d})
            forgotten = 0
            try:
                forgotten = finder.forget_probe(probe_id)
            except Exception:
                log.debug('forget_probe unavailable/failed for %s', probe_id, exc_info=True)
            # Drop the probe from the Prometheus latest-reading registry too, so
            # /metrics stops serving its frozen last temperature after removal
            # (every other surface drops it immediately — keep /metrics in step).
            try:
                LATEST.evict(probe_id)
            except Exception:
                log.debug('LATEST.evict failed for %s', probe_id, exc_info=True)
            log.info('Removed device %s (%d readings, %d discovery entries)',
                     probe_id, deleted, forgotten)
            msg = dbc.Alert(f"✅ Removed {probe_id} — deleted {deleted:,} reading(s). "
                            "The card disappears within a few seconds.",
                            color='success', dismissable=True, className='mb-0')
            return False, msg
        except Exception as e:
            log.exception('device removal failed')
            return False, dbc.Alert(f"Could not remove device: {e}", color='danger',
                                    dismissable=True, className='mb-0')

    # --- Tell the operator WHEN a settings change will actually land ----------
    # Deliberately a separate callback rather than a 13th Output on the
    # open/close callback above: that one has twelve Outputs and a return in
    # every branch, and widening its arity to add a status line is a lot of
    # churn on the path that saves real settings. This only reads state.
    @app.callback(
        Output('device-save-status', 'children'),
        Input('edit-probe-save', 'n_clicks'),
        State('edit-probe-id-store', 'data'),
        State('edit-probe-interval-input', 'value'),
        State('edit-probe-min-input', 'value'),
        State('edit-probe-max-input', 'value'),
        State('temp-unit-store', 'data'),
        prevent_initial_call=True,
    )
    def report_save_delivery(n_clicks, probe_id, interval_value,
                             min_value=None, max_value=None, temp_unit=None):
        if not n_clicks or not probe_id:
            return no_update

        # An inverted range is silently swapped on save (see the save handler:
        # threshold_breach tests 'value > max' first, so min>max would make every
        # reading a breach forever). Swapping is right, but only the log said so
        # -- the operator saw a plain "Saved" and a card showing limits they had
        # not typed. On a product whose job is a safety limit, quietly storing
        # something other than what was entered has to be said out loud.
        swapped = None
        try:
            if min_value not in (None, '') and max_value not in (None, ''):
                lo, hi = float(min_value), float(max_value)
                if lo > hi:
                    swapped = (hi, lo)
        except (TypeError, ValueError):
            swapped = None
        sym = _unit_symbol(temp_unit)
        swap_note = ([html.Br(),
                      html.Strong("Note: Min was above Max, so they were swapped — "),
                      f"this probe now alarms outside {swapped[0]:g} to {swapped[1]:g} {sym}."]
                     if swapped else [])

        # Setting a limit is the operator saying "tell me if this goes wrong",
        # and this is the moment they believe they are now covered. If the
        # notification master switch is off, nothing will ever reach them — the
        # dashboard will show the breach, and the 2am freezer failure this
        # product exists to catch will be found in the morning. Say it here,
        # where the belief is formed, not only on a Settings badge they have no
        # reason to revisit.
        setting_a_limit = (min_value not in (None, '')) or (max_value not in (None, ''))
        alerts_off = not ((cfg.get('notifications', {}) or {}).get('enabled'))
        if setting_a_limit and alerts_off:
            swap_note = swap_note + [
                html.Br(),
                html.Strong("Alerts are switched off, so nobody will be told. "),
                "This limit will show on the dashboard, but no email or webhook "
                "will go out when it is crossed — turn alerts on in ",
                dcc.Link("Settings → Alerts & notifications", href="/settings"), "."]

        # The off-switch wins over everything else: with auto_provision false the
        # hub omits `config` from every /api/ingest reply, so a sleeping probe
        # never receives this change at all. That is a deliberate "don't manage
        # my probes" setting, but silently dropping the save is a trap -- say so.
        if not cfg.get('auto_provision', True):
            return dbc.Alert(
                [html.Strong("Saved on the hub, but it will not reach the probe. "),
                 "Automatic provisioning is switched off, so the hub does not send "
                 "settings to probes. Turn it on in Settings, or configure this "
                 "probe directly through its own setup page."],
                color='warning', dismissable=True, className='mb-0')

        try:
            interval_sec = float(interval_value)
        except (TypeError, ValueError):
            interval_sec = float(cfg.get('probe_intervals', {}).get(
                probe_id, cfg.get('interval_sec', 5) or 5) or 5)

        # A probe that is awake most of the time picks the change up almost at
        # once and a "check back later" note would just be noise.
        # A caveat in the body has to be reflected in the colour, or it reads as
        # a green "all done" with small print nobody finishes.
        caveat = bool(swapped) or (setting_a_limit and alerts_off)
        if interval_sec < 60:
            return dbc.Alert(["✅ Saved. The probe applies this on its next reading."]
                             + swap_note,
                             color='warning' if caveat else 'success',
                             dismissable=True, className='mb-0')

        # Worst case is one full interval: the probe may have checked in just
        # before Save, so it reads the new value on the check-in after that.
        due = datetime.datetime.now() + datetime.timedelta(seconds=interval_sec)
        return dbc.Alert(
            [html.Strong("✅ Saved — the probe picks this up on its next check-in. "),
             f"It reports every {_humanize_seconds(interval_sec)}, so expect it to be "
             f"running the new settings by about {due.strftime('%H:%M')}. ",
             html.Span("The probe is asleep between check-ins, so the hub cannot "
                       "confirm delivery until then.", className='text-muted')]
            + swap_note,
            color='warning' if caveat else 'info', dismissable=True, className='mb-0')

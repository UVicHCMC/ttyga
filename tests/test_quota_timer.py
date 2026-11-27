#!/usr/bin/env python3
"""Driver: verify the sidebar usage-limit countdown.

    python3 tests/test_quota_timer.py

NOT a headless unit test. This drives the REAL app — it opens a window, so
it needs a live session, and it steps through GLib timeouts, so it takes a
few seconds and is timing-sensitive by construction. See
tests/test_pane_margins.py for the three harness traps (NON_UNIQUE,
faulthandler, deferred assertions); all three apply here.

Two things specific to this one:

  * ttyga.QUOTA_FILE is redirected into a temp dir BEFORE DevFrame() is
    constructed. _start_quota_watch() reads the module global at call time,
    so patching it late would point the live monitor at Greg's real
    countdown — and the test would then write to it.
  * notify-send is stubbed, both to keep the desktop quiet and so the
    "notifies exactly once per reset" rule can actually be asserted.
  * A FOURTH harness trap, beyond the three in test_pane_margins.py: a
    deferred check must finish before the NEXT step runs. The template's
    fixed 700 ms inter-step gap is shorter than the wait a Gio.FileMonitor
    needs (its rate-limit property defaults to 800 ms), so a step that
    defers longer than the gap gets overwritten by the step after it and
    reports a failure that isn't real. self.defer() widens the gap to
    match instead of leaving the two delays to be kept in step by hand.

The Gio.FileMonitor step is the point of the file. A monitor that is not
kept referenced on self is finalised and silently stops delivering
'changed' — no error, just a countdown that never appears. Only a step
that writes the file and waits for the signal, without calling
_load_quota() by hand, can catch that.

Asserts on widget state and computed text, never on appearance —
screenshots cannot be captured from a script on this setup.
"""
import faulthandler
import json
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

faulthandler.enable()

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Vte', '3.91')
gi.require_version('Adw', '1')
from gi.repository import Gtk, GLib, Gio

import ttyga

_tmp = tempfile.TemporaryDirectory(prefix='ttyga_quotatest_')
ttyga.CONFIG_DIR    = Path(_tmp.name)
ttyga.CONFIG_FILE   = ttyga.CONFIG_DIR / 'profiles.yaml'
ttyga.SETTINGS_FILE = ttyga.CONFIG_DIR / 'settings.yaml'
ttyga.STATE_FILE    = ttyga.CONFIG_DIR / 'app_state.json'
ttyga.QUOTA_FILE    = ttyga.CONFIG_DIR / 'quota.json'
ttyga.LEGACY_CONFIG = Path('/dev/null')

# Stub notify-send. ttyga calls subprocess.Popen for it directly.
notifications = []
_real_popen = ttyga.subprocess.Popen


def _fake_popen(cmd, *a, **kw):
    if cmd and cmd[0] == 'notify-send':
        notifications.append(cmd)

        class _Done:
            returncode = 0

            def poll(self):
                return 0
        return _Done()
    return _real_popen(cmd, *a, **kw)


ttyga.subprocess.Popen = _fake_popen

results = []

# A countdown that is ALREADY pending when DevFrame() is constructed. This
# is the restart-safe path, and it is the one that exercises construction
# order: _start_quota_watch() runs while the sidebar is being built, and can
# switch the clock mode before the Gtk.Stack of controls exists. The first
# step asserts it, then clears it so the rest of the run starts clean.
STARTUP_RESETS_AT = int(time.time()) + 7200


def check(name, ok, detail=''):
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}",
          flush=True)


def write_quota(**fields):
    payload = {'kind': 'five_hour', 'message': 'test', 'written_at': int(time.time())}
    payload.update(fields)
    tmp = ttyga.QUOTA_FILE.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(payload))
    tmp.replace(ttyga.QUOTA_FILE)          # atomic, exactly as the hook writes it
    return payload


class Runner:
    def __init__(self, app):
        self.app = app
        self.steps = [
            self.step_pending_at_startup,
            self.step_no_file,
            self.step_expired_at_startup,
            self.step_monitor_picks_up_new_limit,
            self.step_switch_to_clock_keeps_note,
            self.step_click_returns_to_countdown,
            self.step_outcome_label,
            self.step_alarm,
            self.step_alarm_notifies_once,
            self.step_dismiss_stays_dismissed,
            self.step_credit_has_no_countdown,
            self.step_malformed_file,
            self.step_running_stopwatch_not_stolen,
            self.finish,
        ]

    def pump(self):
        step = self.steps.pop(0)
        self.gap = 700
        try:
            step()
        except Exception:
            import traceback
            traceback.print_exc()
            check('driver crashed', False)
            self.steps = [self.finish]
        if self.steps:
            GLib.timeout_add(self.gap, lambda: self.pump() and False)
        return False

    def defer(self, fn, ms=250):
        """Check after the app has settled, and hold the next step off until
        that check has actually run."""
        self.gap = ms + 300
        GLib.timeout_add(ms, lambda: fn() and False)

    # --- steps ---------------------------------------------------------
    def step_pending_at_startup(self):
        app = self.app
        check('a countdown pending at startup is picked up',
              app._quota.get('resets_at') == STARTUP_RESETS_AT,
              repr(app._quota.get('resets_at')))
        # The app always opens on the clock (2026-11-27). The countdown stays
        # armed behind it: reset time on the sub-line, alarm still due.
        check('a countdown pending at startup still opens on the clock',
              app._clock_mode == 'clock', app._clock_mode)
        check('controls page is the clock after construction',
              app._sw_control_stack.get_visible_child_name() == 'clock',
              app._sw_control_stack.get_visible_child_name())
        check('a countdown pending at startup stays armed',
              app._quota_reset_at() == STARTUP_RESETS_AT)
        hhmm = datetime.fromtimestamp(STARTUP_RESETS_AT).strftime('%H:%M')
        check('startup sub-line carries the pending reset time',
              app._clock_date_text == f'limit resets {hhmm}', app._clock_date_text)
        left = app._quota_seconds_left()
        check('startup countdown has ~2 hours left', 7190 <= left <= 7200, str(left))
        # Clear it: every later step assumes it starts from nothing.
        ttyga.QUOTA_FILE.unlink()
        app._load_quota()
        app._quota_prev_mode = None

    def step_no_file(self):
        app = self.app
        check('no quota file: clock mode', app._clock_mode == 'clock', app._clock_mode)
        check('no quota file: no countdown', app._quota_reset_at() is None)
        check('no quota file: date on the sub-line',
              app._clock_date_text == datetime.now().strftime('%a %b %d %Y'),
              app._clock_date_text)

    def step_expired_at_startup(self):
        """The morning case: the reset passed while ttyga was closed. The
        startup load is driven by hand — DevFrame() can only be built once
        per process — from the same clean state a fresh launch has."""
        app = self.app
        past = int(time.time()) - 8 * 3600
        write_quota(resets_at=past)
        app._quota_ack = None
        app._quota_shown = None
        sent = len(notifications)
        app._load_quota(startup=True)
        app._update_clock()                       # a following tick, too
        check('expired at startup: clock mode, not the alarm',
              app._clock_mode == 'clock', app._clock_mode)
        check('expired at startup: no alarm', app._quota_alarm_at is None)
        check('expired at startup: no notification', len(notifications) == sent)
        check('expired at startup: acknowledged silently', app._quota_ack == past)
        check('expired at startup: date on the sub-line',
              app._clock_date_text == datetime.now().strftime('%a %b %d %Y'),
              app._clock_date_text)
        ttyga.QUOTA_FILE.unlink()
        app._load_quota()

    def step_monitor_picks_up_new_limit(self):
        """The one step that must NOT call _load_quota() by hand."""
        app = self.app
        self.resets_at = int(time.time()) + 5400
        write_quota(resets_at=self.resets_at)

        def verify():
            check('file monitor delivered the new limit (monitor still alive)',
                  app._quota.get('resets_at') == self.resets_at,
                  f"read {app._quota.get('resets_at')!r}")
            check('countdown takes over the display',
                  app._clock_mode == 'quota', app._clock_mode)
            check('controls follow the mode',
                  app._sw_control_stack.get_visible_child_name() == 'quota',
                  app._sw_control_stack.get_visible_child_name())
            left = app._quota_seconds_left()
            check('seconds left is about 90 minutes', 5390 <= left <= 5400, str(left))
            hhmm = datetime.fromtimestamp(self.resets_at).strftime('%H:%M')
            check('sub-line names the reset time',
                  app._clock_date_text == f'resets {hhmm}', app._clock_date_text)
            check('big line is the remaining time, not the wall clock',
                  app._format_stopwatch(left) == app._format_stopwatch(
                      app._quota_seconds_left()))
        self.defer(verify, 1400)

    def step_switch_to_clock_keeps_note(self):
        app = self.app
        app._on_quota_show_clock_clicked(None)
        hhmm = datetime.fromtimestamp(self.resets_at).strftime('%H:%M')
        check('switch-to-clock: back in clock mode',
              app._clock_mode == 'clock', app._clock_mode)
        check('switch-to-clock: countdown still pending',
              app._quota_reset_at() == self.resets_at)
        check('switch-to-clock: reset time displaces the date',
              app._clock_date_text == f'limit resets {hhmm}', app._clock_date_text)

    def step_click_returns_to_countdown(self):
        app = self.app
        app._on_clock_area_clicked(None, 1, 0.0, 0.0)
        check('clicking the clock reopens the countdown',
              app._clock_mode == 'quota', app._clock_mode)

    def step_outcome_label(self):
        app = self.app
        write_quota(resets_at=self.resets_at, outcome='resumed')
        app._load_quota()
        hhmm = datetime.fromtimestamp(self.resets_at).strftime('%H:%M')
        check("auto-resume outcome shown alongside the countdown",
              app._clock_date_text == f'resets {hhmm} · claude resumed',
              app._clock_date_text)

    def step_alarm(self):
        app = self.app
        self.past = int(time.time()) - 1
        write_quota(resets_at=self.past, outcome='resumed')
        app._load_quota()
        check('alarm fired at the reset time', app._quota_alarm_at is not None)
        check('alarm forces the countdown on screen',
              app._clock_mode == 'quota', app._clock_mode)
        check('alarm sub-line says the limit reset, and what resume did',
              app._clock_date_text == 'limit reset · claude resumed',
              app._clock_date_text)
        check('countdown floors at zero, never negative',
              app._quota_seconds_left() == 0, str(app._quota_seconds_left()))
        before = app._quota_pulse
        app._update_clock()
        check('alarm pulses on the existing 1 s tick',
              app._quota_pulse != before)

    def step_alarm_notifies_once(self):
        app = self.app
        check('alarm sent one desktop notification',
              len(notifications) == 1, f"{len(notifications)}: {notifications}")
        if notifications:
            body = notifications[0][-1]
            check('notification body names the reset and the outcome',
                  'reset' in body and 'claude resumed' in body, body)
        for _ in range(3):
            app._update_clock()
        check('further ticks do not re-notify',
              len(notifications) == 1, f"{len(notifications)}")

    def step_dismiss_stays_dismissed(self):
        app = self.app
        app._on_quota_dismiss_clicked(None)
        check('dismiss clears the alarm', app._quota_alarm_at is None)
        check('dismiss restores the previous mode',
              app._clock_mode == 'clock', app._clock_mode)
        check('dismiss records the acknowledgement',
              app._quota_ack == self.past, repr(app._quota_ack))
        # The regression that matters: the file still says this limit is
        # live, so a re-read must not bring it back.
        app._load_quota()
        for _ in range(3):
            app._update_clock()
        check('a dismissed countdown stays dismissed across re-reads',
              app._clock_mode == 'clock' and app._quota_reset_at() is None,
              app._clock_mode)
        check('dismissed countdown shows the date again',
              app._clock_date_text == datetime.now().strftime('%a %b %d %Y'),
              app._clock_date_text)

    def step_credit_has_no_countdown(self):
        app = self.app
        write_quota(resets_at=None, kind='credit',
                    message='Credit balance too low')
        app._load_quota()
        check('credit exhaustion starts no countdown',
              app._clock_mode == 'clock', app._clock_mode)
        check('credit exhaustion has no reset to wait for',
              app._quota_reset_at() is None)
        check('credit exhaustion says so on the sub-line',
              app._clock_date_text == 'credit balance too low',
              app._clock_date_text)
        check('credit exhaustion raises no alarm', app._quota_alarm_at is None)

    def step_malformed_file(self):
        app = self.app
        ttyga.QUOTA_FILE.write_text('{ this is not json')
        app._load_quota()
        check('malformed quota.json is treated as no countdown',
              app._quota == {} and app._quota_reset_at() is None, repr(app._quota))
        ttyga.QUOTA_FILE.write_text('[1, 2, 3]')
        app._load_quota()
        check('a JSON array is treated as no countdown',
              app._quota == {}, repr(app._quota))
        ttyga.QUOTA_FILE.unlink()
        app._load_quota()
        check('a deleted quota.json is treated as no countdown',
              app._quota == {})

    def step_running_stopwatch_not_stolen(self):
        app = self.app
        app._on_stopwatch_open_clicked(None)
        check('stopwatch running', app._stopwatch_running)
        future = int(time.time()) + 3600
        write_quota(resets_at=future)
        app._load_quota()
        check('a new countdown does not steal a running stopwatch',
              app._clock_mode == 'stopwatch', app._clock_mode)
        hhmm = datetime.fromtimestamp(future).strftime('%H:%M')
        check('stopwatch sub-line carries the reset time instead',
              app._clock_date_text.endswith(f'limit {hhmm}'), app._clock_date_text)
        app._on_clock_area_clicked(None, 1, 0.0, 0.0)
        check('clicking the clock still opens it explicitly',
              app._clock_mode == 'quota', app._clock_mode)
        check('the stopwatch kept running underneath', app._stopwatch_running)

    def finish(self):
        def done():
            bad = [n for n, ok, _ in results if not ok]
            print(f"\n{len(results) - len(bad)}/{len(results)} passed", flush=True)
            if bad:
                print("FAILED: " + '; '.join(bad), flush=True)
            self.app.quit()
            return False
        GLib.timeout_add(900, done)


def main():
    write_quota(resets_at=STARTUP_RESETS_AT)
    app = ttyga.DevFrame()
    app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)

    def on_activate(a):
        GLib.timeout_add(800, lambda: Runner(a).pump() and False)

    app.connect('activate', on_activate)
    app.run(None)
    bad = [n for n, ok, _ in results if not ok]
    sys.exit(1 if (bad or not results) else 0)


main()

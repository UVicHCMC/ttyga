#!/usr/bin/env python3
"""Driver: closing a tab or pane, or quitting, leaves no process behind.

    python3 tests/test_close_hangup.py

Drives the REAL app against a temp config dir — opens a window three times.
See test_pane_margins.py for the harness traps.

Two separate things are asserted, because either can regress alone:
  - the shell and its foreground child are gone (_hangup_pane), and
  - ttyga has let go of the pty master, i.e. the Vte.Terminal was finalised
    rather than kept alive by a reference cycle through a signal closure.

The quit cases re-run this script as a child process (--quit-via), since only
a process that has actually exited can show what it left behind.
"""
import faulthandler
import gc
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

faulthandler.enable()

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Vte', '3.91')
gi.require_version('Adw', '1')
from gi.repository import Gtk, GLib, Gio

import ttyga

_tmp = tempfile.TemporaryDirectory(prefix='ttyga_hanguptest_')
ttyga.CONFIG_DIR    = Path(_tmp.name)
ttyga.CONFIG_FILE   = ttyga.CONFIG_DIR / 'profiles.yaml'
ttyga.SETTINGS_FILE = ttyga.CONFIG_DIR / 'settings.yaml'
ttyga.STATE_FILE    = ttyga.CONFIG_DIR / 'app_state.json'
ttyga.QUOTA_FILE    = ttyga.CONFIG_DIR / 'quota.json'
ttyga.LEGACY_CONFIG = Path('/dev/null')

# Auto-execute runs the command from bash's --init-file, where job control is
# off: the child shares the shell's process group. This is how `claude` runs.
AUTO = {'name': 'auto', 'type': 'clippet',
        'options': {'command': 'sleep 9999', 'auto_execute': True}}
PREFILL = {'name': 'prefill', 'type': 'clippet', 'options': {'command': 'echo hi'}}

results = []
spawned = {}      # pid -> start time, so cleanup never hits a reused PID


def check(name, ok, detail=''):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}",
          flush=True)


def _on_uncaught(*exc):
    """PyGObject swallows exceptions raised in callbacks; make them count."""
    sys.__excepthook__(*exc)
    check('no exception in a callback', False, repr(exc[1]))


sys.excepthook = _on_uncaught


def start_time(pid):
    """Kernel start time, or None if the process is gone or a zombie."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    except OSError:
        return None
    return None if fields[0] == 'Z' else fields[19]


def children(pid):
    try:
        return [int(p) for p in
                Path(f'/proc/{pid}/task/{pid}/children').read_text().split()]
    except OSError:
        return []


def family(shell):
    """The shell and its child, remembered for cleanup."""
    pids = [shell] + children(shell)
    spawned.update((p, start_time(p)) for p in pids)
    return pids


def alive(pids):
    return [p for p in pids if start_time(p) == spawned[p] is not None]


def master_fds():
    n = 0
    for f in Path('/proc/self/fdinfo').iterdir():
        try:
            n += 'tty-index' in f.read_text()
        except OSError:
            pass
    return n


def scenario(app):
    """Each yield is a delay in ms before the pump resumes."""
    root = lambda: app.notebook.get_nth_page(app.notebook.get_current_page())
    terms = lambda: list(app._all_terminals_in(root()))
    run_sleep = lambda t: t.feed_child(b'sleep 9999\n')

    def verify(label, pids, fds):
        gc.collect()
        left = alive(pids)
        check(f'{label}: shell and child are gone', not left, f'left {left}')
        got = master_fds()
        check(f'{label}: pty master released', got == fds, f'want {fds} got {got}')

    # What the "still running" prompt keys on. Asked is what _on_close_tab
    # would have shown; nothing is closed by it here.
    asked = []
    app._confirm_close = lambda heading, _b, _cb: asked.append(heading)
    app.add_tab()
    yield 900
    t = terms()[0]
    busy = app._pane_has_foreground_process
    check('prompt: idle shell is not busy', not busy(t))
    t.feed_child(b'sleep 9999 &\n')
    yield 500
    family(app.tabs[t]['child_pid'])
    check('prompt: background job is not busy', not busy(t))
    run_sleep(t)
    yield 500
    family(app.tabs[t]['child_pid'])
    check('prompt: typed command is busy', busy(t))
    app._do_close_tab(root())
    app.add_tab(profile=AUTO)
    yield 900
    t = terms()[0]
    pids = family(app.tabs[t]['child_pid'])
    check('prompt: auto-execute command is busy', busy(t))
    app._on_close_tab(None, t)
    check('prompt: closing an auto-execute tab asks', asked == ['Close Tab?'], f'{asked}')
    check('prompt: and closes nothing until answered', t in app.tabs and alive(pids) == pids)
    os.kill(pids[1], signal.SIGTERM)
    yield 700
    check('prompt: idle again once the command ends', not busy(t))
    app._on_close_tab(None, t)
    check('prompt: then closes without asking', t not in app.tabs and len(asked) == 1)
    del t
    yield 1000

    # A tab that stays open throughout: closes must not touch it.
    app.add_tab()
    yield 900
    bystander = terms()[0]
    run_sleep(bystander)
    yield 500
    keep = family(app.tabs[bystander]['child_pid'])
    base = master_fds()
    check('setup: bystander runs sleep', len(keep) == 2, f'{keep}')

    for label, kwargs in (('typed command', {}), ('auto-execute', {'profile': AUTO})):
        app.add_tab(**kwargs)
        yield 900
        t = terms()[0]
        if not kwargs:
            run_sleep(t)
            yield 500
        pids = family(app.tabs[t]['child_pid'])
        check(f'{label}: child running', len(pids) == 2, f'{pids}')
        app._do_close_tab(app.tabs[t]['tab_root'])
        del t
        yield 1500
        verify(f'close tab, {label}', pids, base)

    # Either pane of a split; pane 0 is the one the tab label was built for.
    for idx in (0, 1):
        app.add_tab()
        app._split_pane(Gtk.Orientation.HORIZONTAL)
        yield 900
        ts = terms()
        for t in ts:
            run_sleep(t)
        yield 500
        gone = family(app.tabs[ts[idx]]['child_pid'])
        kept = family(app.tabs[ts[1 - idx]]['child_pid'])
        check(f'split pane {idx}: children running', len(gone + kept) == 4)
        app._do_close_pane(ts[idx])
        del ts, t
        yield 1500
        verify(f'close split pane {idx}', gone, base + 1)
        check(f'close split pane {idx}: sibling untouched', alive(kept) == kept)
        app._do_close_tab(root())
        yield 1500
        verify(f'then close its tab ({idx})', kept, base)

    # The tab menu's closures capture both tabs' terminals.
    app.add_tab()
    app.add_tab()
    yield 900
    first, second = (app.notebook.get_nth_page(i) for i in (1, 2))
    pids = [p for m in list(app.tabs.values())[1:] for p in family(m['child_pid'])]
    box = app.notebook.get_tab_label(second)
    app._show_tab_context_menu(None, box, 5, 5)
    yield 500
    menu = box.get_last_child()
    check('tab menu: popover opened', isinstance(menu, Gtk.Popover))
    menu.popdown()
    yield 700
    check('tab menu: popover discarded', not isinstance(box.get_last_child(), Gtk.Popover))
    app._do_close_tab(first)
    app._do_close_tab(second)
    del first, second, box, menu
    yield 1500
    verify('close tabs after using the menu', pids, base)

    # The tab's own close button, after its original pane has gone.
    app.add_tab()
    app._split_pane(Gtk.Orientation.HORIZONTAL)
    yield 900
    pids = [p for t in terms() for p in family(app.tabs[t]['child_pid'])]
    app._do_close_pane(terms()[0])
    yield 700
    app.notebook.get_tab_label(root()).get_last_child().emit('clicked')
    yield 1500
    verify('tab close button after its pane closed', pids, base)

    # Closed before spawn_async has reported a PID. PREFILL also has an
    # on_spawn callback that wants the (now finalised) terminal.
    before = set(children(os.getpid()))
    for profile in (None, AUTO, PREFILL):
        app.add_tab(profile=profile)
        app._do_close_tab(root())
    yield 1500
    late = [p for p in set(children(os.getpid())) - before if start_time(p)]
    for p in late:
        family(p)
    check('close before spawn completes: no shell left', not late, f'{late}')

    # A shell that has exited has no PID to signal.
    saved_mode = app.settings.get('close_on_exit')
    app.settings['close_on_exit'] = 'never'
    app.add_tab()
    yield 900
    t = terms()[0]
    t.feed_child(b'exit\n')
    yield 700
    check('exited shell: child_pid forgotten', 'child_pid' not in app.tabs[t])
    app._do_close_tab(app.tabs[t]['tab_root'])
    del t
    app.settings['close_on_exit'] = saved_mode
    yield 700

    check('bystander tab untouched', alive(keep) == keep)


def quit_scenario(app, how):
    app._confirm_close = lambda _h, _b, on_confirm: on_confirm()
    app.add_tab()
    app._split_pane(Gtk.Orientation.HORIZONTAL)
    yield 900
    terms = list(app.tabs)
    terms[0].feed_child(b'sleep 9999\n')
    app.add_tab(profile=AUTO)
    yield 900
    pids = [p for m in app.tabs.values() for p in family(m['child_pid'])]
    print('PIDS', *pids, flush=True)
    if how == 'ctrl-q':
        app._request_quit()
    else:
        app.window.close()
    yield 5000
    print('STILL RUNNING', flush=True)


def drive(steps, done):
    def pump():
        try:
            delay = next(steps)
        except StopIteration:
            done()
            return False
        except Exception:
            import traceback
            traceback.print_exc()
            check('driver crashed', False)
            done()
            return False
        GLib.timeout_add(delay, pump)
        return False
    GLib.timeout_add(800, pump)


def run_app(make_steps):
    app = ttyga.DevFrame()
    app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    app.connect('activate', lambda a: drive(make_steps(a), a.quit))
    app.run(None)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == '--quit-via':
        run_app(lambda a: quit_scenario(a, sys.argv[2]))
        return 0

    for how in ('ctrl-q', 'window-close'):
        proc = subprocess.Popen([sys.executable, __file__, '--quit-via', how],
                                stdout=subprocess.PIPE, text=True)
        pids = []
        still = False
        for line in proc.stdout:
            if line.startswith('PIDS'):
                pids = [int(p) for p in line.split()[1:]]
                spawned.update((p, start_time(p)) for p in pids)
            still = still or line.startswith('STILL')
        proc.wait()
        time.sleep(1)
        check(f'quit via {how}: app exited, all children seen',
              len(pids) == 5 and not still, f'{pids}')
        check(f'quit via {how}: nothing left behind', not alive(pids), f'left {alive(pids)}')

    run_app(scenario)
    for p in alive(spawned):     # this process still holds the last pty open
        os.kill(p, signal.SIGKILL)

    bad = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(bad)}/{len(results)} passed", flush=True)
    return 1 if bad or not results else 0


sys.exit(main())

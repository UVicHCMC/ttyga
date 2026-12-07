# Sidebar clock: add a stopwatch mode

*Revised after code review — see “Known cost” and the behaviour rules, which
changed materially from the first draft.*

## Context

The sidebar clock (`ttyga.py:3509-3537`, drawn by `_draw_clock_time` /
`_draw_clock_date` at `ttyga.py:5306-5316`) only shows wall time. Add a stopwatch to
the same footer: a trigger icon starts it, it displays `HH:MM:SS`, and while it's
showing there are pause, reset, and switch-to-clock controls — with the stopwatch
continuing to run in the background when the user switches back to the clock.

Design settled with Greg:
- All control glyphs live in **one block to the right** of the time/date column —
  never inline on the date row. Clock mode: one start button. Stopwatch mode: the
  same block holds three stacked buttons (pause/resume, reset, switch-to-clock).
- The start trigger is a **new custom glyph** (`ttyga-stopwatch-symbolic`), added to
  `ttyga-icon-theme/` the way the split icons were.
- **Reset zeroes *and* pauses.** It does not reset-and-keep-running.

## Known cost: the clock digits shrink at narrow sidebars

`_draw_fitted_text` derives font size from available **width** (`ttyga.py:5294`), so
a control block beside the digits takes size out of them. Measured with the real
`SIDEBAR_MIN_W`/`MAX_W` of 200/360 (`ttyga.py:115-116`) and a ~40px block:

| Sidebar | Today | With block | Change |
|---|---|---|---|
| 200px (min) | 36.7px | 28.3px | **−23%** |
| 280px | 53.3px | 45.0px | −16% |
| 360px (max) | 54.7px | 54.7px | none |

At max width it's free — `CLOCK_TIME_AREA_H = 64` caps the font at 54.7px before
width ever binds. The cost is concentrated at narrow sidebars.

**Decision: build the approved layout, and drop `pad` in `_draw_fitted_text` from 8
to 4** (`ttyga.py:5293`), which recovers ~1.7px at min width. Then look at it.

If the shrink turns out to be objectionable in the flesh, the fallback that removes
it entirely is to keep `clock_time_area` full-width and put the control block in a
horizontal row beside the **date area only** — three buttons laid out *across* that
row in stopwatch mode (the date is blank there anyway, so they get the full sidebar
width). That preserves today's digit size exactly in both modes. It is a different
shape from what was approved, so it is a fallback, not the plan.

## Layout

Replace the vertical `clock_box` (`ttyga.py:3515-3537`) with a horizontal row:

```
clock_row (Box, horizontal)
 ├─ clock_col (Box, vertical, hexpand)      # unchanged: clock_time_area + clock_date_area
 └─ control_stack (Gtk.Stack, transition NONE)
      ├─ "clock":     Box(vertical) → 1 button, ttyga-stopwatch-symbolic
      └─ "stopwatch": Box(vertical, spacing 2) → 3 buttons:
                         pause/resume, reset, switch-to-clock
```

`Gtk.Stack` with `set_transition_type(NONE)` mirrors `ttyga.py:1529-1530`. Icons are
`Gtk.Image` + `set_pixel_size()` inside a `Gtk.Button`, per `ttyga.py:974-975`; all
buttons get `add_css_class('flat')` per existing convention.

**Leave `hhomogeneous` / `vhomogeneous` at their default `True`.** The stack then
sizes to its largest child, so block width — and therefore the clock's available
width — stays constant across mode switches. Setting either to `False` makes the
digits resize every time the mode toggles. The two children also happen to match up
well: 3 × ~18px flat buttons ≈ 90px, and the clock column is 64 + 26 = 90px.

`clock_time_area` and `clock_date_area` are **reused as-is** — no new drawing areas.
`_draw_clock_time` dispatches on mode; `_draw_fitted_text` needs no changes beyond
the `pad` tweak. In stopwatch mode `_clock_date_text` becomes `''`, which the
existing empty-text guard (`ttyga.py:5274`) already no-ops.

## State

Initialise in `DevFrame.__init__` (`ttyga.py:2927`) — pure state should not hang off
widget construction, even though `_build_window` happens to run exactly once
(`do_activate` early-returns at `ttyga.py:3406`):

```python
self._clock_mode = 'clock'          # 'clock' | 'stopwatch'
self._stopwatch_running = False
self._stopwatch_elapsed = 0.0       # accumulated seconds from completed segments
self._stopwatch_start_mono = None   # time.monotonic() when the current segment began
self._stopwatch_started_at = None   # wall-clock datetime of the first start (see below)
```

`time.monotonic()`, not wall-clock deltas — immune to NTP/DST steps. Adds
`import time` to `ttyga.py:19-30`. Not persisted to `app_state.json`; the stopwatch
is session-scoped.

## Methods on `DevFrame`

- `_stopwatch_seconds()` — `_stopwatch_elapsed` plus the in-flight segment if running.
- `_format_stopwatch(seconds)` — **`HH:MM:SS`, zero-padded, hours unbounded.**
  Padding is not cosmetic: character count drives font size, so un-padded hours make
  the display lurch 14% larger crossing 9:59:59 → 10:00:00 (measured: `0:04:12`
  renders at 32.4px vs `00:04:12` at 28.3px). Padded, it is always 8 characters —
  identical to `%H:%M:%S`, so clock and stopwatch render at the same size.
- `_build_stopwatch_controls()` — builds the two stack children; called once from
  `_build_window`.
- `_sync_stopwatch_icons()` — updates *two* things from `_stopwatch_running`:
  the pause/resume button's icon and tooltip
  (`media-playback-pause-symbolic` / `media-playback-start-symbolic`), **and the
  clock-mode trigger button**, which gets an `.accent` CSS class (or equivalent
  visual mark) while the stopwatch runs in the background. Without this, the
  headline feature — background continuation — is completely invisible: the trigger
  looks identical whether the stopwatch is at zero or 40 minutes deep.

Handlers, each ending in `self._update_clock()` to redraw immediately rather than
waiting for the next tick:

- `_on_stopwatch_open_clicked` — switches to stopwatch mode and flips the stack.
  **Starts the count only if `_stopwatch_elapsed == 0.0 and not _stopwatch_running`.**
  The trigger is overloaded — it means “start a new stopwatch” on a fresh one and
  “just show me it” on a backgrounded one. A bare “start if not running” rule gets
  the second case wrong: start → pause at 4:12 → switch to clock → click trigger
  would silently resume a deliberately paused stopwatch. Sets `_stopwatch_started_at`
  on a genuine fresh start.
- `_on_stopwatch_toggle_clicked` — pause: fold the current segment into
  `_stopwatch_elapsed`, clear `_stopwatch_running`. Resume: set
  `_stopwatch_start_mono = time.monotonic()`, set `_stopwatch_running`.
- `_on_stopwatch_reset_clicked` — `_stopwatch_running = False`,
  `_stopwatch_elapsed = 0.0`, `_stopwatch_start_mono = None`,
  `_stopwatch_started_at = None`.
- `_on_stopwatch_show_clock_clicked` — `_clock_mode = 'clock'`, flip the stack back.
  Deliberately does **not** touch `_stopwatch_running`; that is what makes the
  stopwatch keep counting in the background.

`_update_clock` (`ttyga.py:5259`) keeps firing every second in both modes (cheap, and
needed so a backgrounded stopwatch is current the instant it's reopened). In
stopwatch mode it sets `_clock_date_text` to the start time — `_stopwatch_started_at`
formatted as e.g. `started 14:32` — rather than `''`, which fills the otherwise dead
26px band with free information.

`_draw_clock_time` (`ttyga.py:5306`) picks its text source from `_clock_mode`, same
`CLOCK_TIME_MIN_PX` / `MAX_PX` bounds as today.

## Icon assets

Two new files in `ttyga-icon-theme/hicolor/scalable/actions/`, both following
`ttyga-split-horiz-symbolic.svg` exactly — 16×16 viewBox, `fill="currentColor"` so
GTK's symbolic recolouring picks up the theme foreground with no CSS:

- `ttyga-stopwatch-symbolic.svg` — the start trigger.
- `ttyga-clock-symbolic.svg` — switch-to-clock. **Not `alarm-symbolic`**: that is a
  bell, and the semantically right `clock-symbolic` is *not present in Adwaita*
  (verified — it ships only in Yaru), so it cannot be referenced safely. Drawing a
  second custom glyph costs one more 16×16 file in the directory we're already
  touching.

No registration code changes — `_register_app_icon()` (`ttyga.py:3158`) already
stages every SVG under `ttyga-icon-theme/` via `rglob('*.svg')`.

Stock Adwaita icons reused (both verified present):
`media-playback-start-symbolic`, `media-playback-pause-symbolic`, and
`view-refresh-symbolic` for reset.

## Constants (near `CLOCK_*`, `ttyga.py:119-124`)

```python
CLOCK_CONTROL_ICON_PX       = 28   # clock-mode single start button
CLOCK_CONTROL_ICON_PX_SMALL = 18   # stopwatch-mode 3-button stack
```

## Project contract (both mandated by `CLAUDE.md`)

- Bump `APP_VERSION` (`ttyga.py:47`) 0.6.54 → **0.6.55**.
- Update `STATE.md`: revise `next` / `blocked_on` / `updated`, prepend a dated entry.

## Out of scope

- No persistence across restarts.
- No lap/split times.
- No keyboard shortcut — mouse-only, matching the rest of the sidebar chrome.

## Verification

Appearance is verified by eye here, not by script (`CLAUDE.md`: screenshots come back
stale). One **optional** headless test is worth considering: `_stopwatch_seconds()`
and `_format_stopwatch()` are pure functions with no GTK, and the pause/resume
accumulation is the only place in this feature a real bug can hide. A ~20-line check
across a start/pause/resume/reset cycle fits the two existing point-in-time scripts.

Manual pass — run `python3 ttyga.py`:

1. Click the trigger → stopwatch appears at `00:00:00` and counts up.
2. Pause → count stops. Resume → continues from the paused value, not zero.
3. Reset while running → `00:00:00` **and paused**.
4. Switch to clock while running → clock returns, **trigger shows the running mark**.
   Wait, reopen → elapsed has advanced correctly.
5. **Pause, switch to clock, reopen → it must still be paused at the same value.**
   (The bug the revised open rule exists to prevent.)
6. Toggle modes repeatedly → the digits must not change size (stack homogeneity).
7. Drag the sidebar between 200 and 360px → digits and control block both stay sane.
8. Let it cross 10:00:00 → no size jump (zero-padding).
9. Switch `light` / `dark` / `nord` → both custom glyphs recolour like the split icons.

Then ask Greg to look — in particular at item 7, whether the narrow-sidebar shrink in
“Known cost” is acceptable or the fallback layout is needed.

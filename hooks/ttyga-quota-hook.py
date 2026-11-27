#!/usr/bin/env python3
"""Claude Code hook — records usage-limit state where ttyga can see it.

Registered for two hook events in ~/.claude/settings.json:

  StopFailure   fires when a turn ends in an error. When that error is a
                usage limit, the reset time is written to quota.json and
                ttyga counts down to it in the sidebar.
  Notification  fires (among much else) when Claude Code's own auto-resume
                either continues the task or gives up. That outcome is
                stamped onto the same file so the alarm can say which
                happened.

Why the transcript is read: the StopFailure payload carries only `error`,
`error_details` and `last_assistant_message` — not the structured limit
data. The reset time lives on the assistant message as
`quotaLimits.resetsAt` (epoch seconds), which the transcript records. The
rendered message text is no use: it is a 12-hour local-time string with no
date ("your session limit resets 2:40pm (America/Vancouver)").

Hooks must stay quiet and must never fail the turn: every path exits 0.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path

QUOTA_FILE = Path(
    os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'ttyga' / 'quota.json'

# The error kinds worth reacting to, out of the ~40 StopFailure can report.
ERROR_RATE_LIMIT = 'rate_limit'
ERROR_CREDIT      = 'credit_balance_low'

# Auto-resume outcomes, as notification_type values.
RESUME_OUTCOMES = {
    'quota_auto_resume_fired':    'resumed',
    'quota_auto_resume_stale':    'stale',
    'quota_auto_resume_disabled': 'disabled',
}

# The hook can fire before the error message is flushed to the transcript.
TAIL_BYTES    = 1024 * 1024
TAIL_ATTEMPTS = 4
TAIL_DELAY_S  = 0.4

log = logging.getLogger('ttyga-quota-hook')


@dataclass
class Quota:
    """What ttyga reads. `resets_at` is epoch seconds, None for a credit
    exhaustion — that one has no reset to wait for."""
    resets_at: int | None
    kind: str
    message: str
    written_at: int
    outcome: str | None = None


def _tail_lines(path: Path, nbytes: int = TAIL_BYTES) -> list[str]:
    """Last nbytes of a JSONL file, split into whole lines.

    Transcripts run to megabytes, so this never reads the whole file. The
    first line of the window is dropped: a byte offset lands mid-line.
    """
    try:
        size = path.stat().st_size
        with path.open('rb') as f:
            if size > nbytes:
                f.seek(size - nbytes)
                f.readline()
            data = f.read()
    except OSError as exc:
        log.debug('transcript unreadable: %s', exc)
        return []
    return data.decode('utf-8', errors='replace').splitlines()


def _find_quota_limits(path: Path) -> tuple[dict, str] | None:
    """Search a transcript backwards for a rate-limit error still in force.

    Returns (quotaLimits, message text), or None.

    Only a `resetsAt` in the future is accepted. That guard is what makes
    this safe rather than just approximate: the hook and the transcript
    write are not ordered against each other, so on the first pass the new
    error may not be on disk yet, and a long session can hold several
    earlier limits that have since reset. Without the guard the scan would
    happily return one of those and ttyga would count down to a time that
    has already gone by. Retry until the real one lands.
    """
    for attempt in range(TAIL_ATTEMPTS):
        now = int(time.time())
        for line in reversed(_tail_lines(path)):
            if 'quotaLimits' not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get('type') != 'assistant' or rec.get('error') != ERROR_RATE_LIMIT:
                continue
            limits = rec.get('quotaLimits')
            if not isinstance(limits, dict):
                continue
            resets_at = limits.get('resetsAt')
            if isinstance(resets_at, int) and resets_at > now:
                return limits, _message_text(rec)
        if attempt < TAIL_ATTEMPTS - 1:
            time.sleep(TAIL_DELAY_S)
    return None


def _message_text(rec: dict) -> str:
    """The rendered error line, for display only — never parsed."""
    content = (rec.get('message') or {}).get('content') or []
    parts = [b.get('text', '') for b in content if isinstance(b, dict)]
    return ' '.join(p for p in parts if p).strip()


def _read_quota() -> dict:
    try:
        with QUOTA_FILE.open() as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_quota(quota: Quota, dry_run: bool = False) -> None:
    payload = json.dumps(asdict(quota), indent=2) + '\n'
    if dry_run:
        print(f'--- would write {QUOTA_FILE}\n{payload}', end='')
        return
    try:
        QUOTA_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Atomic: ttyga's file monitor must never observe a half-written file.
        tmp = QUOTA_FILE.with_suffix('.json.tmp')
        tmp.write_text(payload)
        os.replace(tmp, QUOTA_FILE)
    except OSError as exc:
        log.debug('quota write failed: %s', exc)


def _on_stop_failure(event: dict, dry_run: bool) -> None:
    error = event.get('error', '')

    if error == ERROR_CREDIT:
        _write_quota(Quota(
            resets_at=None,
            kind='credit',
            message=event.get('last_assistant_message', '') or 'Credit balance too low',
            written_at=int(time.time())), dry_run)
        return

    if error != ERROR_RATE_LIMIT:
        return

    transcript = event.get('transcript_path')
    if not transcript:
        return
    found = _find_quota_limits(Path(transcript))
    if found is None:
        log.debug('no quotaLimits found in %s', transcript)
        return
    limits, message = found

    _write_quota(Quota(
        resets_at=int(limits['resetsAt']),
        kind=str(limits.get('rateLimitType') or 'usage_limit'),
        message=message or event.get('last_assistant_message', ''),
        written_at=int(time.time())), dry_run)


def _on_notification(event: dict, dry_run: bool) -> None:
    outcome = RESUME_OUTCOMES.get(event.get('notification_type', ''))
    if outcome is None:
        return
    current = _read_quota()
    resets_at = current.get('resets_at')
    # Only label a countdown that is still pending; a stale file from an
    # earlier limit must not be resurrected by a later notification.
    if not isinstance(resets_at, int) or resets_at <= int(time.time()):
        return
    _write_quota(Quota(
        resets_at=resets_at,
        kind=str(current.get('kind', 'usage_limit')),
        message=str(current.get('message', '')),
        written_at=int(time.time()),
        outcome=outcome), dry_run)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--dry-run', action='store_true',
                    help='print what would be written instead of writing it')
    ap.add_argument('--verbose', action='store_true', help='log to stderr')
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.CRITICAL,
                        format='%(name)s: %(message)s')

    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError) as exc:
        log.debug('unreadable hook payload: %s', exc)
        return 0
    if not isinstance(event, dict):
        return 0

    name = event.get('hook_event_name', '')
    try:
        if name == 'StopFailure':
            _on_stop_failure(event, args.dry_run)
        elif name == 'Notification':
            _on_notification(event, args.dry_run)
    except Exception as exc:                      # never fail the turn
        log.debug('hook error: %s', exc)
    return 0


if __name__ == '__main__':
    sys.exit(main())

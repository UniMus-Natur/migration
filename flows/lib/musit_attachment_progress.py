"""One-line progress for the attachment backfill, including a finish estimate.

The estimate uses the object-walk rate over the last few minutes. Objects with
nothing to copy are fast, and objects whose files are already stored are fast,
so a lifetime average from the start of a resume would claim the run is almost
done.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

_RECENT_WINDOW_S = 300.0
_MIN_RATE_WINDOW_S = 30.0
_LOG_INTERVAL_S = 60.0
_SAMPLE_GAP_S = 10.0


def format_backfill_progress(
    *,
    collection_code: str,
    seen: int,
    total: int,
    created: int,
    skipped: int,
    failed: int,
    elapsed_s: float,
    recent_seen: int,
    recent_elapsed_s: float,
    catalog: str | None,
    now: datetime,
) -> str:
    """Return the info line for the current position in the objectmap walk."""
    pct = (100.0 * seen / total) if total else 100.0
    catalog_bit = f" catalog={catalog}" if catalog else ""
    rate_per_s = _objects_per_second(
        seen=seen,
        elapsed_s=elapsed_s,
        recent_seen=recent_seen,
        recent_elapsed_s=recent_elapsed_s,
    )
    if total <= 0 or seen >= total:
        eta_bit = "eta done"
    elif rate_per_s is None:
        eta_bit = "eta pending"
    else:
        eta_s = (total - seen) / rate_per_s
        finish = now + timedelta(seconds=eta_s)
        eta_bit = f"eta {_format_span(eta_s)} at {finish.strftime('%Y-%m-%d %H:%M')} UTC"
    if rate_per_s is None:
        rate_bit = "rate pending"
    else:
        rate_bit = f"{rate_per_s * 60:.1f} obj/min"
    return (
        f"attachment backfill {collection_code} {seen}/{total} ({pct:.1f}%)"
        f"{catalog_bit} created={created} skipped={skipped} failed={failed} "
        f"{rate_bit} {eta_bit}"
    )


def _objects_per_second(
    *,
    seen: int,
    elapsed_s: float,
    recent_seen: int,
    recent_elapsed_s: float,
) -> float | None:
    if recent_elapsed_s >= _MIN_RATE_WINDOW_S and recent_seen > 0:
        return recent_seen / recent_elapsed_s
    if elapsed_s >= _MIN_RATE_WINDOW_S and seen > 0:
        return seen / elapsed_s
    return None


def _format_span(seconds: float) -> str:
    whole = max(int(round(seconds)), 0)
    days, rest = divmod(whole, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{whole}s"


class BackfillProgress:
    """Log a throttled progress line while the backfill walks the objectmap."""

    def __init__(self, *, collection_code: str, total: int, started: float) -> None:
        self.collection_code = collection_code
        self.total = total
        self.started = started
        self._last_log = 0.0
        self._samples: deque[tuple[float, int]] = deque()

    def maybe(self, stats: Any, *, catalog: str | None = None, force: bool = False, now_mono: float | None = None) -> None:
        import time

        now_mono = time.monotonic() if now_mono is None else now_mono
        self._note(now_mono, int(stats.objects_seen))
        due = force or int(stats.objects_seen) <= 1 or (now_mono - self._last_log) >= _LOG_INTERVAL_S
        if not due:
            return
        from flows.lib.musit_dataset_loader import _log

        self._last_log = now_mono
        old_t, old_seen = self._samples[0]
        _log(
            "info",
            "%s",
            format_backfill_progress(
                collection_code=self.collection_code,
                seen=int(stats.objects_seen),
                total=self.total,
                created=int(stats.attachments_created),
                skipped=int(stats.attachments_skipped),
                failed=int(stats.attachments_failed),
                elapsed_s=now_mono - self.started,
                recent_seen=int(stats.objects_seen) - old_seen,
                recent_elapsed_s=now_mono - old_t,
                catalog=catalog,
                now=datetime.now(timezone.utc),
            ),
        )

    def _note(self, now_mono: float, seen: int) -> None:
        if not self._samples or now_mono - self._samples[-1][0] >= _SAMPLE_GAP_S:
            self._samples.append((now_mono, seen))
        else:
            self._samples[-1] = (now_mono, seen)
        cutoff = now_mono - _RECENT_WINDOW_S
        while len(self._samples) > 1 and self._samples[0][0] < cutoff:
            self._samples.popleft()

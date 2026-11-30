"""Progress lines for the attachment backfill include a finish estimate."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from flows.lib.musit_attachment_progress import format_backfill_progress

_NOW = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)


class FormatBackfillProgressTests(unittest.TestCase):
    def test_estimate_uses_the_recent_rate_and_names_the_finish_time(self) -> None:
        # 100 objects in 5 minutes → 20/min. 900 left → 45 minutes.
        text = format_backfill_progress(
            collection_code="O-V",
            seen=100,
            total=1000,
            created=80,
            skipped=15,
            failed=1,
            elapsed_s=3600,
            recent_seen=100,
            recent_elapsed_s=300,
            catalog="O-V-2008191",
            now=_NOW,
        )
        self.assertIn("O-V 100/1000 (10.0%)", text)
        self.assertIn("catalog=O-V-2008191", text)
        self.assertIn("created=80 skipped=15 failed=1", text)
        self.assertIn("20.0 obj/min", text)
        self.assertIn("eta 45m at 2026-11-30 20:45 UTC", text)

    def test_long_run_includes_days(self) -> None:
        text = format_backfill_progress(
            collection_code="O-V",
            seen=10_000,
            total=1_150_000,
            created=9_000,
            skipped=0,
            failed=20,
            elapsed_s=300,
            recent_seen=100,
            recent_elapsed_s=300,
            catalog=None,
            now=_NOW,
        )
        self.assertNotIn("catalog=", text)
        self.assertIn("eta 39d14h at 2027-01-09 10:00 UTC", text)

    def test_eta_waits_until_there_is_a_rate(self) -> None:
        text = format_backfill_progress(
            collection_code="O-V",
            seen=2,
            total=100,
            created=0,
            skipped=0,
            failed=0,
            elapsed_s=5,
            recent_seen=2,
            recent_elapsed_s=5,
            catalog=None,
            now=_NOW,
        )
        self.assertIn("rate pending", text)
        self.assertIn("eta pending", text)

    def test_finished_walk_says_done(self) -> None:
        text = format_backfill_progress(
            collection_code="O-V",
            seen=10,
            total=10,
            created=4,
            skipped=6,
            failed=0,
            elapsed_s=60,
            recent_seen=10,
            recent_elapsed_s=60,
            catalog=None,
            now=_NOW,
        )
        self.assertIn("10/10 (100.0%)", text)
        self.assertIn("eta done", text)

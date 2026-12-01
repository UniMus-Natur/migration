"""The attachment backfill keeps four originals in flight, under a byte budget."""

from __future__ import annotations

import threading
import time
import unittest
from dataclasses import dataclass

from flows.lib.musit_attachment_window import (
    IN_FLIGHT_BYTE_BUDGET,
    UNKNOWN_SIZE_RESERVATION,
    TransferWindow,
    admit_transfer,
    reservation_bytes,
)


class ReservationTests(unittest.TestCase):
    def test_known_size_is_reserved_as_is(self) -> None:
        self.assertEqual(reservation_bytes(30_000_000), 30_000_000)

    def test_missing_or_non_positive_size_reserves_a_large_slot(self) -> None:
        self.assertEqual(reservation_bytes(None), UNKNOWN_SIZE_RESERVATION)
        self.assertEqual(reservation_bytes(0), UNKNOWN_SIZE_RESERVATION)
        self.assertEqual(reservation_bytes(-1), UNKNOWN_SIZE_RESERVATION)


class AdmitTests(unittest.TestCase):
    def test_first_file_runs_even_when_it_exceeds_the_budget(self) -> None:
        self.assertTrue(admit_transfer(0, 0, IN_FLIGHT_BYTE_BUDGET * 2))

    def test_worker_cap(self) -> None:
        self.assertFalse(admit_transfer(4, 1_000, 1_000, workers=4, byte_budget=IN_FLIGHT_BYTE_BUDGET))
        self.assertTrue(admit_transfer(3, 1_000, 1_000, workers=4, byte_budget=IN_FLIGHT_BYTE_BUDGET))

    def test_four_large_scans_fit_in_the_budget(self) -> None:
        one = 700_000_000
        self.assertTrue(
            admit_transfer(3, 3 * one, one, workers=4, byte_budget=IN_FLIGHT_BYTE_BUDGET)
        )

    def test_byte_budget_blocks_past_the_cap(self) -> None:
        self.assertFalse(
            admit_transfer(
                1,
                IN_FLIGHT_BYTE_BUDGET - 1_000,
                2_000,
                workers=4,
                byte_budget=IN_FLIGHT_BYTE_BUDGET,
            )
        )


@dataclass
class _Job:
    reserved_bytes: int
    label: str = ""
    fail: bool = False


class WindowTests(unittest.TestCase):
    def test_at_most_four_transfers_overlap(self) -> None:
        barrier = threading.Barrier(4)
        in_flight = 0
        peak = 0
        lock = threading.Lock()

        def transfer(job: _Job) -> str:
            nonlocal in_flight, peak
            with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            barrier.wait(timeout=2)
            with lock:
                in_flight -= 1
            return job.label

        window = TransferWindow(transfer, lambda *_args: None, workers=4, byte_budget=IN_FLIGHT_BYTE_BUDGET)
        try:
            for i in range(8):
                window.submit(_Job(reserved_bytes=1, label=str(i)))
        finally:
            window.close()
        self.assertEqual(peak, 4)

    def test_byte_budget_keeps_large_files_from_overlapping(self) -> None:
        in_flight = 0
        peak = 0
        lock = threading.Lock()

        def transfer(job: _Job) -> int:
            nonlocal in_flight, peak
            with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            time.sleep(0.05)
            with lock:
                in_flight -= 1
            return job.reserved_bytes

        window = TransferWindow(
            transfer,
            lambda *_args: None,
            workers=4,
            byte_budget=1_000_000_000,
        )
        try:
            for _ in range(3):
                window.submit(_Job(reserved_bytes=600_000_000))
        finally:
            window.close()
        self.assertEqual(peak, 1)

    def test_results_are_delivered_on_the_caller_and_errors_do_not_drop_siblings(self) -> None:
        caller = threading.get_ident()
        seen: list[tuple[str, int, BaseException | None]] = []

        def transfer(job: _Job) -> str:
            if job.fail:
                raise RuntimeError("boom")
            return job.label

        def on_result(job: _Job, result: str | None, error: BaseException | None) -> None:
            self.assertEqual(threading.get_ident(), caller)
            seen.append((job.label, 0 if error is None else 1, error if error is None else type(error)))

        window = TransferWindow(transfer, on_result, workers=2, byte_budget=IN_FLIGHT_BYTE_BUDGET)
        try:
            window.submit(_Job(reserved_bytes=1, label="bad", fail=True))
            window.submit(_Job(reserved_bytes=1, label="good"))
        finally:
            window.close()
        labels = sorted(item[0] for item in seen)
        self.assertEqual(labels, ["bad", "good"])
        errors = [item[2] for item in seen if item[1]]
        self.assertEqual(errors, [RuntimeError])

"""Bound how many MUSIT originals are transferred at once during attachment backfill.

Downloads are the slow step. Four concurrent Unimus downloads filled the path
from the worker, and a fifth connection did not go faster. Each original is
spooled to a temp file and uploaded a chunk at a time, so the byte budget
limits disk in use rather than RAM. It is one gibibyte per worker, which lets
four of the ~700 MB Oslo scans run together. A file bigger than the budget
still runs alone. Oracle reads and Specify writes stay on the caller thread;
only ``transfer`` runs in the pool.
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Callable

# Measured on the staging worker: 4 concurrent Unimus downloads ≈ 23 MB/s,
# and a 5th connection no longer improved the pipe.
DOWNLOAD_WORKERS = 4
# One gibibyte of spool per worker. Files are on disk, so this is not a RAM cap.
IN_FLIGHT_BYTE_BUDGET = DOWNLOAD_WORKERS * 1024**3
# FIL_STORRELSE is missing or negative for some originals (Tromsø size -1).
# Reserve a large slot so several of those cannot all turn out to be 600 MB.
UNKNOWN_SIZE_RESERVATION = 256 * 1024 * 1024


def reservation_bytes(size: int | None) -> int:
    """Bytes to reserve before starting a transfer."""
    if size is not None and size > 0:
        return int(size)
    return UNKNOWN_SIZE_RESERVATION


def admit_transfer(
    in_flight: int,
    in_flight_bytes: int,
    next_bytes: int,
    *,
    workers: int = DOWNLOAD_WORKERS,
    byte_budget: int = IN_FLIGHT_BYTE_BUDGET,
) -> bool:
    """True when another transfer may start.

    The first in-flight file is always allowed, even when it alone exceeds
    ``byte_budget``. Otherwise both the worker count and the byte budget apply.
    """
    if in_flight <= 0:
        return True
    if in_flight >= workers:
        return False
    return in_flight_bytes + next_bytes <= byte_budget


class TransferWindow:
    """Run ``transfer(job)`` for jobs that carry ``reserved_bytes``.

    ``on_result(job, result, error)`` is called on the thread that submits,
    in the order completions are reaped. ``error`` is set when ``transfer``
    raised; ``result`` is set otherwise.
    """

    def __init__(
        self,
        transfer: Callable[[Any], Any],
        on_result: Callable[[Any, Any, BaseException | None], None],
        *,
        workers: int = DOWNLOAD_WORKERS,
        byte_budget: int = IN_FLIGHT_BYTE_BUDGET,
    ) -> None:
        self._transfer = transfer
        self._on_result = on_result
        self._workers = workers
        self._budget = byte_budget
        self._executor = ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="musit-media",
        )
        self._futures: dict[Any, Any] = {}
        self._bytes = 0
        self._closed = False

    def submit(self, job: Any) -> None:
        reserved = int(job.reserved_bytes)
        while not admit_transfer(
            len(self._futures),
            self._bytes,
            reserved,
            workers=self._workers,
            byte_budget=self._budget,
        ):
            self._reap(block=True)
        self._reap(block=False)
        future = self._executor.submit(self._transfer, job)
        self._futures[future] = job
        self._bytes += reserved

    def close(self) -> None:
        """Reap every submitted job, then stop the pool. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        first: BaseException | None = None
        try:
            while self._futures:
                try:
                    self._reap(block=True)
                except Exception as exc:  # noqa: BLE001
                    if first is None:
                        first = exc
        finally:
            self._executor.shutdown(wait=True, cancel_futures=True)
        if first is not None:
            raise first

    def _reap(self, *, block: bool) -> None:
        if not self._futures:
            return
        done, _pending = wait(
            set(self._futures),
            timeout=None if block else 0,
            return_when=FIRST_COMPLETED,
        )
        first: BaseException | None = None
        for future in done:
            job = self._futures.pop(future)
            self._bytes -= int(job.reserved_bytes)
            try:
                result = future.result()
                error: BaseException | None = None
            except BaseException as exc:  # noqa: BLE001
                result = None
                error = exc
            try:
                self._on_result(job, result, error)
            except BaseException as exc:  # noqa: BLE001
                if first is None:
                    first = exc
        if first is not None:
            raise first

"""Prefect flow: vascular fix 2, clear the redundant Administrative line.

One collection per run. Blanks CollectionObject.text8 when text3.admin already
contains that same line. Rows whose line is not in the JSON are left as they are.
Does not read Oracle and does not rebuild specimens.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from prefect import flow, get_run_logger, task

from flows.lib.migration_report_s3 import migration_report_s3_key
from flows.lib.migration_report_upload import upload_migration_report_json_task
from flows.lib.musit_vascular_text8_fix import Text8FixStats, clear_vascular_text8
from flows.lib.specify_setup import setup_django
from flows.vascular_fix_1 import vascular_dataset_config

REPORT_CATEGORY = "vascular-fix-2"


def _build_report(
    *,
    collection_code: str,
    ts: str,
    dry_run: bool,
    limit: int | None,
    stats: Text8FixStats,
) -> dict[str, Any]:
    return {
        "report_version": 1,
        "flow": "vascular_fix_2",
        "generated_at_utc": ts,
        "dry_run": dry_run,
        "limit": limit,
        "dataset": {"specify_collection_code": collection_code},
        "stats": {
            "objects_seen": stats.objects_seen,
            "cleared": stats.cleared,
            "kept": stats.kept,
            "unchanged": stats.unchanged,
            "examples": stats.examples,
            "elapsed_s": round(stats.elapsed_s, 2),
        },
    }


@task(retries=0, retry_delay_seconds=10)
def vascular_fix_2_task(
    collection_code: str,
    dry_run: bool,
    limit: int | None,
) -> Text8FixStats:
    """Clear text8 for one vascular collection."""
    from flows.lib.musit_dataset_loader import _resolve_specify_context

    config = vascular_dataset_config(collection_code)
    collection_id = int(_resolve_specify_context(config).collection.id)
    return clear_vascular_text8(
        collection_id,
        collection_code=config.specify_collection_code,
        dry_run=dry_run,
        limit=limit,
    )


@flow(
    name="Vascular fix 2",
    description=(
        "Clear the Administrative line (text8) on one vascular collection when the "
        "JSON archive already has that same line. Rows that would lose information "
        "are left alone. Default dry_run. Set collection_code to O-V, TRH-V, BG-S, "
        "BG-G, TROM-V, KMN-V, SVG-V, or TROM-V-H."
    ),
)
def vascular_fix_2_flow(
    collection_code: str = "O-V",
    dry_run: bool = True,
    limit: int | None = None,
) -> dict[str, Any]:
    """Clear text8 for ``collection_code``. Run one collection at a time."""
    logger = get_run_logger()
    config = vascular_dataset_config(collection_code)
    logger.info(
        "vascular_fix_2 | %s | dry_run=%s limit=%s",
        config.specify_collection_code,
        dry_run,
        limit,
    )
    setup_django()
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stats = vascular_fix_2_task(config.specify_collection_code, dry_run, limit)
    report = _build_report(
        collection_code=config.specify_collection_code,
        ts=ts,
        dry_run=dry_run,
        limit=limit,
        stats=stats,
    )
    uploaded = upload_migration_report_json_task(report, migration_report_s3_key(REPORT_CATEGORY, ts))
    for uri in uploaded:
        logger.info("Uploaded report: %s", uri)
    return {
        "collection_code": config.specify_collection_code,
        "dry_run": dry_run,
        "objects_seen": stats.objects_seen,
        "cleared": stats.cleared,
        "kept": stats.kept,
        "unchanged": stats.unchanged,
        "examples": stats.examples,
        "report_uploaded": bool(uploaded),
    }

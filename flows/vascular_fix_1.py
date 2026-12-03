"""Prefect flow: vascular fix 1, note fields on specimens already in Specify.

One collection per run. Rewrites Collectors note, Adm note, determination notes,
and the Administrative line from Oracle, and merges the redundant copy into the
existing specimen JSON. Does not rebuild specimens.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from prefect import flow, get_run_logger, task

from flows.lib.migration_report_s3 import migration_report_s3_key
from flows.lib.migration_report_upload import upload_migration_report_json_task
from flows.lib.musit_dataset_loader import MusitDatasetConfig
from flows.lib.musit_vascular_note_fix import NoteFixStats, fix_vascular_notes
from flows.lib.oracle_connectivity import create_oracle_connection, get_oracle_config_from_env
from flows.lib.specify_setup import setup_django

REPORT_CATEGORY = "vascular-fix-1"


def vascular_dataset_config(collection_code: str) -> MusitDatasetConfig:
    """Return one vascular dataset. Entomology is a later fix, not this one."""
    from flows.migrate_oslo_vascular import (
        AGDER_VASCULAR_CONFIG,
        BERGEN_GLOBAL_CONFIG,
        BERGEN_NORDIC_CONFIG,
        NTNU_VASCULAR_CONFIG,
        OSLO_VASCULAR_CONFIG,
        STAVANGER_VASCULAR_CONFIG,
        TROMSO_GARDEN_CONFIG,
        TROMSO_VASCULAR_CONFIG,
    )

    configs = (
        OSLO_VASCULAR_CONFIG,
        NTNU_VASCULAR_CONFIG,
        BERGEN_NORDIC_CONFIG,
        BERGEN_GLOBAL_CONFIG,
        TROMSO_VASCULAR_CONFIG,
        AGDER_VASCULAR_CONFIG,
        STAVANGER_VASCULAR_CONFIG,
        TROMSO_GARDEN_CONFIG,
    )
    wanted = collection_code.strip()
    for config in configs:
        if config.specify_collection_code == wanted:
            return config
    known = ", ".join(config.specify_collection_code for config in configs)
    raise ValueError(f"Unknown vascular collection_code {collection_code!r}. Known: {known}")


def _build_report(
    *,
    config: MusitDatasetConfig,
    ts: str,
    oracle_env: str,
    dry_run: bool,
    limit: int | None,
    only_catalog: str | None,
    only_object_id: int | None,
    stats: NoteFixStats,
) -> dict[str, Any]:
    return {
        "report_version": 1,
        "flow": "vascular_fix_1",
        "generated_at_utc": ts,
        "oracle_env": oracle_env,
        "dry_run": dry_run,
        "limit": limit,
        "only_catalog": only_catalog,
        "only_object_id": only_object_id,
        "dataset": {
            "oracle_schema": config.oracle_schema,
            "institutioncode": config.institutioncode,
            "collectioncode": config.collectioncode,
            "specify_collection_code": config.specify_collection_code,
        },
        "stats": {
            "objects_seen": stats.objects_seen,
            "objects_missing": stats.objects_missing,
            "objects_updated": stats.objects_updated,
            "objects_unchanged": stats.objects_unchanged,
            "objects_unpaired": stats.objects_unpaired,
            "adm_notes_updated": stats.adm_notes_updated,
            "collectors_notes_updated": stats.collectors_notes_updated,
            "determination_notes_updated": stats.determination_notes_updated,
            "admin_lines_updated": stats.admin_lines_updated,
            "json_updated": stats.json_updated,
            "errors": stats.errors,
            "examples": stats.examples,
            "elapsed_s": round(stats.elapsed_s, 2),
        },
    }


@task(retries=0, retry_delay_seconds=10)
def vascular_fix_1_task(
    collection_code: str,
    oracle_env: str,
    dry_run: bool,
    limit: int | None,
    only_catalog: str | None,
    only_object_id: int | None,
) -> NoteFixStats:
    """Fix note fields for one vascular collection."""
    from flows.lib.musit_catalog_lookup import resolve_musit_object_ids

    if only_catalog and only_object_id is not None:
        raise ValueError("Specify only one of only_catalog or only_object_id")

    config = vascular_dataset_config(collection_code)
    ora_cfg = get_oracle_config_from_env(oracle_env)
    conn = create_oracle_connection(ora_cfg)
    try:
        with conn.cursor() as cursor:
            pinned: list[int] | None = None
            if only_catalog or only_object_id is not None:
                pinned = resolve_musit_object_ids(
                    cursor,
                    oracle_schema=config.oracle_schema,
                    institutioncode=config.institutioncode,
                    collectioncode=config.collectioncode,
                    catalog_number=only_catalog,
                    object_id=only_object_id,
                    parent_object_id=config.parent_object_id,
                )
            return fix_vascular_notes(
                config,
                oracle_cursor=cursor,
                dry_run=dry_run,
                limit=limit,
                only_object_ids=pinned,
            )
    finally:
        conn.close()


@flow(
    name="Vascular fix 1",
    description=(
        "Separate Collectors note, Adm note, and determination notes on specimens "
        "already loaded for one vascular collection. Merges the redundant copy into "
        "the existing JSON. Default dry_run. Set collection_code to O-V, TRH-V, "
        "BG-S, BG-G, TROM-V, KMN-V, SVG-V, or TROM-V-H."
    ),
)
def vascular_fix_1_flow(
    collection_code: str = "O-V",
    oracle_env: str = "PROD",
    dry_run: bool = True,
    limit: int | None = None,
    only_catalog: str | None = None,
    only_object_id: int | None = None,
) -> dict[str, Any]:
    """Fix notes for ``collection_code``. Run one collection at a time."""
    logger = get_run_logger()
    config = vascular_dataset_config(collection_code)
    logger.info(
        "vascular_fix_1 | %s | oracle_env=%s dry_run=%s limit=%s only_catalog=%s only_object_id=%s",
        config.specify_collection_code,
        oracle_env,
        dry_run,
        limit,
        only_catalog,
        only_object_id,
    )
    setup_django()
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stats = vascular_fix_1_task(
        config.specify_collection_code,
        oracle_env,
        dry_run,
        limit,
        only_catalog,
        only_object_id,
    )
    report = _build_report(
        config=config,
        ts=ts,
        oracle_env=oracle_env,
        dry_run=dry_run,
        limit=limit,
        only_catalog=only_catalog,
        only_object_id=only_object_id,
        stats=stats,
    )
    uploaded = upload_migration_report_json_task(report, migration_report_s3_key(REPORT_CATEGORY, ts))
    for uri in uploaded:
        logger.info("Uploaded report: %s", uri)
    return {
        "collection_code": config.specify_collection_code,
        "dry_run": dry_run,
        "objects_seen": stats.objects_seen,
        "objects_updated": stats.objects_updated,
        "objects_unchanged": stats.objects_unchanged,
        "objects_unpaired": stats.objects_unpaired,
        "examples": stats.examples,
        "report_uploaded": bool(uploaded),
    }

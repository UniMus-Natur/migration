"""Prefect flow: backfill MUSIT originals and PDFs onto an existing Specify collection.

The specimen flows leave media behind (``skip_media``). This flow walks
``migration_oracle_objectmap`` for one Specify collection and stores:

* the uploaded original in each Avbilder group (TIFF when that was the upload,
  JPEG when the upload is a JPEG, raw when a raw file was stored)
* every PDF linked as Beskriver, fetched from ``web_hent_pdf.php``

Generated large/small JPEGs are not copied. Re-runs skip mediafil ids already
recorded on the collection object.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from prefect import flow, get_run_logger, task

from flows.lib.migration_report_s3 import migration_report_s3_key
from flows.lib.migration_report_upload import upload_migration_report_json_task
from flows.lib.musit_attachment_backfill import AttachmentBackfillStats, backfill_musit_attachments
from flows.lib.musit_dataset_loader import MusitDatasetConfig
from flows.lib.oracle_connectivity import create_oracle_connection, get_oracle_config_from_env
from flows.lib.specify_setup import setup_django

REPORT_CATEGORY = "musit-attachments"


def attachment_dataset_config(collection_code: str) -> MusitDatasetConfig:
    """Return the MUSIT dataset whose Specify collection code is ``collection_code``."""
    from flows.migrate_nhmo_entomology import NHMO_ENTOMOLOGY_CONFIG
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
        NHMO_ENTOMOLOGY_CONFIG,
    )
    wanted = collection_code.strip()
    for config in configs:
        if config.specify_collection_code == wanted:
            return config
    known = ", ".join(config.specify_collection_code for config in configs)
    raise ValueError(f"Unknown collection_code {collection_code!r}. Known collections: {known}")


def _build_report(
    *,
    config: MusitDatasetConfig,
    ts: str,
    oracle_env: str,
    dry_run: bool,
    limit: int | None,
    only_catalog: str | None,
    only_object_id: int | None,
    stats: AttachmentBackfillStats,
) -> dict[str, Any]:
    return {
        "report_version": 1,
        "flow": "backfill_musit_attachments",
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
            "groups_seen": stats.groups_seen,
            "attachments_created": stats.attachments_created,
            "attachments_skipped": stats.attachments_skipped,
            "attachments_failed": stats.attachments_failed,
            "errors": stats.errors,
            "elapsed_s": round(stats.elapsed_s, 2),
        },
    }


@task(retries=0, retry_delay_seconds=10)
def backfill_musit_attachments_task(
    collection_code: str,
    oracle_env: str,
    dry_run: bool,
    limit: int | None,
    only_catalog: str | None,
    only_object_id: int | None,
) -> AttachmentBackfillStats:
    """Download originals and PDFs for one collection."""
    from flows.lib.musit_catalog_lookup import resolve_musit_object_ids

    if only_catalog and only_object_id is not None:
        raise ValueError("Specify only one of only_catalog or only_object_id")

    config = attachment_dataset_config(collection_code)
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
            return backfill_musit_attachments(
                config,
                oracle_cursor=cursor,
                dry_run=dry_run,
                limit=limit,
                only_object_ids=pinned,
            )
    finally:
        conn.close()


@flow(
    name="Backfill MUSIT Attachments",
    description=(
        "Backfill original images and all PDFs onto specimens already migrated "
        "into one Specify collection. Skips generated JPEGs. Downloads four "
        "originals at a time. Default dry_run."
    ),
)
def backfill_musit_attachments_flow(
    collection_code: str = "O-V",
    oracle_env: str = "PROD",
    dry_run: bool = True,
    limit: int | None = None,
    only_catalog: str | None = None,
    only_object_id: int | None = None,
) -> dict[str, Any]:
    """Backfill originals and PDFs for ``collection_code`` (for example ``O-V``)."""
    logger = get_run_logger()
    config = attachment_dataset_config(collection_code)
    logger.info(
        "backfill_musit_attachments | %s | oracle_env=%s dry_run=%s limit=%s "
        "only_catalog=%s only_object_id=%s",
        config.specify_collection_code,
        oracle_env,
        dry_run,
        limit,
        only_catalog,
        only_object_id,
    )
    setup_django()
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stats = backfill_musit_attachments_task(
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
        "attachments_created": stats.attachments_created,
        "attachments_skipped": stats.attachments_skipped,
        "attachments_failed": stats.attachments_failed,
        "report_uploaded": bool(uploaded),
    }

"""Prefect flow: relink determinations onto the NorTaxa scientific name id.

Use after the taxon resolver fix. Rewrites ``TaxonID`` and ``PreferredTaxonID``
on determinations that are already in Specify. Does not rebuild specimens.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from prefect import flow, get_run_logger, task

from flows.lib.migration_report_s3 import migration_report_s3_key
from flows.lib.migration_report_upload import upload_migration_report_json_task
from flows.lib.musit_determination_relink import RelinkStats, relink_determination_taxa
from flows.lib.oracle_connectivity import create_oracle_connection, get_oracle_config_from_env
from flows.lib.specify_setup import setup_django

REPORT_CATEGORY = "relink-determination-taxa"


def _dataset_config(collection_code: str):
    from flows.backfill_musit_attachments import attachment_dataset_config

    return attachment_dataset_config(collection_code)


def _build_report(
    *,
    config: Any,
    ts: str,
    oracle_env: str,
    dry_run: bool,
    limit: int | None,
    only_catalog: str | None,
    only_object_id: int | None,
    stats: RelinkStats,
) -> dict[str, Any]:
    return {
        "report_version": 1,
        "flow": "relink_musit_determination_taxa",
        "generated_at_utc": ts,
        "oracle_env": oracle_env,
        "dry_run": dry_run,
        "limit": limit,
        "only_catalog": only_catalog,
        "only_object_id": only_object_id,
        "dataset": {
            "oracle_schema": config.oracle_schema,
            "specify_collection_code": config.specify_collection_code,
            "specify_discipline_name": config.specify_discipline_name,
        },
        "stats": {
            "objects_seen": stats.objects_seen,
            "objects_missing": stats.objects_missing,
            "objects_unpaired": stats.objects_unpaired,
            "determinations_seen": stats.determinations_seen,
            "determinations_relinked": stats.determinations_relinked,
            "determinations_unchanged": stats.determinations_unchanged,
            "determinations_unresolved_kept": stats.determinations_unresolved_kept,
            "hybrids_cleared": stats.hybrids_cleared,
            "errors": stats.errors,
            "examples": stats.examples,
            "elapsed_s": round(stats.elapsed_s, 2),
        },
    }


@task(retries=0, retry_delay_seconds=10)
def relink_musit_determination_taxa_task(
    collection_code: str,
    oracle_env: str,
    dry_run: bool,
    limit: int | None,
    only_catalog: str | None,
    only_object_id: int | None,
) -> RelinkStats:
    """Relink one collection's determinations from Oracle scientific name ids."""
    from flows.lib.musit_catalog_lookup import resolve_musit_object_ids

    if only_catalog and only_object_id is not None:
        raise ValueError("Specify only one of only_catalog or only_object_id")

    config = _dataset_config(collection_code)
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
            return relink_determination_taxa(
                config,
                oracle_cursor=cursor,
                dry_run=dry_run,
                limit=limit,
                only_object_ids=pinned,
            )
    finally:
        conn.close()


@flow(
    name="Relink MUSIT determination taxa",
    description=(
        "Re-point existing determinations at the NorTaxa scientific name id "
        "(LATIN_NAMES.ADB_LATIN_NAME_ID). Does not rebuild specimens. "
        "Default dry_run. Set only_catalog=NHMO-ENT-257150 to check one record."
    ),
)
def relink_musit_determination_taxa_flow(
    collection_code: str = "NHMO-ENT",
    oracle_env: str = "PROD",
    dry_run: bool = True,
    limit: int | None = None,
    only_catalog: str | None = None,
    only_object_id: int | None = None,
) -> dict[str, Any]:
    """Relink determinations for ``collection_code`` (default ``NHMO-ENT``)."""
    logger = get_run_logger()
    config = _dataset_config(collection_code)
    logger.info(
        "relink_musit_determination_taxa | %s | oracle_env=%s dry_run=%s limit=%s "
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
    stats = relink_musit_determination_taxa_task(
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
        "determinations_relinked": stats.determinations_relinked,
        "determinations_unchanged": stats.determinations_unchanged,
        "determinations_unresolved_kept": stats.determinations_unresolved_kept,
        "objects_unpaired": stats.objects_unpaired,
        "examples": stats.examples,
        "report_uploaded": bool(uploaded),
    }

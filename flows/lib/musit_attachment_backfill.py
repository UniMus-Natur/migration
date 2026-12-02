"""Backfill Specify attachments for specimens already loaded from MUSIT.

One original file per photo group (the uploaded TIFF, JPEG, or raw — not the
generated web JPEGs), plus every PDF on a Beskriver link. Safe to re-run:
a mediafil id already recorded on the collection object is skipped.

Live runs download and upload four originals at a time, up to 4 GiB of spool
on the shared image PVC. Leftover spool files are removed when a run starts,
and each file is removed again after it reaches the asset server. A file that
cannot be fetched is still linked to its collection object as an attachment
with no stored file, and the ids and reason are attachment attributes. Oracle
reads and Specify writes stay on the caller thread. A dry run does not
transfer anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from flows.lib.musit_dataset_loader import MusitDatasetConfig

_PAGE = 100


@dataclass
class AttachmentBackfillStats:
    objects_seen: int = 0
    objects_missing: int = 0
    groups_seen: int = 0
    attachments_created: int = 0
    attachments_skipped: int = 0
    attachments_failed: int = 0
    errors: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0


def backfill_musit_attachments(
    config: MusitDatasetConfig,
    *,
    oracle_cursor: Any,
    dry_run: bool,
    limit: int | None = None,
    only_object_ids: list[int] | None = None,
) -> AttachmentBackfillStats:
    """Attach originals and PDFs for collection objects already in the objectmap."""
    import time

    from specifyweb.specify.models import Collectionobject

    from flows.lib.asset_server_upload import clear_media_spool
    from flows.lib.migration_oracle_objectmap import (
        count_objectmap_rows,
        ensure_objectmap_table,
        objectmap_rows_for_ids,
        page_objectmap_rows,
    )
    from flows.lib.musit_attachment_progress import BackfillProgress
    from flows.lib.musit_dataset_loader import (
        _attach_media_to_collection_object,
        _fetch_avbilder_media_groups_for_objects,
        _fetch_beskriver_media_groups_for_objects,
        _log,
        _media_group_ids_for_object,
        _resolve_museum_object_tabell_id,
        _resolve_specify_context,
    )

    stats = AttachmentBackfillStats()
    t0 = time.monotonic()
    removed = clear_media_spool()
    if removed:
        _log("info", "removed %s leftover in-transit file(s) from the media spool", removed)
    ensure_objectmap_table(dry_run=False)
    ctx = _resolve_specify_context(config)
    collection = ctx.collection
    owner = config.oracle_schema.upper()
    tabell_id = _resolve_museum_object_tabell_id(oracle_cursor, owner)
    collection_name = str(collection.collectionname)

    pinned = [int(oid) for oid in only_object_ids] if only_object_ids else None
    mapped = count_objectmap_rows(
        source_owner=owner,
        specify_collection_id=int(collection.id),
    )
    if pinned is not None:
        total_objects = len(pinned)
    elif limit is not None:
        total_objects = min(mapped, int(limit))
    else:
        total_objects = mapped
    _log(
        "info",
        "attachment backfill %s starting dry_run=%s objects=%s",
        config.specify_collection_code,
        dry_run,
        total_objects,
    )
    progress = BackfillProgress(
        collection_code=config.specify_collection_code,
        total=total_objects,
        started=t0,
    )
    after_id = 0
    seen = 0
    parallel = False
    window = None
    if not dry_run:
        from flows.lib.asset_server_upload import (
            AssetServerNotConfigured,
            warm_asset_server_urls,
        )

        try:
            warm_asset_server_urls()
        except AssetServerNotConfigured:
            parallel = False
        else:
            parallel = True
            window = _TransferSession(stats, collection_name)

    try:
        finished = False
        while not finished:
            if pinned is not None:
                if seen > 0:
                    break
                page = objectmap_rows_for_ids(
                    source_owner=owner,
                    specify_collection_id=int(collection.id),
                    object_ids=pinned,
                )
                missing = [oid for oid in pinned if oid not in {row[0] for row in page}]
                stats.objects_missing += len(missing)
                for oid in missing:
                    _remember_error(
                        stats,
                        f"object_id={oid} is not in the objectmap for {config.specify_collection_code}",
                    )
            else:
                batch = _PAGE if limit is None else min(_PAGE, max(limit - seen, 0))
                if batch <= 0:
                    break
                page = page_objectmap_rows(
                    source_owner=owner,
                    specify_collection_id=int(collection.id),
                    after_object_id=after_id,
                    limit=batch,
                )
            if not page:
                break
            if pinned is None:
                after_id = page[-1][0]

            object_ids = [oid for oid, _co_id in page]
            primary = _primary_media_groups(oracle_cursor, owner, object_ids)
            avbilder = _fetch_avbilder_media_groups_for_objects(
                oracle_cursor,
                museum_object_tabell_id=tabell_id,
                object_ids=object_ids,
            )
            beskriver = _fetch_beskriver_media_groups_for_objects(
                oracle_cursor,
                museum_object_tabell_id=tabell_id,
                object_ids=object_ids,
            )
            cos = {
                int(co.id): co
                for co in Collectionobject.objects.filter(id__in=[co_id for _oid, co_id in page])
            }

            for object_id, co_id in page:
                if limit is not None and seen >= limit:
                    finished = True
                    break
                catalog = None
                try:
                    seen += 1
                    stats.objects_seen += 1
                    co = cos.get(int(co_id))
                    if co is None:
                        stats.objects_missing += 1
                        _remember_error(
                            stats,
                            f"object_id={object_id} objectmap points at missing collectionobject {co_id}",
                        )
                        continue
                    catalog = getattr(co, "catalognumber", None)
                    groups = _media_group_ids_for_object(
                        object_id=object_id,
                        primary_group_id=primary.get(object_id),
                        avbilder_by_object=avbilder,
                        beskriver_by_object=beskriver,
                    )
                    if not groups:
                        continue
                    stats.groups_seen += len(groups)
                    withheld = getattr(co, "yesno4", None)
                    if not parallel or window is None:
                        for ordinal, mgid in enumerate(groups, start=1):
                            outcome = _attach_media_to_collection_object(
                                oracle_cursor=oracle_cursor,
                                co=co,
                                media_group_id=int(mgid),
                                collection_name=collection_name,
                                object_withheld=withheld,
                                ordinal=ordinal,
                                dry_run=dry_run,
                                stats=None,
                                source_owner=owner,
                                source_object_id=object_id,
                            )
                            stats.attachments_created += outcome["created"]
                            stats.attachments_skipped += outcome["skipped"]
                            stats.attachments_failed += outcome["failed"]
                        continue
                    window.enqueue_object(
                        oracle_cursor=oracle_cursor,
                        co=co,
                        object_id=object_id,
                        groups=groups,
                        withheld=withheld,
                        collection_code=config.specify_collection_code,
                        source_owner=owner,
                    )
                finally:
                    progress.maybe(stats, catalog=catalog)

    finally:
        try:
            if window is not None:
                window.close()
        finally:
            stats.elapsed_s = time.monotonic() - t0
            progress.maybe(stats, force=True)

    return stats


@dataclass
class _ObjectTrack:
    object_id: int
    catalog: Any
    groups: int
    collection_code: str
    source_owner: str
    pending: int
    seq_next: int = 0
    next_ordinal: int | None = None
    buffered: dict[int, tuple[Any, Any, BaseException | None]] = field(default_factory=dict)


@dataclass
class _UploadJob:
    co: Any
    media_group_id: int
    group_ordinal: int
    seq: int
    row: dict[str, Any]
    bundle: dict[str, Any]
    fname: str
    is_pdf: bool
    expected: int | None
    reserved_bytes: int
    collection_name: str
    object_withheld: Any
    table_id: int
    track: _ObjectTrack


class _TransferSession:
    """Download and upload originals concurrently; write Specify rows in order."""

    def __init__(self, stats: AttachmentBackfillStats, collection_name: str) -> None:
        from flows.lib.asset_server_upload import asset_server_collection_name
        from flows.lib.musit_attachment_window import TransferWindow

        self._stats = stats
        self._collection_name = asset_server_collection_name(
            fallback_collection_name=collection_name,
        )
        self._warned = False
        self._window = TransferWindow(_transfer_upload, self._on_result)

    def enqueue_object(
        self,
        *,
        oracle_cursor: Any,
        co: Any,
        object_id: int,
        groups: list[int],
        withheld: Any,
        collection_code: str,
        source_owner: str,
    ) -> None:
        track = _ObjectTrack(
            object_id=object_id,
            catalog=getattr(co, "catalognumber", None),
            groups=len(groups),
            collection_code=collection_code,
            source_owner=source_owner,
            pending=0,
        )
        jobs = _jobs_for_object(
            oracle_cursor=oracle_cursor,
            co=co,
            groups=groups,
            withheld=withheld,
            collection_name=self._collection_name,
            track=track,
            stats=self._stats,
        )
        track.pending = len(jobs)
        if not jobs:
            return
        for job in jobs:
            self._window.submit(job)

    def close(self) -> None:
        self._window.close()

    def _on_result(self, job: _UploadJob, result: Any, error: BaseException | None) -> None:
        track = job.track
        track.buffered[job.seq] = (job, result, error)
        while track.seq_next in track.buffered:
            done, uploaded, failure = track.buffered.pop(track.seq_next)
            self._record(done, uploaded, failure)
            track.seq_next += 1
            track.pending -= 1

    def _record(self, job: _UploadJob, uploaded: Any, error: BaseException | None) -> None:
        from flows.lib.asset_server_upload import AssetServerNotConfigured
        from flows.lib.musit_dataset_loader import _log, _next_attachment_ordinal, _save_musit_original_attachment

        if error is not None:
            self._stats.attachments_failed += 1
            if isinstance(error, AssetServerNotConfigured):
                if not self._warned:
                    _log("warning", "Asset server not configured; skipping media upload: %s", error)
                    self._warned = True
            else:
                _note_inaccessible(job, str(error))
            return
        track = job.track
        if track.next_ordinal is None:
            track.next_ordinal = max(_next_attachment_ordinal(job.co), job.group_ordinal)
        else:
            track.next_ordinal = max(track.next_ordinal, job.group_ordinal)
        _save_musit_original_attachment(
            co=job.co,
            bundle=job.bundle,
            row=job.row,
            fname=job.fname,
            uploaded=uploaded,
            media_group_id=job.media_group_id,
            object_withheld=job.object_withheld,
            table_id=job.table_id,
            ordinal=track.next_ordinal,
        )
        track.next_ordinal += 1
        self._stats.attachments_created += 1
        _forget_inaccessible(job)


def _transfer_upload(job: _UploadJob) -> dict[str, Any]:
    from flows.lib.asset_server_upload import (
        migrate_unimus_original_to_asset_server,
        migrate_unimus_pdf_to_asset_server,
    )

    if job.is_pdf:
        return migrate_unimus_pdf_to_asset_server(
            media_group_id=job.media_group_id,
            orig_filename=job.fname,
            collection_name=job.collection_name,
            expected_size=job.expected,
        )
    return migrate_unimus_original_to_asset_server(
        media_group_id=job.media_group_id,
        orig_filename=job.fname,
        mime_type="",
        collection_name=job.collection_name,
        expected_size=job.expected,
        download_by_filename=False,
    )


def _jobs_for_object(
    *,
    oracle_cursor: Any,
    co: Any,
    groups: list[int],
    withheld: Any,
    collection_name: str,
    track: _ObjectTrack,
    stats: AttachmentBackfillStats,
) -> list[_UploadJob]:
    from flows.lib.musit_attachment_window import reservation_bytes
    from flows.lib.musit_dataset_loader import (
        _existing_mediafil_ids,
        _fetch_musit_media_bundle,
        _positive_file_size,
    )
    from flows.lib.musit_media_select import is_pdf_media, original_filename, select_original_files

    existing = _existing_mediafil_ids(co)
    table_id = int(getattr(getattr(co, "specify_model", None), "tableId", 1) or 1)
    jobs: list[_UploadJob] = []
    for group_ordinal, media_group_id in enumerate(groups, start=1):
        bundle = _fetch_musit_media_bundle(oracle_cursor, int(media_group_id))
        group = bundle.get("group") or {}
        for row in select_original_files(bundle.get("files") or []):
            mediafil_id = row.get("mediafil_id")
            if mediafil_id is not None and int(mediafil_id) in existing:
                stats.attachments_skipped += 1
                continue
            fname = original_filename(row, group)
            pdf = is_pdf_media(row, fname)
            if pdf and not fname:
                stats.attachments_failed += 1
                _note_inaccessible_parts(
                    co=co,
                    track=track,
                    media_group_id=int(media_group_id),
                    mediafil_id=mediafil_id,
                    filename=None,
                    fil_storrelse=_positive_file_size(row.get("fil_storrelse")),
                    media_kind="pdf",
                    reason="PDF has no FILMNR_NEGATIVNR",
                )
                continue
            if mediafil_id is not None:
                existing.add(int(mediafil_id))
            expected = _positive_file_size(row.get("fil_storrelse"))
            stored_fname = fname or f"mediagruppe_{int(media_group_id)}"
            jobs.append(
                _UploadJob(
                    co=co,
                    media_group_id=int(media_group_id),
                    group_ordinal=group_ordinal,
                    seq=len(jobs),
                    row=row,
                    bundle=bundle,
                    fname=stored_fname,
                    is_pdf=pdf,
                    expected=expected,
                    reserved_bytes=reservation_bytes(expected),
                    collection_name=collection_name,
                    object_withheld=withheld,
                    table_id=table_id,
                    track=track,
                )
            )
    return jobs


def _primary_media_groups(
    oracle_cursor: Any,
    oracle_schema: str,
    object_ids: list[int],
) -> dict[int, int | None]:
    if not object_ids:
        return {}
    schema = oracle_schema.upper()
    out: dict[int, int | None] = {}
    chunk = 200
    for start in range(0, len(object_ids), chunk):
        part = object_ids[start : start + chunk]
        placeholders = ", ".join(f":oid{i}" for i in range(len(part)))
        binds = {f"oid{i}": int(oid) for i, oid in enumerate(part)}
        oracle_cursor.execute(
            f"""
            SELECT object_id, mediagruppe_enhets_id
              FROM {schema}.museum_object
             WHERE object_id IN ({placeholders})
            """,
            binds,
        )
        for object_id, group_id in oracle_cursor.fetchall():
            out[int(object_id)] = None if group_id is None else int(group_id)
    return out


def _note_inaccessible(job: _UploadJob, reason: str) -> None:
    _note_inaccessible_parts(
        co=job.co,
        track=job.track,
        media_group_id=job.media_group_id,
        mediafil_id=job.row.get("mediafil_id"),
        filename=job.fname,
        fil_storrelse=job.expected,
        media_kind="pdf" if job.is_pdf else "image",
        reason=reason,
    )


def _note_inaccessible_parts(
    *,
    co: Any,
    track: _ObjectTrack,
    media_group_id: int,
    mediafil_id: Any,
    filename: str | None,
    fil_storrelse: int | None,
    media_kind: str,
    reason: str,
) -> None:
    from flows.lib.musit_attachment_gap import remember_inaccessible_file
    from flows.lib.musit_dataset_loader import _log

    remember_inaccessible_file(
        co=co,
        source_owner=track.source_owner,
        source_object_id=track.object_id,
        media_group_id=media_group_id,
        mediafil_id=mediafil_id,
        filename=filename,
        fil_storrelse=fil_storrelse,
        media_kind=media_kind,
        reason=reason,
    )
    _log(
        "warning",
        "inaccessible file specify_co_id=%s catalog=%s object_id=%s "
        "media_group_id=%s mediafil_id=%s file=%s: %s",
        co.id,
        track.catalog,
        track.object_id,
        media_group_id,
        mediafil_id,
        filename,
        reason,
    )


def _forget_inaccessible(job: _UploadJob) -> None:
    from flows.lib.musit_attachment_gap import forget_inaccessible_file

    forget_inaccessible_file(
        co=job.co,
        media_group_id=job.media_group_id,
        mediafil_id=job.row.get("mediafil_id"),
    )


def _remember_error(stats: AttachmentBackfillStats, message: str) -> None:
    if len(stats.errors) < 200:
        stats.errors.append(message)

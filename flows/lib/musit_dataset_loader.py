"""Reusable MUSIT specimen loader: Oracle → Specify 7 Django ORM.

This module is the single place that knows how to translate one Oracle MUSIT
``MUSEUM_OBJECT`` row (plus its connected event/place/taxon/agent rows) into the
Specify 7 record chain:

    CollectingEvent → CollectionObject → Determination(s)
                        ↑
                    Locality  (created on-the-fly via migration_oracle_placemap)
                        ↑
                    Geography (resolved by GUID; created on-the-fly under Earth using Specify ``Tree`` APIs)

Every future collection migration creates a ``MusitDatasetConfig`` and calls
``load_musit_dataset``; it does not need to know anything about Oracle SQL or
Specify model internals.

Design constraints
------------------
* All Specify writes use the **Django ORM** (``specifyweb.specify.models``).
* Bridge-table rows (objectmap, placemap) use raw SQL on ``django.db.connection``.
* Never creates or modifies ``Agent`` or ``Taxon``.
* ``ReferenceWork`` rows are created for MUSIT type-info publications (GUID =
  ``urn:oracle:musit:document:{id}``); specimen/taxon literature is archived on
  ``CollectionObject.text3`` and promoted to ``ocr`` / ``embargoreason``.
* Typification metadata (type status, designators, year, note) is stored on
  ``CollectionObject`` (``restrictions``, ``agent1``, ``inventorizedby``, ``integer2``,
  ``reservedtext3``).
* MUSIT ``OBJECT_ATTRIBUTES.REG_USER`` → ``CollectionObject.cataloger`` (SpecifyUser /
  Agent from ``migrate_users``), with ``REG_DATE`` → ``catalogedDate``.
* MUSIT ``OBJECT_ATTRIBUTES.UUID`` → ``CollectionObject.reservedText`` (labelled
  UUID in forms). Not ``uniqueIdentifier`` — many O-V objects share the same UUID.
* Notes stay in their own fields: object notes → ``CollectionObject.remarks`` (Adm
  note); collecting-event notes → ``CollectingEvent.remarks`` (Collectors note);
  classification-event notes → ``Determination.remarks``. A redundant copy of those
  notes, the full Adm tab, and any determiner name that did not become a Determiner
  row is on ``CollectionObject.text3``. ``text8`` holds only admin facts that have
  no field (correction user/date, approver, MUSIT last editor).
* Each specimen is wrapped in ``transaction.atomic`` so partial failures roll back
  cleanly without leaving orphan records.
* Idempotent / resumable: before each object is migrated, the loader checks
  ``migration_oracle_objectmap`` (and the deterministic CollectionObject GUID) and
  skips objects already present so OOM/cancel can resume without OFFSET tricks.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timezone
from typing import Any

from django.db import close_old_connections, transaction

from flows.lib.musit_cataloger import (
    load_cataloger_agent_cache as _load_cataloger_agent_cache,
    resolve_cataloger_agent as _resolve_cataloger_agent,
)
from flows.lib.musit_field_number_map import (
    coerce_musit_identifier_num,
    legnr_by_actor,
)
from flows.lib.musit_catalog_lookup import resolve_musit_object_ids
from flows.lib.musit_determination_remarks import (
    determination_agent_archive as _determination_agent_archive,
    determination_remarks as _determination_remarks,
)
from flows.lib.musit_record_archive import (
    admin_archive as _admin_archive,
    admin_summary as _admin_summary,
    note_archive as _note_archive,
)
from flows.lib.musit_determiner_actors import (
    EventPersonRole,
    classification_determiner_roles_for_det_key as _classification_determiner_roles_for_det_key,
    determination_dedupe_key as _determination_dedupe_key,
    fetch_actor_display_names as _fetch_actor_display_names,
    fetch_collector_roles as _fetch_collector_roles,
    ordernumbers_for_roles as _ordernumbers_for_roles,
)
from flows.lib.musit_hybrid import (
    classification_hybrid_archives as _classification_hybrid_archives,
    entered_taxon_name_for_determination as _entered_taxon_name_for_determination,
    hybrid_archive_for_det_key as _hybrid_archive_for_det_key,
    hybrid_parents_display as _hybrid_parents_display,
)
from flows.lib.musit_sensu_addendum import (
    classification_sensu_outliers,
    resolve_sensu_addendum,
)
from flows.lib.musit_literature import (
    attach_type_publications_to_collection_object as _attach_type_publications,
    fetch_literature_for_objects as _fetch_literature_for_objects,
    literature_archive_payload as _literature_archive_payload,
)
from flows.lib.musit_typification import (
    apply_typification_co_field_updates as _apply_typification_co_field_updates,
    build_typification_co_field_updates as _build_typification_co_field_updates,
    fetch_typification_meta_for_objects as _fetch_typification_meta_for_objects,
)
from flows.lib.musit_taxon_match import (
    binomial_prefix_from_valid_classterm as _binomial_prefix_from_valid_classterm,
    scientific_name_serials as _scientific_name_serials,
    taxon_matches_valid_classterm as _taxon_matches_valid_classterm,
)

logger = logging.getLogger(__name__)

# How often to emit a progress line (number of new objects written).
_PROGRESS_EVERY = 10
# Always log the first N newly written objects so media-heavy stretches are visible.
_PROGRESS_ALWAYS_FIRST_N = 25

# Cap error strings saved in stats to avoid huge memory / report blobs.
_MAX_ERRORS = 200

# Oracle IN-list batch size for SPECIMEN_SQL.
_SPECIMEN_BATCH = 500


# ---------------------------------------------------------------------------
# Configuration dataclass (one per collection / dataset)
# ---------------------------------------------------------------------------


@dataclass
class MusitDatasetConfig:
    """All collection-specific knobs in one place.

    Create one of these per dataset and pass it to ``load_musit_dataset``.
    """

    oracle_schema: str           # e.g. "MUSIT_BOTANIKK_FELLES"
    institutioncode: str         # e.g. "O"
    collectioncode: str          # e.g. "V"
    specify_collection_code: str # e.g. "O-V"
    specify_discipline_name: str # e.g. "Karplanter Moser"
    dataset_label: str           # e.g. "oslo-vascular-v1" (written into JSON payload)
    # Optional catalog-number series on ``MUSEUM_OBJECT.IDENTIFIER_NUM``.
    # ``identifier_num_below`` keeps NULL numbers (unnumbered stubs).
    # ``identifier_num_at_least`` requires a number at or above the bound.
    identifier_num_at_least: int | None = None
    identifier_num_below: int | None = None
    # Entomology (and similar) schemas have no ``V_OBJECT_ATTRIBUTES``
    # institution/collection codes. When set, page ``MUSEUM_OBJECT`` rows whose
    # parent is this zoological-collection node (``museum_object_type`` Object).
    parent_object_id: int | None = None


# ---------------------------------------------------------------------------
# Stats dataclass
# ---------------------------------------------------------------------------


@dataclass
class DatasetLoadStats:
    co_created: int = 0
    co_skipped: int = 0         # already in objectmap → idempotent skip
    ce_created: int = 0
    locality_created: int = 0
    locality_reused: int = 0    # found in placemap
    geography_created: int = 0
    determination_created: int = 0
    hybrid_determination: int = 0  # hybrid formula → taxon left unset
    taxon_matched: int = 0
    taxon_fallback_matched: int = 0
    taxon_unresolved: int = 0
    agent_matched: int = 0
    agent_unresolved: int = 0
    attachments_created: int = 0
    attachments_failed: int = 0
    referencework_created: int = 0
    collectionobject_citation_created: int = 0
    literature_archived: int = 0
    errors: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0
    estimate_total_s: float | None = None


# ---------------------------------------------------------------------------
# Oracle SQL
# ---------------------------------------------------------------------------

# Phase 2 — one query per page: full multi-join envelope.
# Rows are grouped in Python by object_id.  Because of the LEFT JOINs a single
# object may appear on multiple rows (multiple determinations or actors).
_SPECIMEN_SQL = """
    SELECT
      voa.object_id,
      oa.uuid,
      mo.identifier_string,
      mo.long_name,
      mo.identifier_num,
      mo.parent_object_id,
      mo.mediagruppe_enhets_id,
      oa.is_reg,
      oa.is_approved,
      oa.is_corrected,
      {object_withheld_expr},
      {object_state_expr},
      oa.reg_user,
      oa.korr_user,
      oa.approve_user,
      oa.reg_date,
      oa.approved_date,
      oa.korr_date,
      oa.last_modified,
      oa.last_modified_by,
      oa.dataset,
      oa.project_name,
      oa.same_sheet_as,
      oa.dublettes,
      oa.analysis_request,
      oa.number_of_sheets,
      {ex_herb_expr}{extra_select},
      oa.voucher,
      oa.artsobs_nr,
      mon.object_notes,
      en.event_notes,
      (SELECT t.typeterm
         FROM {schema}.event_museum_object emo2
         JOIN {schema}.typification_event tye
           ON tye.event_id = emo2.event_id
         JOIN {schema}.types t
           ON t.type_id = tye.typification_type_id
        WHERE emo2.object_id = voa.object_id
          AND tye.typification_type_id IS NOT NULL
        ORDER BY emo2.sequence_number DESC NULLS LAST, emo2.event_id DESC
        FETCH FIRST 1 ROW ONLY
      ) AS type_status,
      emo.sequence_number,
      emo.prev_event_for_objekt,
      ev.event_type,
      ev.eventname,
      ce.event_id,
      {collectiontype_expr},
      ce.legname_orig,
      ce.agg_personnames,
      ts.from_date,
      ts.to_date,
      ts.time_as_text,
      ts.uncertain         AS date_uncertain,
      por.place_id,
      lp.locality          AS locality_text,
      kp.coordinate_string,
      kp.latitude_l,
      kp.longitude_l,
      kp.datum,
      cte.classification_type_id,
      cte.event_id         AS class_event_id,
      cts.from_date        AS class_from_date,
      cts.to_date          AS class_to_date,
      cts.time_as_text     AS class_time_as_text,
      cts.uncertain        AS class_date_uncertain,
      ct.class_term_id,
      ct.classterm,
      ct.entered_classterm,
      ct.valid_classterm,
      ct.infraspes_name,
      ct.sensu_term,
      tcat.tax_cath_name   AS infraspes_rank_name,
      tcat.tax_cath_abbrev AS infraspes_rank_abbrev,
      ctl.precision_code,
      ctl.relation_type,
      ln.latin_name_id,
      ln.latin_name,
      ln.full_name,
      ln.full_name_author,
      ln.parent_latin_name_id,
      ln.nhm_taxon_id,
      {adb_latin_name_expr},
      -- Concept id (TAXON.ADB_TAXON_ID). The scientific name id is ADB_LATIN_NAME_ID.
      {adb_taxon_expr},
      ln.tax_cath_id,
      ln.is_valid          AS taxon_is_valid,
      {actor_id_expr},
      {role_id_expr},
      cte.detname_orig,
      cte.agg_personnames  AS det_agg_personnames
    FROM {object_from}
    {extra_join}
    JOIN {schema}.object_attributes oa
      ON oa.object_id = voa.object_id
    JOIN {schema}.museum_object mo
      ON mo.object_id = voa.object_id
    LEFT JOIN (
      SELECT mon_in.object_id, LISTAGG(n_in.note_text, '; ') WITHIN GROUP (ORDER BY mon_in.museum_object_note_id) AS object_notes
        FROM {schema}.museum_object_note mon_in
        JOIN {schema}.note n_in ON n_in.note_id = mon_in.note_id
       GROUP BY mon_in.object_id
    ) mon ON mon.object_id = voa.object_id
    LEFT JOIN {schema}.event_museum_object emo
      ON emo.object_id = voa.object_id
    LEFT JOIN {schema}.event ev
      ON ev.event_id = emo.event_id
    LEFT JOIN {schema}.collecting_event ce
      ON ce.event_id = emo.event_id
    LEFT JOIN (
      SELECT en_in.event_id, LISTAGG(n_in.note_text, '; ') WITHIN GROUP (ORDER BY en_in.event_note_id) AS event_notes
        FROM {schema}.event_note en_in
        JOIN {schema}.note n_in ON n_in.note_id = en_in.note_id
       GROUP BY en_in.event_id
    ) en ON en.event_id = emo.event_id
    LEFT JOIN {schema}.timespan ts
      ON ts.timespan_id = ev.timespan_id
    LEFT JOIN {schema}.place_event_role por
      ON por.event_id = ce.event_id
    LEFT JOIN {schema}.place_locality_place plp
      ON plp.place_id = por.place_id
    LEFT JOIN (
      SELECT locality_place_id, locality
        FROM {schema}.locality_place
       WHERE locality_place_id IN (
         SELECT MIN(locality_place_id)
           FROM {schema}.locality_place
          GROUP BY locality_place_id
       )
    ) lp ON lp.locality_place_id = plp.locality_place_id
    LEFT JOIN {schema}.koordinate_place_place kpp
      ON kpp.place_id = por.place_id
    LEFT JOIN {schema}.koordinate_place kp
      ON kp.koordinate_place_id = kpp.koordinate_place_id
    LEFT JOIN {schema}.classification_event cte
      ON cte.event_id = emo.event_id
    LEFT JOIN {schema}.event cev
      ON cev.event_id = cte.event_id
    LEFT JOIN {schema}.timespan cts
      ON cts.timespan_id = cev.timespan_id
    LEFT JOIN {schema}.classification_term ct
      ON ct.class_term_id = cte.class_term_id
    LEFT JOIN {schema}.taxon_cathegory tcat
      ON tcat.tax_cath_id = ct.infraspes_rank
    LEFT JOIN {schema}.classterm_latin_name ctl
      ON ctl.classterm_id = ct.class_term_id
    LEFT JOIN {schema}.latin_names ln
      ON ln.latin_name_id = ctl.latin_name_id
    {latinname_adb_join}
    LEFT JOIN {schema}.taxon txv
      ON txv.valid_latin_name_id = ln.latin_name_id
    {classification_taxon_join}
    {event_role_actor_join}
    WHERE voa.object_id IN ({placeholders})
    ORDER BY voa.object_id, emo.sequence_number NULLS LAST
"""


# ---------------------------------------------------------------------------
# Logging helper (prefer Prefect run logger)
# ---------------------------------------------------------------------------


def _log(level: str, msg: str, *args: Any) -> None:
    try:
        from prefect import get_run_logger
        getattr(get_run_logger(), level)(msg, *args)
    except Exception:
        getattr(logger, level)(msg, *args)


def _format_duration(seconds: float) -> str:
    if seconds != seconds or seconds < 0:
        return "?"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60}s"
    return f"{s // 3600}h{(s % 3600) // 60}m"


# ---------------------------------------------------------------------------
# Specify lookup helpers
# ---------------------------------------------------------------------------


def _resolve_taxon(
    adb_taxon_id: Any,
    adb_latin_name_id: Any,
    nhm_taxon_id: Any,
    latin_name: str | None,
    taxontreedef_id: int,
) -> Any:
    """Look up an existing Specify ``Taxon`` by NorTaxa scientific name id.

    The serial is ``LATIN_NAMES.ADB_LATIN_NAME_ID``. ``TAXON.ADB_TAXON_ID`` is
    the concept id and is not queried here.
    """
    from specifyweb.specify.models import Taxon

    taxon_fields = ("id", "name", "author", "source", "fullname", "taxonomicserialnumber")
    for serial in _scientific_name_serials(adb_latin_name_id, adb_taxon_id):
        t = (
            Taxon.objects.filter(
                taxonomicserialnumber=serial,
                definition_id=taxontreedef_id,
            )
            .only(*taxon_fields)
            .first()
        )
        if t is not None:
            return t

    return None


def _find_taxon_by_valid_classterm(
    *,
    taxontreedef_id: int,
    valid_classterm: str | None,
) -> tuple[Any, list[dict[str, Any]]]:
    """Fallback match on ``valid_classterm`` against Specify ``Taxon`` rows.

    NorTaxa-managed trees store rank-local epithets in ``Taxon.name`` and binomials
    in ``fullname`` (via ``set_fullnames``), so both fields are searched.

    1. Case-insensitive exact match on ``Taxon.name`` or ``Taxon.fullname``.
    2. When the probe looks like a name with authorship, match the leading binomial
       against ``name`` or ``fullname`` and require ``_taxon_matches_valid_classterm``.
    """
    from django.db.models import Q

    from specifyweb.specify.models import Taxon

    probe = " ".join((valid_classterm or "").strip().split())
    if not probe:
        return None, []

    taxon_fields = ("id", "name", "author", "source", "fullname")

    def _row_dict(taxon: Any, *, match_mode: str) -> dict[str, Any]:
        return {
            "id": int(taxon.id),
            "name": taxon.name,
            "author": getattr(taxon, "author", None),
            "source": getattr(taxon, "source", None),
            "fullname": getattr(taxon, "fullname", None),
            "probe": probe,
            "match_mode": match_mode,
        }

    def _single_or_none(
        matches: list[Any],
        *,
        match_mode: str,
    ) -> tuple[Any, list[dict[str, Any]]]:
        rows = [_row_dict(t, match_mode=match_mode) for t in matches]
        if len(matches) == 1:
            return matches[0], rows
        return None, rows

    def _query_field(field: str, value: str) -> list[Any]:
        return list(
            Taxon.objects.filter(
                definition_id=taxontreedef_id,
                **{f"{field}__iexact": value},
            ).only(*taxon_fields)
        )

    def _try_exact(*, match_mode: str) -> tuple[Any, list[dict[str, Any]]] | None:
        by_name = _query_field("name", probe)
        if len(by_name) == 1:
            return by_name[0], [_row_dict(by_name[0], match_mode=f"{match_mode}:name")]
        by_fullname = _query_field("fullname", probe)
        if len(by_fullname) == 1:
            return by_fullname[0], [_row_dict(by_fullname[0], match_mode=f"{match_mode}:fullname")]
        combined = list(
            Taxon.objects.filter(
                definition_id=taxontreedef_id,
            )
            .filter(Q(name__iexact=probe) | Q(fullname__iexact=probe))
            .only(*taxon_fields)
        )
        guarded = [t for t in combined if _taxon_matches_valid_classterm(t, valid_classterm)]
        found, rows = _single_or_none(guarded, match_mode=f"{match_mode}+guardrail")
        if found is not None or guarded:
            return found, rows
        if combined:
            return None, [_row_dict(t, match_mode=match_mode) for t in combined]
        return None

    exact_hit = _try_exact(match_mode="exact_iexact")
    if exact_hit is not None:
        return exact_hit

    binomial = _binomial_prefix_from_valid_classterm(probe)
    if binomial:
        binomial_hits = list(
            Taxon.objects.filter(
                definition_id=taxontreedef_id,
            )
            .filter(Q(name__iexact=binomial) | Q(fullname__iexact=binomial))
            .only(*taxon_fields)
        )
        guarded = [t for t in binomial_hits if _taxon_matches_valid_classterm(t, valid_classterm)]
        found, rows = _single_or_none(guarded, match_mode="binomial+guardrail")
        if found is not None:
            return found, rows
        if guarded or binomial_hits:
            return None, rows

    return None, []


def _fetch_latin_name_lineage(
    *,
    oracle_cursor: Any,
    owner: str,
    latin_name_id: int,
    lineage_cache: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return Latin-name lineage from root to leaf for one ``LATIN_NAME_ID``."""
    o = owner.upper()
    lineage_leaf_to_root: list[dict[str, Any]] = []
    current = int(latin_name_id)
    seen: set[int] = set()

    while current not in seen:
        seen.add(current)
        row = lineage_cache.get(current)
        if row is None:
            if o == "MUSIT_ZOOLOGI_ENTOMOLOGI":
                adb_latin_expr = "ln.adb_latin_name_id AS adb_latin_name_id"
                latinname_adb_join = ""
            else:
                adb_latin_expr = (
                    "COALESCE(ln.adb_latin_name_id, labd.adb_latin_name) AS adb_latin_name_id"
                )
                latinname_adb_join = (
                    f"LEFT JOIN {o}.latinname_adb labd\n"
                    "                  ON labd.latin_name_id = ln.latin_name_id"
                )
            oracle_cursor.execute(
                f"""
                SELECT
                  ln.latin_name_id,
                  ln.parent_latin_name_id,
                  ln.latin_name,
                  ln.full_name,
                  ln.full_name_author,
                  ln.nhm_taxon_id,
                  {adb_latin_expr},
                  tx.adb_taxon_id,
                  tc.tax_cath_code,
                  tc.tax_cath_name
                FROM {o}.latin_names ln
                {latinname_adb_join}
                LEFT JOIN {o}.taxon tx
                  ON tx.valid_latin_name_id = ln.latin_name_id
                LEFT JOIN {o}.taxon_cathegory tc
                  ON tc.tax_cath_id = ln.tax_cath_id
                WHERE ln.latin_name_id = :lnid
                """,
                {"lnid": current},
            )
            rec = oracle_cursor.fetchone()
            if not rec:
                break
            row = {
                "latin_name_id": rec[0],
                "parent_latin_name_id": rec[1],
                "latin_name": rec[2],
                "full_name": rec[3],
                "full_name_author": rec[4],
                "nhm_taxon_id": rec[5],
                "adb_latin_name_id": rec[6],
                "adb_taxon_id": rec[7],
                "tax_cath_code": rec[8],
                "tax_cath_name": rec[9],
            }
            lineage_cache[current] = row
        lineage_leaf_to_root.append(row)
        parent = row.get("parent_latin_name_id")
        if parent is None:
            break
        try:
            current = int(parent)
        except (TypeError, ValueError):
            break

    return list(reversed(lineage_leaf_to_root))


def _pick_taxon_rank_item(
    *,
    taxontreedef_id: int,
    parent_rankid: int,
    tax_cath_code: str | None,
    tax_cath_name: str | None,
    rank_item_cache: dict[int, dict[str, Any]],
) -> Any:
    from specifyweb.specify.models import Taxontreedefitem

    if taxontreedef_id not in rank_item_cache:
        rank_item_cache[taxontreedef_id] = {
            "ordered": list(Taxontreedefitem.objects.filter(treedef_id=taxontreedef_id).order_by("rankid")),
            "by_name": {},
        }
        by_name: dict[str, Any] = {}
        for it in rank_item_cache[taxontreedef_id]["ordered"]:
            nm = (it.name or "").strip().lower()
            if nm and nm not in by_name:
                by_name[nm] = it
        rank_item_cache[taxontreedef_id]["by_name"] = by_name

    by_name = rank_item_cache[taxontreedef_id]["by_name"]
    ordered = rank_item_cache[taxontreedef_id]["ordered"]

    raw = f"{tax_cath_code or ''} {tax_cath_name or ''}".strip().lower()
    aliases = {
        "art": "species",
        "species": "species",
        "subspecies": "subspecies",
        "underart": "subspecies",
        "varietas": "variety",
        "variety": "variety",
        "genus": "genus",
        "slekt": "genus",
        "familie": "family",
        "family": "family",
        "orden": "order",
        "order": "order",
        "klasse": "class",
        "class": "class",
        "fylum": "phylum",
        "phylum": "phylum",
        "rike": "kingdom",
        "kingdom": "kingdom",
    }
    logical = aliases.get(raw) or aliases.get((tax_cath_code or "").strip().lower()) or aliases.get((tax_cath_name or "").strip().lower())

    if logical and logical in by_name and int(by_name[logical].rankid) > parent_rankid:
        return by_name[logical]

    # Unknown/empty MUSIT rank: prefer Species when legal; otherwise pick the deepest legal rank.
    species_item = by_name.get("species")
    if species_item is not None and int(species_item.rankid) > parent_rankid:
        return species_item
    candidates = [it for it in ordered if int(it.rankid) > parent_rankid]
    return candidates[-1] if candidates else None


def _resolve_or_create_taxon(
    *,
    oracle_cursor: Any,
    owner: str,
    latin_name_id: Any,
    adb_taxon_id: Any,
    adb_latin_name_id: Any,
    nhm_taxon_id: Any,
    latin_name: str | None,
    valid_classterm: str | None,
    full_name: str | None,
    full_name_author: str | None,
    taxontreedef_id: int,
    lineage_cache: dict[int, dict[str, Any]],
    rank_item_cache: dict[int, dict[str, Any]],
    object_id: int,
    catalog_number: str | None,
) -> tuple[Any, list[dict[str, Any]]]:
    """Resolve taxon by NorTaxa id first, then conservative fallback on name.

    No automatic taxon creation in this path.
    """
    created_nodes: list[dict[str, Any]] = []

    existing = _resolve_taxon(
        adb_taxon_id=adb_taxon_id,
        adb_latin_name_id=adb_latin_name_id,
        nhm_taxon_id=nhm_taxon_id,
        latin_name=latin_name,
        taxontreedef_id=taxontreedef_id,
    )
    rejected_id_match: dict[str, Any] | None = None
    if existing is not None:
        # Scientific name id is authoritative when it agrees with the determination
        # text. A contradictory hit (concept-id collision, or a stale id) falls
        # through to the name match instead of being kept.
        if _taxon_matches_valid_classterm(existing, valid_classterm):
            return existing, created_nodes
        _log(
            "debug",
            "object_id=%s catalog=%s rejected scientific-name id match taxon_id=%s fullname=%r valid_classterm=%r",
            object_id,
            catalog_number,
            existing.id,
            getattr(existing, "fullname", None),
            valid_classterm,
        )
        rejected_id_match = {
            "mismatch_reason": "id_match_conflicts_with_valid_classterm",
            "resolved_taxon_id": int(existing.id),
            "resolved_taxon_name": getattr(existing, "name", None),
            "resolved_taxon_fullname": getattr(existing, "fullname", None),
            "valid_classterm": valid_classterm,
            "object_id": object_id,
            "catalog": catalog_number,
        }

    fallback, candidate_scores = _find_taxon_by_valid_classterm(
        taxontreedef_id=taxontreedef_id,
        valid_classterm=valid_classterm,
    )
    if fallback is not None:
        return fallback, created_nodes

    # carry candidate debug info for unresolved logging
    unresolved = {
        "fallback_probe": " ".join((valid_classterm or "").strip().split()),
        "fallback_candidates": candidate_scores[:10],
        "object_id": object_id,
        "catalog": catalog_number,
        "latin_name_id": latin_name_id,
        "adb_taxon_id": adb_taxon_id,
        "adb_latin_name_id": adb_latin_name_id,
        "nhm_taxon_id": nhm_taxon_id,
    }
    if rejected_id_match is not None:
        unresolved["rejected_id_match"] = rejected_id_match
    created_nodes.append(unresolved)
    return None, created_nodes


def _resolve_agent(
    schema: str,
    actor_id: Any,
    agent_cache: dict[int, int] | None = None,
) -> Any:
    """Look up an existing Specify ``Agent`` by remarks marker; never creates one.

    Prefer ``agent_cache`` (built once per dataset run) — ``remarks__startswith`` is an
    unindexed full table scan on ~250k Agent rows and dominates specimen throughput.
    """
    if actor_id is None:
        return None
    aid = int(actor_id)
    from specifyweb.specify.models import Agent

    if agent_cache is not None:
        pk = agent_cache.get(aid)
        if pk is None:
            return None
        # PK-only stub is enough for ForeignKey assignment (avoids re-query).
        return Agent(id=int(pk))

    sch = str(schema).strip().upper()
    marker = f"MUSIT-migration: ACTOR; schema={sch}; ACTOR_ID={aid}"
    return Agent.objects.filter(remarks__startswith=marker).first()


_AGENT_REMARKS_ACTOR_RE = re.compile(
    r"MUSIT-migration:\s*ACTOR;\s*schema=(?P<schema>[^;]+);\s*ACTOR_ID=(?P<actor_id>\d+)",
    re.IGNORECASE,
)


def _load_musit_agent_cache(schema: str) -> dict[int, int]:
    """Load ``{actor_id: agent_pk}`` for one Oracle schema (one scan of Agent.remarks)."""
    from specifyweb.specify.models import Agent

    sch = str(schema).strip().upper()
    prefix = f"MUSIT-migration: ACTOR; schema={sch}; ACTOR_ID="
    cache: dict[int, int] = {}
    qs = Agent.objects.filter(remarks__startswith=prefix).values_list("id", "remarks")
    for agent_pk, remarks in qs.iterator(chunk_size=5000):
        m = _AGENT_REMARKS_ACTOR_RE.match(remarks or "")
        if not m:
            continue
        if m.group("schema").strip().upper() != sch:
            continue
        cache[int(m.group("actor_id"))] = int(agent_pk)
    return cache


def _oracle_row_is_nominal_world_shell(r: dict[str, Any]) -> bool:
    """True when this hierarchical row is MUSIT's synthetic global shell (WORLD / Verden / …).

    Those nodes must not become a separate ``Geography`` under Earth (they would pick the
    Continent rank when ``TYPES`` is NULL).  Alias the Oracle HIERARCH_PLACE_ID to Earth instead.
    """
    from flows.lib.oracle_geography_admin import oracle_row_is_world_or_planet_shell

    return oracle_row_is_world_or_planet_shell(r.get("name"), r.get("type_name"))


def _fetch_hierarchical_chain_rows_for_place(
    oracle_cursor: Any,
    owner: str,
    place_id: int,
) -> list[dict[str, Any]]:
    """Return hierarchical rows for a PLACE_ID, including ancestors up to root."""
    from flows.lib.oracle_geography_admin import fetch_hierarchical_chain_rows_for_place

    return fetch_hierarchical_chain_rows_for_place(oracle_cursor, owner, place_id)


def _fix_geography_root_nodenumber_if_needed(earth: Any) -> None:
    """Specify ``Tree.adding_node`` requires ``parent.nodenumber``; roots created outside the
    workbench often have ``nodenumber`` / ``highestchildnodenumber`` NULL until the tree is
    initialized.  Without this, ``children.create`` raises ``AttributeError`` inside tree code.
    """
    from specifyweb.specify.models import Geography

    earth.refresh_from_db()
    if earth.nodenumber is not None and earth.highestchildnodenumber is not None:
        return
    nchild = Geography.objects.filter(parent_id=earth.id).count()
    if nchild > 0:
        raise RuntimeError(
            f"Geography root id={earth.id} has NULL node numbers but already has {nchild} child rows; "
            "repair the geography tree in Specify (or renumber) before migrating."
        )
    Geography.objects.filter(pk=earth.id).update(nodenumber=1, highestchildnodenumber=1)


def _ensure_earth_root_for_treedef(*, treedef_id: int, dry_run: bool) -> Any:
    """Ensure an Earth root exists for this GeographyTreeDef."""
    from specifyweb.specify.models import Geography

    from flows.lib.oracle_geography_load import _treedef_items_ordered_by_rank

    earth = Geography.objects.filter(definition_id=treedef_id, parent_id__isnull=True).order_by("id").first()
    if earth is not None:
        if not dry_run:
            _fix_geography_root_nodenumber_if_needed(earth)
            stale_root = (getattr(earth, "fullname", None) or "").strip()
            if stale_root in {"Planet", "World"}:
                Geography.objects.filter(pk=earth.id).update(fullname=None)
                earth.refresh_from_db()
        return earth
    if dry_run:
        return None

    ordered_items = _treedef_items_ordered_by_rank(treedef_id)
    if not ordered_items:
        return None
    root_item = ordered_items[0]
    with transaction.atomic():
        g = Geography.objects.create(
            name="Earth",
            fullname=None,
            definition_id=treedef_id,
            definitionitem=root_item,
            parent=None,
            rankid=root_item.rankid,
            isaccepted=True,
            iscurrent=True,
            guid=None,
        )
    _fix_geography_root_nodenumber_if_needed(g)
    return g


def _ensure_geography_for_place(
    *,
    oracle_cursor: Any,
    owner: str,
    place_id: int,
    geography_treedef_id: int,
    dry_run: bool,
    oracle_hid_to_geo: dict[int, int],
    geo_rankid_by_pk: dict[int, int],
    stats: DatasetLoadStats,
) -> int | None:
    """Create missing Geography chain for this place and return deepest geo id."""
    from specifyweb.specify.models import Geography

    from flows.lib.oracle_geography_load import (
        HierRow,
        _deepest_geography_for_place,
        _effective_parent_geography_for_untyped,
        _rank_items_by_name_lower,
        _treedef_items_ordered_by_rank,
        ensure_deeper_geography_rank,
        ensure_norwegian_geography_ranks,
        rank_item_for_geography_row,
    )
    from flows.lib.oracle_geography_admin import should_alias_geography_to_parent

    earth = _ensure_earth_root_for_treedef(treedef_id=geography_treedef_id, dry_run=dry_run)
    if earth is None:
        return None
    _erk = getattr(earth, "rankid", None)
    geo_rankid_by_pk[int(earth.id)] = int(_erk) if _erk is not None else 0

    nr = ensure_norwegian_geography_ranks(geography_treedef_id, dry_run=dry_run)
    if nr.get("error") and not dry_run:
        raise RuntimeError(f"GeographyTreeDef {geography_treedef_id}: {nr['error']}")

    rows = _fetch_hierarchical_chain_rows_for_place(oracle_cursor, owner, place_id)
    if not rows:
        # No PLACE_HIERACHICAL_PLACE / MV_HIERARKISK_STED chain — do **not** invent a
        # Continent (or other rank) named after locality free text. Attach Locality to
        # Earth; free text already lives on Locality.localityName and
        # CollectingEvent.verbatimLocality.
        return int(earth.id)

    rank_items = _rank_items_by_name_lower(geography_treedef_id)
    ordered_items = _treedef_items_ordered_by_rank(geography_treedef_id)
    guid_prefix = f"urn:oracle:{owner.lower()}:hpo:"

    geo_cache: dict[int, Any] = {int(earth.id): earth}

    def _geo(pk: int) -> Any:
        if pk not in geo_cache:
            g = Geography.objects.filter(pk=pk).first()
            if g is not None:
                geo_cache[pk] = g
        return geo_cache.get(pk)

    for r in rows:
        hid = int(r["hid"])
        guid = f"{guid_prefix}{hid}"

        # Synthetic WORLD / Verden shell — map Oracle id to Specify Earth, do not insert a row.
        # Must run before the GUID reuse branch so a mistaken continent "WORLD" from an older run
        # is not re-linked via ``oracle_hid_to_geo``.
        if _oracle_row_is_nominal_world_shell(r):
            if not dry_run:
                oracle_hid_to_geo[hid] = int(earth.id)
                geo_cache[int(earth.id)] = earth
                _e = getattr(earth, "rankid", None)
                geo_rankid_by_pk[int(earth.id)] = int(_e) if _e is not None else 0
            continue

        existing = Geography.objects.filter(definition_id=geography_treedef_id, guid=guid).first()
        if existing is not None:
            oracle_hid_to_geo[hid] = int(existing.id)
            _er = getattr(existing, "rankid", None)
            geo_rankid_by_pk[int(existing.id)] = int(_er) if _er is not None else 0
            geo_cache[int(existing.id)] = existing
            continue

        parent_geo = earth
        parent_hid = r["partof"]
        if parent_hid is not None:
            parent_geo_id = oracle_hid_to_geo.get(int(parent_hid))
            if parent_geo_id is not None:
                parent_geo = _geo(parent_geo_id) or earth

        hier = HierRow(hid, r["name"], r["partof"], r.get("type_name"))
        parent_geo = _effective_parent_geography_for_untyped(parent_geo, hier, earth)

        # Same-name parent (untyped repeats, or Gammel kommune Tønsberg under Kommune Tønsberg)
        # would burn a rank; alias the hid onto the parent so nested historical units fit.
        if should_alias_geography_to_parent(
            child_name=r.get("name"),
            parent_name=getattr(parent_geo, "name", None),
            parent_is_earth=int(getattr(parent_geo, "id", 0)) == int(getattr(earth, "id", -1)),
        ):
            if not dry_run:
                oracle_hid_to_geo[hid] = int(parent_geo.id)
                geo_cache[int(parent_geo.id)] = parent_geo
                _pr0 = getattr(parent_geo, "rankid", None)
                geo_rankid_by_pk[int(parent_geo.id)] = int(_pr0) if _pr0 is not None else 0
            continue

        # Earth has rankid=0 — never use ``(rankid or -1)`` here: 0 is falsy and would become -1,
        # then ``next(rankid > -1)`` picks the *Earth* treedef item again → duplicate rank 0 under
        # Earth → Specify Tree validation fails (and their error payload crashes on parent.parent).
        _pr = getattr(parent_geo, "rankid", None)
        parent_rankid = int(_pr) if _pr is not None else -1
        di, _opt = rank_item_for_geography_row(
            type_name=r.get("type_name"),
            parent_rankid=parent_rankid,
            rank_items=rank_items,
            ordered_items=ordered_items,
            treedef_id=geography_treedef_id,
            dry_run=dry_run,
        )
        if _opt and _opt.get("created") and not dry_run:
            rank_items = _rank_items_by_name_lower(geography_treedef_id)
            ordered_items = _treedef_items_ordered_by_rank(geography_treedef_id)
            di, _ = rank_item_for_geography_row(
                type_name=r.get("type_name"),
                parent_rankid=parent_rankid,
                rank_items=rank_items,
                ordered_items=ordered_items,
                treedef_id=geography_treedef_id,
                dry_run=dry_run,
            )
        if di is None and not dry_run:
            # Deep untyped leaf (e.g. Botne under Sted Holmestrand) — add Place rank.
            ensure_deeper_geography_rank(
                geography_treedef_id,
                min_parent_rankid=parent_rankid,
                dry_run=False,
            )
            rank_items = _rank_items_by_name_lower(geography_treedef_id)
            ordered_items = _treedef_items_ordered_by_rank(geography_treedef_id)
            di = next((it for it in ordered_items if int(it.rankid) > parent_rankid), None)
        if di is None:
            raise RuntimeError(
                f"No GeographyTreeDefItem rank above parent rankid={parent_rankid} for "
                f"owner={owner!r} place_id={place_id} hid={hid!r} name={r.get('name')!r}"
            )

        if dry_run:
            continue

        name = r["name"]
        with transaction.atomic():
            parent_geo.refresh_from_db()
            g = parent_geo.children.create(
                name=name,
                fullname=None,
                definition_id=geography_treedef_id,
                definitionitem=di,
                rankid=di.rankid,
                isaccepted=True,
                iscurrent=True,
                guid=guid,
            )
        gid = int(g.id)
        oracle_hid_to_geo[hid] = gid
        _gr = getattr(g, "rankid", None)
        geo_rankid_by_pk[gid] = int(_gr) if _gr is not None else 0
        geo_cache[gid] = g
        stats.geography_created += 1

    return _deepest_geography_for_place(
        oracle_cursor,
        owner,
        place_id,
        oracle_hid_to_geo,
        geo_rankid_by_pk,
    )


def _get_or_create_locality(
    *,
    place_id: int,
    oracle_cursor: Any,
    owner: str,
    discipline_id: int,
    geography_treedef_id: int,
    run_ts: str,
    dry_run: bool,
    locality_cache: dict[tuple[int, int], int],  # (discipline_id, place_id) → locality pk
    stats: DatasetLoadStats,
    biogeo_region: str | None = None,
    geography_maps_cache: dict[str, Any] | None = None,
) -> Any:
    """Return an existing or newly created Specify ``Locality`` for this Oracle PLACE_ID.

    Uses ``migration_oracle_placemap`` for persistence and ``locality_cache`` (per-run
    in-memory dict) to avoid repeat DB lookups within the same flow run.
    """
    from specifyweb.specify.models import Geography, Locality

    from flows.lib.migration_oracle_placemap import upsert_placemap_row
    from flows.lib.musit_coordinate_map import ensure_locality_detail
    from flows.lib.oracle_geography_load import (
        _deepest_geography_for_place,
        _fetch_coordinate_bundle,
        _fetch_place_text,
        _place_locality_guid,
        locality_spatial_kwargs_from_musit_koordinate,
    )

    if oracle_cursor is None:
        raise RuntimeError("_get_or_create_locality requires oracle_cursor (must not be None).")

    cache_key = (discipline_id, place_id)
    if cache_key in locality_cache:
        stats.locality_reused += 1
        return Locality.objects.filter(pk=locality_cache[cache_key]).first()

    # Check placemap for an existing locality created by a previous run.
    from django.db import connection as _conn
    from flows.lib.migration_oracle_placemap import TABLE_NAME as _PM_TABLE

    owner_upper = owner.upper()
    with _conn.cursor() as cur:
        cur.execute(
            f"SELECT specify_locality_id FROM {_PM_TABLE}"
            " WHERE source_owner=%s AND source_kind=%s AND source_id=%s AND specify_discipline_id=%s",
            [owner_upper, "place", str(place_id), discipline_id],
        )
        row = cur.fetchone()
    if row and row[0]:
        lid = int(row[0])
        locality_cache[cache_key] = lid
        stats.locality_reused += 1
        return Locality.objects.filter(pk=lid).first()

    # Need to create a new Locality.
    agg, loc_text = _fetch_place_text(oracle_cursor, owner, place_id)
    coord = _fetch_coordinate_bundle(oracle_cursor, owner, place_id)

    owner_lower = owner.lower()
    geo_guid_prefix = f"urn:oracle:{owner_lower}:hpo:"
    maps_key = f"{geography_treedef_id}:{owner_lower}"
    if geography_maps_cache is not None and maps_key in geography_maps_cache:
        geo_rankid_by_pk = geography_maps_cache[maps_key]["geo_rankid_by_pk"]
        oracle_hid_to_geo = geography_maps_cache[maps_key]["oracle_hid_to_geo"]
    else:
        geo_rankid_by_pk = dict(
            Geography.objects.filter(
                definition_id=geography_treedef_id,
                guid__startswith=geo_guid_prefix,
            ).values_list("id", "rankid")
        )
        oracle_hid_to_geo: dict[int, int] = {}
        for g in Geography.objects.filter(
            definition_id=geography_treedef_id,
            guid__startswith=geo_guid_prefix,
        ).values("id", "guid"):
            tail = g["guid"][len(geo_guid_prefix):]
            if tail.isdigit():
                oracle_hid_to_geo[int(tail)] = int(g["id"])
        if geography_maps_cache is not None:
            geography_maps_cache[maps_key] = {
                "geo_rankid_by_pk": geo_rankid_by_pk,
                "oracle_hid_to_geo": oracle_hid_to_geo,
            }
    geo_id = _deepest_geography_for_place(
        oracle_cursor, owner, place_id, oracle_hid_to_geo, geo_rankid_by_pk
    )
    if geo_id is None:
        geo_id = _ensure_geography_for_place(
            oracle_cursor=oracle_cursor,
            owner=owner,
            place_id=place_id,
            geography_treedef_id=geography_treedef_id,
            dry_run=dry_run,
            oracle_hid_to_geo=oracle_hid_to_geo,
            geo_rankid_by_pk=geo_rankid_by_pk,
            stats=stats,
        )
    if geo_id is None:
        raise RuntimeError(
            f"Geography unresolved after ensure step: owner={owner!r} place_id={place_id} "
            f"treedef_id={geography_treedef_id}"
        )

    locality_name = (loc_text or agg or f"Place {place_id}")[:1024]
    verbatim = agg[:8192] if agg else None
    guid = _place_locality_guid(owner_lower, place_id, discipline_id)

    if dry_run:
        stats.locality_created += 1
        return None

    try:
        loc_kwargs: dict[str, Any] = {
            "discipline_id": discipline_id,
            "localityname": locality_name,
            "geography_id": geo_id,
            "srclatlongunit": 0,
            "guid": guid,
        }
        loc_kwargs.update(
            locality_spatial_kwargs_from_musit_koordinate(
                coord, owner=owner, place_id=place_id
            )
        )
        if verbatim:
            loc_kwargs["text1"] = verbatim
        if biogeo_region:
            loc_kwargs["text2"] = _trunc(biogeo_region, 65535)  # Biogeographic region

        loc = Locality(**loc_kwargs)
        loc.save()
        lid = int(loc.id)
        ensure_locality_detail(lid, coord)
        locality_cache[cache_key] = lid
        stats.locality_created += 1

        upsert_placemap_row(
            source_owner=owner_upper,
            source_kind="place",
            source_id=str(place_id),
            specify_geography_id=geo_id,
            specify_locality_id=lid,
            specify_discipline_id=discipline_id,
            run_ts=run_ts,
            dry_run=False,
        )
        return loc
    except Exception as exc:  # noqa: BLE001
        _log("error", "Failed to create Locality for place_id=%s disc=%s: %s", place_id, discipline_id, exc)
        raise


# ---------------------------------------------------------------------------
# Row grouping
# ---------------------------------------------------------------------------


def _group_rows_by_object_id(rows: list[dict]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for row in rows:
        oid = int(row["object_id"])
        out.setdefault(oid, []).append(row)
    return out


# MUSIT ``MEDIAGRUPPE_RELASJON`` ids on museum objects.
_MUSIT_RELASJON_AVBILDER = 1  # photograph depicts the specimen
_MUSIT_RELASJON_BESKRIVER = 5  # document (PDF) describes the specimen

_museum_object_tabell_id_cache: dict[str, int] = {}


def _resolve_museum_object_tabell_id(oracle_cursor: Any, oracle_schema: str) -> int:
    """``USD_METADATA.SKJEMA__TABELL.TABELL_ID`` for ``MUSEUM_OBJECT`` in *oracle_schema*."""
    key = oracle_schema.upper()
    cached = _museum_object_tabell_id_cache.get(key)
    if cached is not None:
        return cached
    oracle_cursor.execute(
        """
        SELECT st.TABELL_ID
          FROM USD_METADATA.SKJEMA__TABELL st
         WHERE st.NAVN = 'MUSEUM_OBJECT'
           AND UPPER(st.SKJEMA) = :schema
        """,
        {"schema": key},
    )
    row = oracle_cursor.fetchone()
    if row is None:
        raise RuntimeError(
            f"MUSEUM_OBJECT TABELL_ID not found in USD_METADATA.SKJEMA__TABELL "
            f"for schema {oracle_schema!r}"
        )
    tabell_id = int(row[0])
    _museum_object_tabell_id_cache[key] = tabell_id
    return tabell_id


def _fetch_linked_media_groups_for_objects(
    oracle_cursor: Any,
    *,
    museum_object_tabell_id: int,
    object_ids: list[int],
    relation_type: int,
) -> dict[int, list[int]]:
    """Batch-load media-group ids for one ``MEDIAGRUPPE_EKSTERNTOBJEKT`` relation."""
    if not object_ids:
        return {}
    out: dict[int, list[int]] = {}
    for chunk_start in range(0, len(object_ids), _SPECIMEN_BATCH):
        chunk = object_ids[chunk_start : chunk_start + _SPECIMEN_BATCH]
        placeholders = ", ".join(f":oid{i}" for i in range(len(chunk)))
        binds: dict[str, Any] = {
            f"oid{i}": oid for i, oid in enumerate(chunk)
        }
        binds["tid"] = int(museum_object_tabell_id)
        binds["rel"] = int(relation_type)
        oracle_cursor.execute(
            f"""
            SELECT meo.RAD_ID_BESKRIVELSE, meo.MEDIAGRUPPE_ENHETS_ID
              FROM USD_FELLES.MEDIAGRUPPE_EKSTERNTOBJEKT meo
             WHERE meo.TABELL_ID_BESKRIVELSE = :tid
               AND meo.RELASJONS_TYPE = :rel
               AND meo.RAD_ID_BESKRIVELSE IN ({placeholders})
             ORDER BY meo.RAD_ID_BESKRIVELSE, meo.MEDIAGRUPPE_ENHETS_ID
            """,
            binds,
        )
        for rad_id, mgid in oracle_cursor.fetchall():
            oid = int(rad_id)
            gid = int(mgid)
            out.setdefault(oid, []).append(gid)
    return out


def _fetch_avbilder_media_groups_for_objects(
    oracle_cursor: Any,
    *,
    museum_object_tabell_id: int,
    object_ids: list[int],
) -> dict[int, list[int]]:
    """Batch-load ``Avbilder`` (photograph) media-group ids."""
    return _fetch_linked_media_groups_for_objects(
        oracle_cursor,
        museum_object_tabell_id=museum_object_tabell_id,
        object_ids=object_ids,
        relation_type=_MUSIT_RELASJON_AVBILDER,
    )


def _fetch_beskriver_media_groups_for_objects(
    oracle_cursor: Any,
    *,
    museum_object_tabell_id: int,
    object_ids: list[int],
) -> dict[int, list[int]]:
    """Batch-load ``Beskriver`` (document / PDF) media-group ids."""
    return _fetch_linked_media_groups_for_objects(
        oracle_cursor,
        museum_object_tabell_id=museum_object_tabell_id,
        object_ids=object_ids,
        relation_type=_MUSIT_RELASJON_BESKRIVER,
    )


def _media_group_ids_for_object(
    *,
    object_id: int,
    primary_group_id: Any,
    avbilder_by_object: dict[int, list[int]],
    beskriver_by_object: dict[int, list[int]] | None = None,
) -> list[int]:
    """Photo groups first (primary column, then Avbilder), then Beskriver PDFs."""
    groups = list(avbilder_by_object.get(object_id, []))
    if primary_group_id is not None:
        primary = int(primary_group_id)
        if primary not in groups:
            groups = [primary, *groups]
        elif groups and groups[0] != primary:
            groups = [primary, *(g for g in groups if g != primary)]
    for gid in (beskriver_by_object or {}).get(object_id, []):
        if gid not in groups:
            groups.append(gid)
    return groups


def _fetch_musit_media_bundle(oracle_cursor: Any, media_group_id: int) -> dict[str, Any]:
    """Load ``MEDIAGRUPPE_ENHET``, ``MEDIA_FIL``, and person/role metadata for one group."""
    gid = int(media_group_id)
    bundle: dict[str, Any] = {"group": {}, "files": [], "people": [], "process_end_date": None}

    oracle_cursor.execute(
        """
        SELECT mge.TITTEL,
               mge.FILMNR_NEGATIVNR,
               mge.MEDIAGRUPPE_UUID,
               mge.FREMVISNINGS_MEDIAFIL_ID,
               mge.SIDENR
          FROM USD_FELLES.MEDIAGRUPPE_ENHET mge
         WHERE mge.MEDIAGRUPPE_ENHETS_ID = :gid
        """,
        {"gid": gid},
    )
    g_row = oracle_cursor.fetchone()
    if g_row is not None:
        bundle["group"] = {
            "tittel": g_row[0],
            "filmnr_negativnr": g_row[1],
            "mediagruppe_uuid": g_row[2],
            "fremvisnings_mediafil_id": g_row[3],
            "sidenr": g_row[4],
        }

    oracle_cursor.execute(
        """
        SELECT mf.MEDIAFIL_ID,
               mf.OPPRINNELIG_FILNAVN,
               mf.ID_I_SAMLING,
               mf.TITTEL,
               mf.FORMAT,
               mf.MEDIA_TYPE,
               mf.ORIGINAL_KILDEHENVISNING,
               mf.KLAUSUL,
               mf.FIL_STORRELSE,
               mf.SIDENUMMER,
               mf.MEDIA_VERSJONSTYPE_ID,
               mvt.DISPLAY_NAVN,
               mvt.NAVN
          FROM USD_FELLES.MEDIA_FIL mf
          LEFT JOIN USD_FELLES.MEDIA_VERSJONSTYPE mvt
            ON mvt.ID = mf.MEDIA_VERSJONSTYPE_ID
         WHERE mf.MEDIAGRUPPE_ENHETS_ID = :gid
         ORDER BY mf.MEDIAFIL_ID
        """,
        {"gid": gid},
    )
    for r in oracle_cursor.fetchall():
        bundle["files"].append(
            {
                "mediafil_id": r[0],
                "opprinnelig_filnavn": r[1],
                "id_i_samling": r[2],
                "tittel": r[3],
                "format": r[4],
                "media_type": r[5],
                "original_kildehenvisning": r[6],
                "klausul": r[7],
                "fil_storrelse": r[8],
                "sidenummer": r[9],
                "media_versjonstype_id": r[10],
                "versjon_display_navn": r[11],
                "versjon_navn": r[12],
            }
        )

    oracle_cursor.execute(
        """
        SELECT p.NAVN,
               pr.NAVN,
               mp.DATO,
               mp.PERIODE,
               mp.KOMMENTAR
          FROM USD_FELLES.MEDIAGRUPPE_PERSON mp
          JOIN USD_FELLES.PERSON p ON p.PERSON_ID = mp.PERSON_ID
          JOIN USD_FELLES.PERSONROLLE pr ON pr.PERSONROLLE_ID = mp.PERSONROLLE_ID
         WHERE mp.MEDIAGRUPPE_ENHETS_ID = :gid
         ORDER BY mp.SORTERING NULLS LAST, mp.PERSONROLLE_ID
        """,
        {"gid": gid},
    )
    for r in oracle_cursor.fetchall():
        bundle["people"].append(
            {
                "navn": r[0],
                "rolle": r[1],
                "dato": r[2],
                "periode": r[3],
                "kommentar": r[4],
            }
        )

    try:
        oracle_cursor.execute(
            """
            SELECT MAX(pt.PROCESS_END_DATE)
              FROM USD_FELLES.PROCESS_TABLE pt
             WHERE pt.MEDIAGRUPPE_ENHETS_ID = :gid
            """,
            {"gid": gid},
        )
        proc_row = oracle_cursor.fetchone()
        if proc_row is not None:
            bundle["process_end_date"] = proc_row[0]
    except Exception:  # noqa: BLE001
        pass

    return bundle


def _role_name_matches(role: str | None, *hints: str) -> bool:
    if not role:
        return False
    lowered = role.strip().lower()
    return any(h in lowered for h in hints)


def _musit_media_attachment_fields(
    *,
    bundle: dict[str, Any],
    upload_row: dict[str, Any],
    metadata_row: dict[str, Any] | None = None,
    media_group_id: int,
    uploaded_bytes: int,
    object_withheld: Any,
) -> dict[str, Any]:
    """Map MUSIT media metadata to Specify ``Attachment`` field values."""
    group = bundle.get("group") or {}
    people: list[dict[str, Any]] = bundle.get("people") or []
    files: list[dict[str, Any]] = bundle.get("files") or []
    meta_row = metadata_row or upload_row

    orig = (
        (upload_row.get("opprinnelig_filnavn") or "").strip()
        or (group.get("filmnr_negativnr") or "").strip()
        or (upload_row.get("id_i_samling") or "").strip()
        or f"mediagruppe_{media_group_id}"
    )
    title = (
        (meta_row.get("tittel") or "").strip()
        or (group.get("tittel") or "").strip()
        or (group.get("filmnr_negativnr") or "").strip()
        or (upload_row.get("tittel") or "").strip()
        or orig
    )

    credit: str | None = None
    copyrightholder: str | None = None
    dateimaged: str | None = None
    copyrightdate: str | None = None
    person_remarks: list[str] = []

    for person in people:
        name = (person.get("navn") or "").strip()
        role = (person.get("rolle") or "").strip()
        if not name and not role:
            continue
        label = f"{role}: {name}".strip(": ").strip()
        if label:
            person_remarks.append(label)
        if name and _role_name_matches(role, "fotograf", "photo", "foto", "skaper", "creator"):
            credit = credit or name
            dateimaged = dateimaged or _short_date(person.get("dato")) or _trunc(person.get("periode"), 64)
        if name and _role_name_matches(role, "opphav", "copyright", "rettighet", "holder"):
            copyrightholder = copyrightholder or name
            copyrightdate = copyrightdate or _short_date(person.get("dato")) or _trunc(person.get("periode"), 64)
        kommentar = (person.get("kommentar") or "").strip()
        if kommentar:
            person_remarks.append(f"{role or 'person'} comment: {kommentar}")

    kilde = (meta_row.get("original_kildehenvisning") or "").strip()
    if kilde and not credit:
        credit = kilde

    klausul = (meta_row.get("klausul") or "").strip()
    license_val = _trunc(klausul, 64) if klausul and len(klausul) <= 64 else None

    metadatatext = _trunc(kilde, 256) if kilde and credit != kilde else None

    subtype = (
        (meta_row.get("versjon_display_navn") or "").strip()
        or (meta_row.get("versjon_navn") or "").strip()
        or None
    )

    filecreateddate: datetime | None = None
    proc_end = bundle.get("process_end_date")
    if isinstance(proc_end, datetime):
        filecreateddate = proc_end
    elif proc_end is not None:
        d = _coerce_date(proc_end)
        if d is not None:
            filecreateddate = datetime.combine(d, dtime.min)

    withheld = _musit_bool(object_withheld)
    ispublic = False if withheld is True else True

    mediafil_ids = ",".join(str(x.get("mediafil_id")) for x in files if x.get("mediafil_id") is not None)
    remark_parts = [
        f"MUSIT media_group_id={int(media_group_id)}",
        f"mediafil_ids={mediafil_ids}",
        f"bytes={int(uploaded_bytes)}",
    ]
    mg_uuid = (group.get("mediagruppe_uuid") or "").strip()
    if mg_uuid:
        remark_parts.append(f"mediagruppe_uuid={mg_uuid}")
    fremvis = group.get("fremvisnings_mediafil_id")
    if fremvis is not None:
        remark_parts.append(f"fremvisnings_mediafil_id={int(fremvis)}")
    fil_size = upload_row.get("fil_storrelse") or meta_row.get("fil_storrelse")
    if fil_size is not None:
        remark_parts.append(f"fil_storrelse={int(fil_size)}")
    sidenummer = meta_row.get("sidenummer")
    if sidenummer is not None:
        remark_parts.append(f"sidenummer={sidenummer}")
    sidenr = group.get("sidenr")
    if sidenr is not None:
        remark_parts.append(f"sidenr={sidenr}")
    if klausul and license_val is None:
        remark_parts.append(f"klausul={klausul}")
    if person_remarks:
        remark_parts.append("people=" + "; ".join(person_remarks))

    return {
        "origfilename": orig,
        "title": _trunc(title, 255) or orig[:255],
        "credit": _trunc(credit, 64),
        "copyrightholder": _trunc(copyrightholder, 64),
        "copyrightdate": copyrightdate,
        "dateimaged": dateimaged,
        "license": license_val,
        "metadatatext": metadatatext,
        "subtype": _trunc(subtype, 64),
        "guid": _trunc(mg_uuid, 128),
        "filecreateddate": filecreateddate,
        "ispublic": ispublic,
        "remarks": _trunc("; ".join(remark_parts), 4000),
    }


_asset_server_warned = False
_MEDIAFIL_ID_RE = re.compile(r"mediafil_ids?=([0-9,]+)")


def _existing_mediafil_ids(co: Any) -> set[int]:
    """Mediafil ids already stored on this collection object (from attachment remarks)."""
    from specifyweb.specify.models import Collectionobjectattachment

    found: set[int] = set()
    rows = Collectionobjectattachment.objects.filter(
        collectionobject_id=co.id,
    ).select_related("attachment")
    for coa in rows:
        remarks = getattr(getattr(coa, "attachment", None), "remarks", None) or ""
        for match in _MEDIAFIL_ID_RE.finditer(str(remarks)):
            for part in match.group(1).split(","):
                if part.isdigit():
                    found.add(int(part))
    return found


def _next_attachment_ordinal(co: Any) -> int:
    from django.db.models import Max
    from specifyweb.specify.models import Collectionobjectattachment

    current = Collectionobjectattachment.objects.filter(
        collectionobject_id=co.id,
    ).aggregate(m=Max("ordinal"))["m"]
    return int(current or 0) + 1


def _positive_file_size(val: Any) -> int | None:
    try:
        size = int(val)
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None


def _save_musit_original_attachment(
    *,
    co: Any,
    bundle: dict[str, Any],
    row: dict[str, Any],
    fname: str,
    uploaded: dict[str, Any],
    media_group_id: int,
    object_withheld: Any,
    table_id: int,
    ordinal: int,
) -> None:
    """Insert one Attachment row for bytes already stored on the asset server."""
    from specifyweb.specify.models import Attachment, Collectionobjectattachment

    from flows.lib.musit_media_select import stored_filename

    stored_name = stored_filename(
        fname,
        media_group_id=int(media_group_id),
        media_kind=str(uploaded.get("media_kind") or ""),
    )
    row_for_meta = dict(row)
    row_for_meta["opprinnelig_filnavn"] = stored_name
    one_file = dict(bundle)
    one_file["files"] = [row_for_meta]
    meta = _musit_media_attachment_fields(
        bundle=one_file,
        upload_row=row_for_meta,
        metadata_row=row_for_meta,
        media_group_id=int(media_group_id),
        uploaded_bytes=int(uploaded["bytes"]),
        object_withheld=object_withheld,
    )
    att_kwargs: dict[str, Any] = {
        "attachmentlocation": uploaded["attachmentlocation"][:128],
        "origfilename": (meta["origfilename"] or stored_name)[:255],
        "title": meta["title"],
        "mimetype": uploaded["mime_type"],
        "tableid": table_id,
        "ispublic": meta["ispublic"],
        "remarks": meta["remarks"],
    }
    for optional in (
        "credit",
        "copyrightholder",
        "copyrightdate",
        "dateimaged",
        "license",
        "metadatatext",
        "subtype",
        "guid",
        "filecreateddate",
    ):
        val = meta.get(optional)
        if val is not None:
            att_kwargs[optional] = val
    att = Attachment(**att_kwargs)
    att.save()
    Collectionobjectattachment.objects.create(
        attachment=att,
        collectionobject=co,
        collectionmemberid=int(co.collectionmemberid),
        ordinal=int(ordinal),
    )


def _note_serial_inaccessible(
    *,
    co: Any,
    source_owner: str,
    source_object_id: int | None,
    media_group_id: int,
    mediafil_id: Any,
    filename: str | None,
    fil_storrelse: int | None,
    media_kind: str,
    reason: str,
    ordinal: int | None = None,
) -> None:
    catalog = getattr(co, "catalognumber", None)
    if getattr(co, "id", None) is not None:
        from flows.lib.musit_attachment_gap import remember_inaccessible_file

        remember_inaccessible_file(
            co=co,
            source_owner=source_owner,
            source_object_id=source_object_id,
            media_group_id=media_group_id,
            mediafil_id=mediafil_id,
            filename=filename,
            fil_storrelse=fil_storrelse,
            media_kind=media_kind,
            reason=reason,
            ordinal=ordinal,
        )
    _log(
        "warning",
        "inaccessible file specify_co_id=%s catalog=%s object_id=%s "
        "media_group_id=%s mediafil_id=%s file=%s: %s",
        getattr(co, "id", None),
        catalog,
        source_object_id,
        media_group_id,
        mediafil_id,
        filename,
        reason,
    )


def _attach_media_to_collection_object(
    *,
    oracle_cursor: Any,
    co: Any,
    media_group_id: int | None,
    collection_name: str,
    object_withheld: Any = None,
    ordinal: int = 1,
    dry_run: bool = False,
    stats: DatasetLoadStats | None = None,
    source_owner: str = "",
    source_object_id: int | None = None,
) -> dict[str, int]:
    """Store every original in one media group (upload/raw/PDF, not generated JPEGs).

    Images are fetched with ``id=<group>&type=orig``. PDFs use
    ``web_hent_pdf.php?filename=<FILMNR_NEGATIVNR>``. Already-stored mediafil ids
    are skipped so a backfill can resume.
    """
    global _asset_server_warned
    outcome = {"created": 0, "skipped": 0, "failed": 0}
    if media_group_id is None:
        return outcome

    from flows.lib.musit_media_select import (
        is_pdf_media,
        original_filename,
        select_original_files,
    )

    bundle = _fetch_musit_media_bundle(oracle_cursor, int(media_group_id))
    selected = select_original_files(bundle.get("files") or [])
    if not selected:
        return outcome

    existing = _existing_mediafil_ids(co)
    pending = []
    for row in selected:
        mediafil_id = row.get("mediafil_id")
        if mediafil_id is not None and int(mediafil_id) in existing:
            outcome["skipped"] += 1
            continue
        pending.append(row)
    if not pending:
        return outcome
    if dry_run:
        outcome["created"] = len(pending)
        return outcome

    from flows.lib.asset_server_upload import (
        AssetServerNotConfigured,
        asset_server_collection_name,
        migrate_unimus_original_to_asset_server,
        migrate_unimus_pdf_to_asset_server,
    )

    coll = asset_server_collection_name(fallback_collection_name=collection_name)
    table_id = int(getattr(getattr(co, "specify_model", None), "tableId", 1) or 1)
    next_ordinal = max(_next_attachment_ordinal(co), int(ordinal))
    group = bundle.get("group") or {}

    for row in pending:
        fname = original_filename(row, group)
        pdf = is_pdf_media(row, fname)
        if pdf and not fname:
            outcome["failed"] += 1
            if stats is not None:
                stats.attachments_failed += 1
            _note_serial_inaccessible(
                co=co,
                source_owner=source_owner,
                source_object_id=source_object_id,
                media_group_id=int(media_group_id),
                mediafil_id=row.get("mediafil_id"),
                filename=None,
                fil_storrelse=_positive_file_size(row.get("fil_storrelse")),
                media_kind="pdf",
                reason="PDF has no FILMNR_NEGATIVNR",
                ordinal=next_ordinal,
            )
            next_ordinal += 1
            continue
        expected = _positive_file_size(row.get("fil_storrelse"))
        try:
            if pdf:
                uploaded = migrate_unimus_pdf_to_asset_server(
                    media_group_id=int(media_group_id),
                    orig_filename=fname or "",
                    collection_name=coll,
                    expected_size=expected,
                )
            else:
                uploaded = migrate_unimus_original_to_asset_server(
                    media_group_id=int(media_group_id),
                    orig_filename=fname or f"mediagruppe_{int(media_group_id)}",
                    mime_type="",
                    collection_name=coll,
                    expected_size=expected,
                    download_by_filename=False,
                )
        except AssetServerNotConfigured as exc:
            if not _asset_server_warned:
                _log("warning", "Asset server not configured; skipping media upload: %s", exc)
                _asset_server_warned = True
            remaining = len(pending) - outcome["created"] - outcome["failed"]
            outcome["failed"] += remaining
            if stats is not None:
                stats.attachments_failed += remaining
            return outcome
        except Exception as exc:  # noqa: BLE001
            outcome["failed"] += 1
            if stats is not None:
                stats.attachments_failed += 1
            _note_serial_inaccessible(
                co=co,
                source_owner=source_owner,
                source_object_id=source_object_id,
                media_group_id=int(media_group_id),
                mediafil_id=row.get("mediafil_id"),
                filename=fname or f"mediagruppe_{int(media_group_id)}",
                fil_storrelse=expected,
                media_kind="pdf" if pdf else "image",
                reason=str(exc),
                ordinal=next_ordinal,
            )
            next_ordinal += 1
            continue

        _save_musit_original_attachment(
            co=co,
            bundle=bundle,
            row=row,
            fname=fname or f"mediagruppe_{int(media_group_id)}",
            uploaded=uploaded,
            media_group_id=int(media_group_id),
            object_withheld=object_withheld,
            table_id=table_id,
            ordinal=next_ordinal,
        )
        next_ordinal += 1
        outcome["created"] += 1
        if stats is not None:
            stats.attachments_created += 1
        if row.get("mediafil_id") is not None:
            existing.add(int(row["mediafil_id"]))
        from flows.lib.musit_attachment_gap import forget_inaccessible_file

        forget_inaccessible_file(
            co=co,
            media_group_id=int(media_group_id),
            mediafil_id=row.get("mediafil_id"),
        )
    return outcome


def _coerce_date(val: Any) -> date | None:
    if val is None:
        return None
    if isinstance(val, date):
        return val if not isinstance(val, datetime) else val.date()
    try:
        if isinstance(val, str):
            return datetime.fromisoformat(val).date()
    except (TypeError, ValueError):
        pass
    return None


def _coerce_datetime_with_optional_time(d: date | None, time_text: Any) -> datetime | None:
    if d is None:
        return None
    if time_text is None:
        return datetime.combine(d, dtime.min)
    s = str(time_text).strip()
    if not s:
        return datetime.combine(d, dtime.min)
    m = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if not m:
        return datetime.combine(d, dtime.min)
    try:
        hh = int(m.group(1))
        mm = int(m.group(2))
        ss = int(m.group(3)) if m.group(3) is not None else 0
        return datetime.combine(d, dtime(hour=hh, minute=mm, second=ss))
    except ValueError:
        return datetime.combine(d, dtime.min)


def _trunc(s: Any, max_len: int) -> str | None:
    if s is None:
        return None
    t = str(s).strip()
    return (t[:max_len] if len(t) > max_len else t) or None


def _musit_bool(val: Any) -> bool | None:
    """Map a MUSIT flag column ('1'/'Y'/'TRUE' vs '0'/'N'/null) to a tri-state bool."""
    if val is None:
        return None
    s = str(val).strip().upper()
    if s == "":
        return None
    if s in ("1", "Y", "TRUE", "T"):
        return True
    if s in ("0", "N", "FALSE", "F"):
        return False
    return None


def _oracle_text(val: Any) -> str | None:
    """Stringify an Oracle scalar, including CLOB values returned by oracledb."""
    if val is None:
        return None
    read = getattr(val, "read", None)
    if callable(read):
        val = read()
    if val is None:
        return None
    text = str(val).strip()
    return text or None


def _as_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _apply_entomology_event_fields(
    ce_kwargs: dict[str, Any],
    obj_row: dict[str, Any],
    *,
    habitat_already: bool,
) -> None:
    """MUSIT entomology collecting-event extras that the botany view does not carry."""
    method = _trunc(obj_row.get("method_name"), 50)
    if method:
        ce_kwargs["method"] = method
    if not habitat_already:
        ecology = _trunc(_oracle_text(obj_row.get("ecology_text")), 65535)
        if ecology:
            ce_kwargs["text1"] = ecology
    host = _trunc(_oracle_text(obj_row.get("host_text")), 65535)
    if host:
        ce_kwargs["text2"] = host
    station = _trunc(_oracle_text(obj_row.get("station_number")), 50)
    if station:
        ce_kwargs["stationfieldnumber"] = station
    region = _trunc(_oracle_text(obj_row.get("region_code")), 65535)
    if region:
        ce_kwargs["text4"] = region
    eis_text = _oracle_text(obj_row.get("eis_code"))
    eis_num = _as_int(eis_text)
    if eis_num is not None:
        ce_kwargs["integer1"] = eis_num
    elif eis_text:
        ce_kwargs["text5"] = _trunc(eis_text, 65535)
    sample = _trunc(_oracle_text(obj_row.get("sample_text")), 65535)
    if sample:
        ce_kwargs["text3"] = sample
    ship = _trunc(_oracle_text(obj_row.get("ship_text")), 65535)
    if ship:
        ce_kwargs["text6"] = ship


def _apply_entomology_object_fields(co: Any, collection: Any, obj_row: dict[str, Any]) -> None:
    """Map entomology-only MUSIT columns onto the CollectionObject and its attribute row."""
    from specifyweb.specify.models import Collectionobjectattribute

    old_no = _trunc(obj_row.get("old_identifier_string"), 128)
    if old_no:
        co.reservedtext2 = old_no
    slide = _trunc(_oracle_text(obj_row.get("slide_tube")), 65535)
    if slide:
        co.text1 = slide
    box = _trunc(_oracle_text(obj_row.get("box_jar")), 65535)
    if box:
        co.text4 = box
    label = _trunc(_oracle_text(obj_row.get("original_label")), 65535)
    if label:
        co.description = label
    dataset = _trunc(_oracle_text(obj_row.get("dataset")), 64)
    if dataset:
        co.projectnumber = dataset
    owner = _oracle_text(obj_row.get("owner_name"))
    if owner:
        co.name = _trunc(owner, 64)
    sub = _trunc(_oracle_text(obj_row.get("subcollection_code")), 255)
    if sub and not co.text6:
        co.text6 = sub
    duplicates = _as_int(obj_row.get("dublettes"))
    if duplicates is not None:
        co.numberofduplicates = duplicates
    no_of_ind = _as_int(obj_row.get("no_of_ind"))
    if no_of_ind is not None:
        co.countamt = no_of_ind

    sex = _oracle_text(obj_row.get("sex"))
    life_stage = _oracle_text(obj_row.get("life_stage"))
    estimated = _musit_bool(obj_row.get("sex_estimated"))
    legacy = _oracle_text(obj_row.get("legacy_data"))
    if any(v is not None for v in (sex, life_stage, estimated, no_of_ind, owner, legacy)):
        coa = Collectionobjectattribute(
            collectionmemberid=int(collection.id),
            text1=sex,
            text2=life_stage,
            text3=owner,
            integer1=no_of_ind,
            yesno1=estimated,
            text16=legacy,
        )
        coa.save()
        co.collectionobjectattribute = coa


def _attach_entomology_preparation(co: Any, collection: Any, obj_row: dict[str, Any]) -> None:
    """Preparation row for MUSIT prep type and barcode. Requires a saved CollectionObject.

    ``preparation.BarCode`` is unique per collection. MUSIT reuses barcodes
    (including the placeholder ``0`` on thousands of objects), so a repeated
    value is kept on ``text1`` and ``BarCode`` is left empty.
    """
    from specifyweb.specify.models import Preparation, Preptype

    prep_name = _trunc(_oracle_text(obj_row.get("preparation_name")), 64)
    barcode = _trunc(_oracle_text(obj_row.get("barcode")), 256)
    if barcode in (None, "0"):
        barcode = None
    shared_barcode = None
    if barcode and Preparation.objects.filter(
        collectionmemberid=int(collection.id),
        barcode=barcode,
    ).exists():
        shared_barcode = barcode
        barcode = None
    if not prep_name and not barcode and not shared_barcode:
        return
    prep_type, _created = Preptype.objects.get_or_create(
        collection=collection,
        name=prep_name or "unspecified",
        defaults={"isloanable": False},
    )
    Preparation.objects.create(
        collectionobject=co,
        preptype=prep_type,
        collectionmemberid=int(collection.id),
        barcode=barcode,
        text1=shared_barcode,
        countamt=co.countamt,
    )


def _short_date(val: Any) -> str | None:
    """Format a MUSIT date value as ``YYYY-MM-DD`` for display-only audit text."""
    d = _coerce_date(val)
    if d is not None:
        return d.isoformat()
    return _trunc(val, 32)


def _is_collecting_row(row: dict[str, Any]) -> bool:
    """True when this join row carries a MUSIT ``COLLECTING_EVENT`` (``ce.event_id``)."""
    return row.get("event_id") is not None


def _select_primary_collecting_row(rows: list[dict]) -> dict | None:
    """Pick the terminal collecting event for this object.

    Uses highest ``EVENT_MUSEUM_OBJECT.SEQUENCE_NUMBER`` among collecting rows,
    tie-breaking toward rows that have a linked ``place_id``.
    """
    collecting = [r for r in rows if _is_collecting_row(r)]
    if not collecting:
        return None
    return max(
        collecting,
        key=lambda r: (
            int(r.get("sequence_number") or 0),
            1 if r.get("place_id") is not None else 0,
        ),
    )


def _object_scalar_row(rows: list[dict]) -> dict:
    """Museum-object scalar fields are identical on every join row."""
    return rows[0]


def _collecting_event_candidates(rows: list[dict]) -> list[dict[str, Any]]:
    """All collecting-event row variants, deduped by ``event_id``."""
    seen: set[Any] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        if not _is_collecting_row(row):
            continue
        eid = row.get("event_id")
        if eid in seen:
            continue
        seen.add(eid)
        out.append(
            {
                "event_id": eid,
                "sequence_number": row.get("sequence_number"),
                "prev_event_for_objekt": row.get("prev_event_for_objekt"),
                "event_type": row.get("event_type"),
                "eventname": row.get("eventname"),
                "place_id": row.get("place_id"),
                "locality_text": row.get("locality_text"),
                "from_date": str(row["from_date"]) if row.get("from_date") is not None else None,
                "to_date": str(row["to_date"]) if row.get("to_date") is not None else None,
                "time_as_text": row.get("time_as_text"),
            }
        )
    return out


def _fetch_legnr_rows(
    oracle_cursor: Any,
    schema: str,
    object_id: int,
) -> list[dict[str, Any]]:
    """Return ``MUSEUM_OBJECT_LEGNR_PERSON`` rows for one object."""
    sch = str(schema).strip().upper()
    oracle_cursor.execute(
        f"""
        SELECT mlp.actor_id, mlp.legnr
          FROM {sch}.museum_object_legnr_person mlp
         WHERE mlp.object_id = :oid
           AND mlp.legnr IS NOT NULL
         ORDER BY mlp.object_legnr_person_id
        """,
        {"oid": int(object_id)},
    )
    rows: list[dict[str, Any]] = []
    for actor_id, legnr in oracle_cursor.fetchall():
        if legnr is None:
            continue
        text = str(legnr).strip()
        if not text:
            continue
        rows.append({"actor_id": int(actor_id) if actor_id is not None else None, "legnr": text})
    return rows


def _attach_collectors_to_collecting_event(
    *,
    owner: str,
    ce: Any,
    object_id: int,
    stats: DatasetLoadStats,
    agent_cache: dict[int, int] | None = None,
    collector_roles: list[EventPersonRole],
    legnr_for_actor: dict[int, str] | None = None,
) -> int:
    """Create ``Collector`` rows for all resolved agents on a collecting event."""
    from specifyweb.specify.models import Collector

    if not collector_roles:
        return 0
    legnr_map = legnr_for_actor or {}
    order_numbers = _ordernumbers_for_roles(collector_roles)
    created = 0
    for role, order_number in zip(collector_roles, order_numbers, strict=True):
        agent = _resolve_agent(owner, role.actor_id, agent_cache=agent_cache)
        if agent is None:
            stats.agent_unresolved += 1
            continue
        stats.agent_matched += 1
        try:
            Collector.objects.create(
                agent=agent,
                collectingevent=ce,
                text1=_trunc(legnr_map.get(role.actor_id), 255),
                text2=_trunc(role.verbatim_name, 65535),
                yesno1=role.is_scr,
                ordernumber=order_number,
            )
            created += 1
        except Exception as exc:  # noqa: BLE001
            _log(
                "warning",
                "object_id=%s: collector link failed actor_id=%s: %s",
                object_id,
                role.actor_id,
                exc,
            )
    return created


def _attach_determiners_to_determination(
    *,
    owner: str,
    determination: Any,
    object_id: int,
    stats: DatasetLoadStats,
    agent_cache: dict[int, int] | None = None,
    determiner_roles: list[EventPersonRole] | None = None,
) -> tuple[int, list[int]]:
    """Create ``Determiner`` rows for all resolved agents on a determination.

    Returns ``(created_count, unresolved_actor_ids)``.
    """
    from specifyweb.specify.models import Determiner

    if not determiner_roles:
        return 0, []
    order_numbers = _ordernumbers_for_roles(determiner_roles)
    created = 0
    unresolved: list[int] = []
    for role, order_number in zip(determiner_roles, order_numbers, strict=True):
        agent = _resolve_agent(owner, role.actor_id, agent_cache=agent_cache)
        if agent is None:
            stats.agent_unresolved += 1
            unresolved.append(int(role.actor_id))
            continue
        stats.agent_matched += 1
        try:
            Determiner.objects.create(
                agent=agent,
                determination=determination,
                text1=_trunc(role.verbatim_name, 65535),
                yesno1=role.is_scr,
                ordernumber=order_number,
            )
            created += 1
        except Exception as exc:  # noqa: BLE001
            unresolved.append(int(role.actor_id))
            _log(
                "warning",
                "object_id=%s: determiner link failed actor_id=%s: %s",
                object_id,
                role.actor_id,
                exc,
            )
    return created, unresolved


# ---------------------------------------------------------------------------
# Per-object Specify write
# ---------------------------------------------------------------------------


def _write_one_object(
    *,
    object_id: int,
    rows: list[dict],
    config: MusitDatasetConfig,
    collection: Any,
    discipline: Any,
    oracle_cursor: Any,
    run_ts: str,
    dry_run: bool,
    locality_cache: dict[tuple[int, int], int],
    stats: DatasetLoadStats,
    avbilder_by_object: dict[int, list[int]] | None = None,
    beskriver_by_object: dict[int, list[int]] | None = None,
    agent_cache: dict[int, int] | None = None,
    geography_maps_cache: dict[str, Any] | None = None,
    skip_media: bool = False,
    literature_by_object: dict[int, dict[str, list[dict[str, Any]]]] | None = None,
    typification_meta_by_object: dict[int, dict[str, Any]] | None = None,
    cataloger_cache: dict[str, int] | None = None,
) -> None:
    """Write one CollectionObject + CollectingEvent + Determination(s) for ``object_id``.

    All ORM writes are inside a single ``transaction.atomic`` block.
    """
    from specifyweb.specify.models import (
        Collectingevent,
        Collectionobject,
        Determination,
    )

    from flows.lib.migration_oracle_objectmap import upsert_objectmap_row

    obj_row = _object_scalar_row(rows)
    collecting_row = _select_primary_collecting_row(rows)
    owner = config.oracle_schema
    collecting_event_id = collecting_row.get("event_id") if collecting_row else None
    collector_roles: list[EventPersonRole] = []
    if collecting_event_id is not None:
        collector_roles = _fetch_collector_roles(
            oracle_cursor, owner, int(collecting_event_id)
        )

    legnr_rows = _fetch_legnr_rows(oracle_cursor, owner, object_id)
    legnr_for_actor = legnr_by_actor(legnr_rows)
    musit_object_number = coerce_musit_identifier_num(obj_row.get("identifier_num"))

    literature_bundle = (literature_by_object or {}).get(object_id) or {
        "specimen": [],
        "taxon": [],
        "type_info": [],
    }
    typification_meta = (typification_meta_by_object or {}).get(object_id)
    literature_archive = _literature_archive_payload(literature_bundle)
    typification_co_updates = _build_typification_co_field_updates(
        type_status_raw=obj_row.get("type_status"),
        type_info=literature_bundle.get("type_info") or [],
        typification_meta=typification_meta,
        literature_bundle=literature_bundle,
        schema=owner,
        agent_cache=agent_cache,
        resolve_agent=_resolve_agent,
    )

    # ---- Unmapped payload for JSON archival ----
    unmapped: dict[str, Any] = {}
    for key in (
        "long_name", "parent_object_id", "mediagruppe_enhets_id",
        "object_state", "dataset", "project_name",
        "same_sheet_as", "dublettes", "analysis_request",
    ):
        v = obj_row.get(key)
        if v is not None:
            unmapped[key] = v if not isinstance(v, (date, datetime)) else str(v)
    ce_unmapped_source = collecting_row or obj_row
    for key in ("collectiontype_id", "date_uncertain", "coordinate_string", "datum"):
        v = ce_unmapped_source.get(key)
        if v is not None:
            unmapped[key] = v if not isinstance(v, (date, datetime)) else str(v)

    # Collecting-event locality variants for audit (collecting rows only).
    locality_candidates: list[dict[str, Any]] = []
    seen_locality_keys: set[tuple[Any, ...]] = set()
    for idx, row in enumerate(rows):
        if not _is_collecting_row(row):
            continue
        place_id = row.get("place_id")
        locality_text = row.get("locality_text")
        if place_id is None and not locality_text:
            continue
        entry: dict[str, Any] = {
            "row_index": idx,
            "event_id": row.get("event_id"),
            "sequence_number": row.get("sequence_number"),
            "place_id": place_id,
            "locality_text": locality_text,
            "from_date": str(row["from_date"]) if row.get("from_date") is not None else None,
            "to_date": str(row["to_date"]) if row.get("to_date") is not None else None,
            "time_as_text": row.get("time_as_text"),
            "date_uncertain": row.get("date_uncertain"),
            "coordinate_string": row.get("coordinate_string"),
            "datum": row.get("datum"),
        }
        dedupe_key = (
            entry.get("event_id"),
            entry.get("place_id"),
            entry.get("locality_text"),
            entry.get("from_date"),
            entry.get("to_date"),
            entry.get("time_as_text"),
            entry.get("coordinate_string"),
            entry.get("datum"),
        )
        if dedupe_key in seen_locality_keys:
            continue
        seen_locality_keys.add(dedupe_key)
        locality_candidates.append(entry)

    selected_source: dict[str, Any] = {
        "selection_rule": "primary_collecting_event_highest_sequence",
        "event_id": None,
        "place_id": None,
        "locality_text": None,
        "sequence_number": None,
        "event_type": None,
        "eventname": None,
    }
    if collecting_row is not None:
        selected_source.update(
            {
                "event_id": collecting_row.get("event_id"),
                "place_id": collecting_row.get("place_id"),
                "locality_text": collecting_row.get("locality_text"),
                "sequence_number": collecting_row.get("sequence_number"),
                "event_type": collecting_row.get("event_type"),
                "eventname": collecting_row.get("eventname"),
            }
        )

    hybrid_archives = _classification_hybrid_archives(rows)
    json_body: dict[str, Any] = {
        "source": {
            "owner": owner,
            "object_id": object_id,
            "dataset": config.dataset_label,
        },
        "unmapped": unmapped,
        "classification_sensu_outliers": classification_sensu_outliers(rows),
        "legnr": {
            "musit_identifier_num": musit_object_number,
            "specify_integer1": musit_object_number,
            "legnr_rows": legnr_rows,
            "legnr_by_actor": legnr_for_actor,
        },
        "collecting_event_candidates": _collecting_event_candidates(rows),
        "locality_candidates": locality_candidates,
        "selected_locality_source": selected_source,
        "migration_meta": {
            "exported_at_utc": run_ts,
            "mapping_version": config.dataset_label,
        },
    }
    admin_copy = _admin_archive(obj_row)
    if admin_copy:
        json_body["admin"] = admin_copy
    note_copy = _note_archive(rows, obj_row, collecting_row)
    if note_copy:
        json_body["notes"] = note_copy
    if config.parent_object_id is not None:
        legacy = _oracle_text(obj_row.get("legacy_data"))
        if legacy:
            json_body["legacy_data"] = legacy
    if literature_archive:
        json_body["literature"] = literature_archive
    if hybrid_archives:
        # Hybrid parent species (N-way) — Specify Taxon only supports 2 parents.
        json_body["hybrid_determinations"] = hybrid_archives
    json_payload = json.dumps(json_body, ensure_ascii=False, default=str)

    with transaction.atomic():
        # 1. Locality (resolve or create on-the-fly) — failures abort the whole object write.
        from flows.lib.oracle_geography_load import _fetch_place_ecology_and_region

        locality = None
        habitat_text: str | None = None  # MUSIT ECOLOGY_PLACE → CollectingEvent habitat
        place_id_raw = collecting_row.get("place_id") if collecting_row else None
        if place_id_raw is not None:
            place_id = int(place_id_raw)
            if discipline.geographytreedef_id is None:
                raise RuntimeError(
                    f"Discipline id={discipline.id!r} has no geographytreedef_id — "
                    "initialize geography in Specify before migrating localities."
                )
            if config.parent_object_id is not None:
                try:
                    habitat_text, biogeo_region = _fetch_place_ecology_and_region(
                        oracle_cursor, owner, place_id
                    )
                except Exception as exc:  # noqa: BLE001 — entomology may lack the botany ecology tables
                    _log(
                        "warning",
                        "ecology/region lookup failed for place_id=%s (%s); using view columns",
                        place_id,
                        exc,
                    )
                    habitat_text, biogeo_region = None, None
            else:
                habitat_text, biogeo_region = _fetch_place_ecology_and_region(
                    oracle_cursor, owner, place_id
                )
            locality = _get_or_create_locality(
                place_id=place_id,
                oracle_cursor=oracle_cursor,
                owner=owner,
                discipline_id=int(discipline.id),
                geography_treedef_id=int(discipline.geographytreedef_id),
                run_ts=run_ts,
                dry_run=dry_run,
                locality_cache=locality_cache,
                stats=stats,
                biogeo_region=biogeo_region,
                geography_maps_cache=geography_maps_cache,
            )

        # 2. CollectingEvent
        start_date = _coerce_date(collecting_row.get("from_date")) if collecting_row else None
        end_date = _coerce_date(collecting_row.get("to_date")) if collecting_row else None
        verbatim_date = (
            _trunc(collecting_row.get("time_as_text"), 50) if collecting_row else None
        )
        verbatim_locality = None
        if collecting_row:
            verbatim_locality = _trunc(
                collecting_row.get("locality_text") or collecting_row.get("legname_orig"),
                255,
            )
        collector_str = (
            _trunc(collecting_row.get("agg_personnames"), 255) if collecting_row else None
        )
        event_notes = collecting_row.get("event_notes") if collecting_row else None

        ce_guid = (
            f"urn:oracle:{owner.lower()}:event:{collecting_event_id or object_id}"[:128]
        )

        ce_kwargs: dict[str, Any] = {
            "discipline": discipline,
            "locality": locality,
            "guid": ce_guid,
        }
        if start_date:
            ce_kwargs["startdate"] = start_date
            ce_kwargs["startdateprecision"] = 1
        if end_date:
            ce_kwargs["enddate"] = end_date
        if verbatim_date:
            ce_kwargs["verbatimdate"] = verbatim_date
        if verbatim_locality:
            ce_kwargs["verbatimlocality"] = verbatim_locality

        # Habitat / ecology (MUSIT ECOLOGY_PLACE) → text1.
        if habitat_text:
            ce_kwargs["text1"] = _trunc(habitat_text, 65535)
        if config.parent_object_id is not None:
            _apply_entomology_event_fields(
                ce_kwargs,
                collecting_row or obj_row,
                habitat_already=bool(habitat_text),
            )

        # Collectors note (MUSIT NOTE linked to the collecting event) → CE.remarks.
        # Keep this field note-only; do not mix in unresolved collector fallbacks.
        if event_notes:
            ce_kwargs["remarks"] = _trunc(event_notes, 4000)

        if dry_run:
            stats.ce_created += 1
            stats.co_created += 1
            det_rows = [
                r
                for r in rows
                if r.get("class_event_id") is not None
                and (
                    r.get("adb_taxon_id") is not None
                    or r.get("adb_latin_name_id") is not None
                    or r.get("latin_name")
                    or r.get("valid_classterm")
                    or r.get("classterm")
                )
            ]
            stats.determination_created += max(1, len(det_rows))
            media_group_ids = _media_group_ids_for_object(
                object_id=object_id,
                primary_group_id=obj_row.get("mediagruppe_enhets_id"),
                avbilder_by_object=avbilder_by_object or {},
                beskriver_by_object=beskriver_by_object,
            )
            if not skip_media:
                stats.attachments_created += len(media_group_ids)
            return

        if config.parent_object_id is not None:
            doubtful = _musit_bool((collecting_row or obj_row).get("doubtful_place"))
            if doubtful is not None:
                from specifyweb.specify.models import Collectingeventattribute

                cea = Collectingeventattribute(discipline=discipline, yesno1=doubtful)
                cea.save()
                ce_kwargs["collectingeventattribute"] = cea

        ce = Collectingevent(**ce_kwargs)
        ce.save()
        stats.ce_created += 1

        # 3. Collector links (all resolved agents on the collecting event)
        collectors_created = 0
        if collecting_event_id is not None:
            collectors_created = _attach_collectors_to_collecting_event(
                owner=owner,
                ce=ce,
                object_id=object_id,
                stats=stats,
                agent_cache=agent_cache,
                collector_roles=collector_roles,
                legnr_for_actor=legnr_for_actor,
            )
        if collectors_created == 0 and collector_str:
            # Keep Collectors note clean; archive unresolved aggregate for remigration QA.
            json_body["unresolved_collectors"] = collector_str
            json_payload = json.dumps(json_body, ensure_ascii=False, default=str)

        # 4. CollectionObject
        # Adm note (MUSIT NOTE linked to the object) → CO.remarks only.
        object_notes = obj_row.get("object_notes")
        adm_note = _trunc(object_notes, 4000) if object_notes else None

        musit_uuid = _trunc(obj_row.get("uuid"), 128)

        # Admin facts that have no field. Reg / Approved date stay on their fields;
        # the full Adm tab is the redundant ``admin`` object in text3.
        admin_text = _trunc(_admin_summary(obj_row), 4000)

        co = Collectionobject(
            catalognumber=_trunc(obj_row.get("identifier_string"), 32),
            guid=f"urn:oracle:{owner.lower()}:object:{object_id}"[:128],
            # MUSIT OBJECT_ATTRIBUTES.UUID — stored on reservedText (not uniqueIdentifier)
            # because many O-V objects share the same UUID (sibling sheets / media groups).
            reservedtext=musit_uuid,
            collectingevent=ce,
            collection=collection,
            collectionmemberid=int(collection.id),
            remarks=adm_note,
            text1=_trunc(obj_row.get("object_state"), 255),  # Object origin/state
            text2=_trunc(obj_row.get("project_name"), 255),  # Project
            text3=json_payload,
            text4=_trunc(obj_row.get("ex_herb"), 255),       # Ex Herbarium
            text5=_trunc(obj_row.get("voucher"), 255),       # Voucher
            text6=_trunc(obj_row.get("same_sheet_as"), 255), # Same sheet as
            text7=_trunc(obj_row.get("analysis_request"), 255), # Analysis request
            text8=admin_text,                                # Corr / approver / MUSIT editor only
            integer1=musit_object_number,
            altcatalognumber=_trunc(obj_row.get("artsobs_nr"), 32),
            countamt=obj_row.get("number_of_sheets"),
        )

        # MUSIT registration workflow flags → yesNo1/2/3/4 (Registered / Corrected / Approved / Withheld).
        co.yesno1 = _musit_bool(obj_row.get("is_reg"))
        co.yesno2 = _musit_bool(obj_row.get("is_corrected"))
        co.yesno3 = _musit_bool(obj_row.get("is_approved"))
        co.yesno4 = _musit_bool(obj_row.get("object_withheld"))

        # Registration date → catalogedDate; approval date → date1.
        reg_date = _coerce_date(obj_row.get("reg_date"))
        if reg_date is not None:
            co.catalogeddate = reg_date
            co.catalogeddateprecision = 1
        approved_date = _coerce_date(obj_row.get("approved_date"))
        if approved_date is not None:
            co.date1 = approved_date
            co.date1precision = 1

        # MUSIT REG_USER → Cataloger (SpecifyUser-linked Agent from migrate_users).
        cataloger = _resolve_cataloger_agent(reg_user, cataloger_cache)
        if cataloger is not None:
            co.cataloger = cataloger

        _apply_typification_co_field_updates(co, typification_co_updates)
        if config.parent_object_id is not None:
            _apply_entomology_object_fields(co, collection, obj_row)

        co.save()
        stats.co_created += 1
        if config.parent_object_id is not None:
            _attach_entomology_preparation(co, collection, obj_row)

        # 5. Determination(s) — one per MUSIT classification event (do not collapse
        # same-taxon events across different dates). Join fan-out within an event
        # is still deduped via determination_dedupe_key.
        seen_det_keys: set[tuple] = set()
        determination_agents: list[dict[str, Any]] = []
        taxontreedef_id = int(discipline.taxontreedef_id)
        latin_name_lineage_cache: dict[int, dict[str, Any]] = {}
        rank_item_cache: dict[int, dict[str, Any]] = {}
        institution = discipline.division.institution
        if literature_archive:
            stats.literature_archived += 1

        # Sort so the first processed event is the most recent (highest event_id).
        det_rows_all = [
            r
            for r in rows
            if r.get("class_event_id") is not None
            and (
                r.get("latin_name_id") is not None
                or r.get("adb_taxon_id") is not None
                or r.get("adb_latin_name_id") is not None
                or r.get("nhm_taxon_id") is not None
                or r.get("valid_classterm")
                or r.get("classterm")
            )
        ]
        if not det_rows_all:
            # No determination data; create a blank determination so the CO is valid.
            det = Determination.objects.create(
                collectionobject=co,
                iscurrent=True,
            )
            stats.determination_created += 1
        else:
            # Sort by class_event_id descending so the first we process is the most recent.
            def _det_sort_key(r: dict) -> int:
                v = r.get("class_event_id") or r.get("event_id") or 0
                try:
                    return -int(v)
                except (TypeError, ValueError):
                    return 0

            det_rows_sorted = sorted(det_rows_all, key=_det_sort_key)
            has_current = False

            for idx, dr in enumerate(det_rows_sorted):
                adb_taxon_id = dr.get("adb_taxon_id")
                adb_id = dr.get("adb_latin_name_id")
                ln_id = dr.get("latin_name_id")
                det_key = _determination_dedupe_key(dr)
                if det_key in seen_det_keys:
                    continue
                seen_det_keys.add(det_key)

                # Hybrids: keep formula + parent archive; do not link a parent species.
                hybrid_archive = _hybrid_archive_for_det_key(det_rows_all, det_key)
                is_hybrid = hybrid_archive is not None
                taxon = None
                created_nodes: list[dict[str, Any]] = []
                if is_hybrid:
                    stats.hybrid_determination += 1
                    _log(
                        "debug",
                        "object_id=%s catalog=%s hybrid determination class_event_id=%r "
                        "parents=%s — leaving taxon unset",
                        object_id,
                        obj_row.get("identifier_string"),
                        dr.get("class_event_id"),
                        len((hybrid_archive or {}).get("parents") or []),
                    )
                else:
                    taxon, created_nodes = _resolve_or_create_taxon(
                        oracle_cursor=oracle_cursor,
                        owner=owner,
                        latin_name_id=ln_id,
                        adb_taxon_id=adb_taxon_id,
                        adb_latin_name_id=adb_id,
                        nhm_taxon_id=dr.get("nhm_taxon_id"),
                        latin_name=dr.get("latin_name") or dr.get("valid_classterm") or dr.get("classterm"),
                        valid_classterm=dr.get("valid_classterm"),
                        full_name=dr.get("full_name"),
                        full_name_author=dr.get("full_name_author"),
                        taxontreedef_id=taxontreedef_id,
                        lineage_cache=latin_name_lineage_cache,
                        rank_item_cache=rank_item_cache,
                        object_id=object_id,
                        catalog_number=_trunc(obj_row.get("identifier_string"), 32),
                    )
                    if created_nodes:
                        _log(
                            "debug",
                            "object_id=%s catalog=%s fallback_debug=%s",
                            object_id,
                            obj_row.get("identifier_string"),
                            created_nodes[0],
                        )
                    if taxon is not None:
                        stats.taxon_matched += 1
                        if adb_taxon_id is None:
                            stats.taxon_fallback_matched += 1
                    else:
                        stats.taxon_unresolved += 1
                        fallback_debug = created_nodes[0] if created_nodes else {}
                        candidate_scores = fallback_debug.get("fallback_candidates", [])
                        _log(
                            "debug",
                            "object_id=%s catalog=%s unresolved taxon det_class_term_id=%r "
                            "det_latin_name_id=%r det_latin_name=%r probe=%r top_candidates=%s "
                            "adb_taxon_id=%r adb_latin_name_id=%r nhm_taxon_id=%r",
                            object_id,
                            obj_row.get("identifier_string"),
                            dr.get("class_term_id"),
                            dr.get("latin_name_id"),
                            dr.get("latin_name") or dr.get("valid_classterm") or dr.get("classterm"),
                            fallback_debug.get("fallback_probe"),
                            candidate_scores[:5],
                            adb_taxon_id,
                            adb_id,
                            dr.get("nhm_taxon_id"),
                        )
                        if len(stats.errors) < _MAX_ERRORS:
                            stats.errors.append(
                                f"object_id={object_id}: unresolved taxon "
                                f"(class_term_id={dr.get('class_term_id')!r}, "
                                f"latin_name_id={dr.get('latin_name_id')!r}, "
                                f"latin_name={dr.get('latin_name')!r}, "
                                f"valid_classterm={dr.get('valid_classterm')!r}, "
                                f"classterm={dr.get('classterm')!r}, "
                                f"probe={fallback_debug.get('fallback_probe')!r}, "
                                f"top_candidates={candidate_scores[:5]!r}, "
                                f"adb_taxon_id={adb_taxon_id!r}, "
                                f"adb_latin_name_id={adb_id!r}, nhm_taxon_id={dr.get('nhm_taxon_id')!r})"
                            )

                # Determiners: MUSIT roles on classification (determination) event(s).
                determiner_roles = _classification_determiner_roles_for_det_key(
                    det_rows_all, det_key, oracle_cursor, owner
                )
                det_date = _coerce_date(dr.get("class_from_date")) or _coerce_date(
                    dr.get("class_to_date")
                )
                det_datetime = _coerce_datetime_with_optional_time(
                    det_date, dr.get("class_time_as_text")
                )

                is_current = not has_current
                # MUSIT CLASSIFICATION_TERM.INFRASPES_NAME → text3;
                # TAXON_CATHEGORY.TAX_CATH_ABBREV (ssp./var./form./cv.) → text4.
                infraspes_name = _trunc(dr.get("infraspes_name"), 128)
                infraspes_rank = _trunc(
                    dr.get("infraspes_rank_abbrev") or dr.get("infraspes_rank_name"),
                    128,
                )
                sensu_addendum, _sensu_archived, _sensu_outlier = resolve_sensu_addendum(
                    dr.get("sensu_term")
                )
                # Keep the full hybrid formula (DB column is TEXT; do not 255-truncate).
                entered_name = _entered_taxon_name_for_determination(dr)
                hybrid_parents_text = (
                    _hybrid_parents_display(hybrid_archive.get("parents") or [])
                    if is_hybrid and hybrid_archive
                    else None
                )
                det = Determination(
                    collectionobject=co,
                    taxon=taxon,
                    iscurrent=is_current,
                    # MUSIT UI: Entered=ENTERED_CLASSTERM, Valid=CLASSTERM,
                    # Accepted=VALID_CLASSTERM (tree preferredTaxon in Specify).
                    text1=entered_name,
                    text2=_trunc(dr.get("classterm"), 65535),
                    text3=infraspes_name,
                    text4=infraspes_rank,
                    text5=hybrid_parents_text,
                    text6=_trunc(dr.get("class_time_as_text"), 128),
                    addendum=_trunc(sensu_addendum, 16),
                    yesno1=True if is_hybrid else None,
                    determineddate=det_datetime,
                    determineddateprecision=(1 if det_datetime is not None else None),
                )
                det.save()
                determiners_created, unresolved_det_actor_ids = _attach_determiners_to_determination(
                    owner=owner,
                    determination=det,
                    object_id=object_id,
                    stats=stats,
                    agent_cache=agent_cache,
                    determiner_roles=determiner_roles,
                )
                unresolved_det_names: list[str] = []
                if unresolved_det_actor_ids:
                    name_by_actor = _fetch_actor_display_names(
                        oracle_cursor, owner, unresolved_det_actor_ids
                    )
                    unresolved_det_names = [
                        name_by_actor.get(int(aid), f"ACTOR_ID={aid}")
                        for aid in unresolved_det_actor_ids
                    ]
                det_note = _trunc(_determination_remarks(dr), 4000)
                if det_note:
                    # Bypass ORM pre_save: only_one_determination_iscurrent bulk-updates
                    # iscurrent=False on *all* CO determinations when iscurrent=True.
                    Determination.objects.filter(pk=det.pk).update(remarks=det_note)
                    det.remarks = det_note
                agent_archive = _determination_agent_archive(
                    dr,
                    has_resolved_determiner=determiners_created > 0,
                    unresolved_determiner_names=unresolved_det_names,
                )
                if agent_archive:
                    determination_agents.append(agent_archive)
                if is_current:
                    has_current = True
                stats.determination_created += 1

        if determination_agents:
            json_body["determination_agents"] = determination_agents
            co.text3 = json.dumps(json_body, ensure_ascii=False, default=str)
            Collectionobject.objects.filter(pk=co.pk).update(text3=co.text3)

        _attach_type_publications(
            collection_object=co,
            type_info=literature_bundle.get("type_info") or [],
            institution=institution,
            collection_id=int(collection.id),
            stats=stats,
        )

        # 6. Upsert objectmap row
        upsert_objectmap_row(
            source_owner=owner.upper(),
            source_id=str(object_id),
            specify_co_id=int(co.id),
            specify_collection_id=int(collection.id),
            run_ts=run_ts,
            dry_run=False,
        )

    # 7. Media outside the atomic block so a long TIFF download/upload does not hold
    # MariaDB locks, and so CO progress is visible before attachments finish.
    if skip_media or dry_run:
        return
    media_group_ids = _media_group_ids_for_object(
        object_id=object_id,
        primary_group_id=obj_row.get("mediagruppe_enhets_id"),
        avbilder_by_object=avbilder_by_object or {},
        beskriver_by_object=beskriver_by_object,
    )
    if not media_group_ids:
        return
    _log(
        "info",
        "object_id=%s catalog=%s: attaching %s media group(s)",
        object_id,
        obj_row.get("identifier_string"),
        len(media_group_ids),
    )
    for ordinal, mgid in enumerate(media_group_ids, start=1):
        t_media = time.monotonic()
        try:
            _attach_media_to_collection_object(
                oracle_cursor=oracle_cursor,
                co=co,
                media_group_id=int(mgid),
                collection_name=str(collection.collectionname),
                object_withheld=obj_row.get("object_withheld"),
                ordinal=ordinal,
                dry_run=False,
                stats=stats,
                source_owner=owner.upper(),
                source_object_id=int(object_id),
            )
            _log(
                "info",
                "object_id=%s media %s/%s group=%s ok in %.1fs (att_ok=%s att_fail=%s)",
                object_id,
                ordinal,
                len(media_group_ids),
                mgid,
                time.monotonic() - t_media,
                stats.attachments_created,
                stats.attachments_failed,
            )
        except Exception as exc:  # noqa: BLE001
            stats.attachments_failed += 1
            _log(
                "warning",
                "object_id=%s mediagruppe_enhets_id=%s: media attachment migration failed "
                "after %.1fs: %s",
                object_id,
                mgid,
                time.monotonic() - t_media,
                exc,
            )


# ---------------------------------------------------------------------------
# Oracle fetch helpers
# ---------------------------------------------------------------------------


def _specimen_sql_parts(config: MusitDatasetConfig) -> dict[str, str]:
    """Column and FROM fragments for ``_SPECIMEN_SQL``.

    Botany schemas expose ``V_OBJECT_ATTRIBUTES`` plus ``OBJECT_STATE`` /
    ``OBJECT_WITHHELD`` / ``EX_HERB``. Entomology (``parent_object_id``) does
    not, and adds preparation, sex, method, and place extras.
    """
    schema = config.oracle_schema
    vascular_taxon = {
        "adb_latin_name_expr": "COALESCE(ln.adb_latin_name_id, labd.adb_latin_name) AS adb_latin_name_id",
        "adb_taxon_expr": "COALESCE(tx.adb_taxon_id, txv.adb_taxon_id) AS adb_taxon_id",
        "actor_id_expr": "erp.actor_id",
        "role_id_expr": "erp.role_id",
        "latinname_adb_join": (
            f"LEFT JOIN {schema}.latinname_adb labd\n"
            "      ON labd.latin_name_id = ln.latin_name_id"
        ),
        "classification_taxon_join": (
            f"LEFT JOIN {schema}.classification_taxon ctax\n"
            "      ON ctax.class_term_id = ct.class_term_id\n"
            f"    LEFT JOIN {schema}.taxon tx\n"
            "      ON REGEXP_LIKE(TRIM(ctax.tax_id), '^[0-9]+$')\n"
            "     AND tx.taxon_id = TO_NUMBER(TRIM(ctax.tax_id))"
        ),
        "event_role_actor_join": (
            f"LEFT JOIN {schema}.event_role_actor erp\n"
            "      ON erp.event_id = ce.event_id"
        ),
    }
    if config.parent_object_id is None:
        return {
            "object_from": f"{schema}.v_object_attributes voa",
            "object_withheld_expr": "oa.object_withheld",
            "object_state_expr": "oa.object_state",
            "ex_herb_expr": "oa.ex_herb",
            "collectiontype_expr": "ce.collectiontype_id",
            "extra_select": "",
            "extra_join": "",
            **vascular_taxon,
        }
    extra = f"""
, oa.barcode AS barcode
, oa.old_identifier_string AS old_identifier_string
, oa.slide_tube AS slide_tube
, oa.box_jar AS box_jar
, oa.preparation_type AS preparation_type
, (SELECT t.typeterm FROM {schema}.types t WHERE t.type_id = oa.preparation_type) AS preparation_name
, (SELECT a.actorname FROM {schema}.actor a WHERE a.actor_id = oa.object_owner) AS owner_name
, (SELECT cm.method_name
     FROM {schema}.collecting_method cm
    WHERE cm.collecting_method_id = ce.collecting_method_id) AS method_name
, (SELECT gs.sex FROM {schema}.v_gender_and_stage gs
    WHERE gs.object_id = voa.object_id FETCH FIRST 1 ROW ONLY) AS sex
, (SELECT gs.no_of_ind FROM {schema}.v_gender_and_stage gs
    WHERE gs.object_id = voa.object_id FETCH FIRST 1 ROW ONLY) AS no_of_ind
, (SELECT gs.estimated FROM {schema}.v_gender_and_stage gs
    WHERE gs.object_id = voa.object_id FETCH FIRST 1 ROW ONLY) AS sex_estimated
, (SELECT gs.life_stage FROM {schema}.v_gender_and_stage gs
    WHERE gs.object_id = voa.object_id FETCH FIRST 1 ROW ONLY) AS life_stage
, (SELECT eis.eis FROM {schema}.v_eis_place eis
    WHERE eis.place_id = por.place_id FETCH FIRST 1 ROW ONLY) AS eis_code
, (SELECT h.host_free_text FROM {schema}.v_host_place h
    WHERE h.place_id = por.place_id FETCH FIRST 1 ROW ONLY) AS host_text
, (SELECT e.ecology FROM {schema}.v_ecology_place e
    WHERE e.place_id = por.place_id FETCH FIRST 1 ROW ONLY) AS ecology_text
, (SELECT st.station_number FROM {schema}.v_station_place st
    WHERE st.place_id = por.place_id FETCH FIRST 1 ROW ONLY) AS station_number
, (SELECT r.region FROM {schema}.v_region_place r
    WHERE r.place_id = por.place_id FETCH FIRST 1 ROW ONLY) AS region_code
, (SELECT pa.sample FROM {schema}.v_placeattr_place pa
    WHERE pa.place_id = por.place_id FETCH FIRST 1 ROW ONLY) AS sample_text
, (SELECT pa.ship FROM {schema}.v_placeattr_place pa
    WHERE pa.place_id = por.place_id FETCH FIRST 1 ROW ONLY) AS ship_text
, (SELECT CASE r.roleterm WHEN 'Funnsted, usikker' THEN '1' ELSE '0' END
     FROM {schema}.roles r
    WHERE r.role_id = por.role_id) AS doubtful_place
, (SELECT ol.note_text FROM {schema}.v_orig_label_text ol
    WHERE ol.object_id = voa.object_id FETCH FIRST 1 ROW ONLY) AS original_label
, (SELECT le.legacy_data
     FROM {schema}.event_museum_object emo_leg
     JOIN {schema}.event ev_leg
       ON ev_leg.event_id = emo_leg.event_id AND ev_leg.event_type = 232
     JOIN {schema}.legacy_event le ON le.event_id = ev_leg.event_id
    WHERE emo_leg.object_id = voa.object_id
    FETCH FIRST 1 ROW ONLY) AS legacy_data
, (SELECT sub.identifier_string
     FROM {schema}.museum_object sub
    WHERE sub.object_id = mo.sub_collection_id) AS subcollection_code
"""
    return {
        "object_from": f"{schema}.museum_object voa",
        "object_withheld_expr": "NULL AS object_withheld",
        "object_state_expr": "NULL AS object_state",
        "ex_herb_expr": "NULL AS ex_herb",
        "collectiontype_expr": "ce.collectiontype_id",
        "extra_select": extra,
        "extra_join": "",
        # Entomology has no LATINNAME_ADB, CLASSIFICATION_TAXON, or EVENT_ROLE_ACTOR.
        # Scientific name id is LATIN_NAMES.ADB_LATIN_NAME_ID. TAXON.ADB_TAXON_ID
        # on the valid-latin-name join is the concept id. Collectors are read
        # later from EVENT_ROLE_PERSON_NAME.
        "adb_latin_name_expr": "ln.adb_latin_name_id AS adb_latin_name_id",
        "adb_taxon_expr": "txv.adb_taxon_id AS adb_taxon_id",
        "actor_id_expr": "NULL AS actor_id",
        "role_id_expr": "NULL AS role_id",
        "latinname_adb_join": "",
        "classification_taxon_join": "",
        "event_role_actor_join": "",
    }


def _identifier_num_filter_sql(config: MusitDatasetConfig) -> tuple[str, str, dict[str, int]]:
    """Return ``(join_sql, where_sql, binds)`` for an optional catalog-number series."""
    from flows.lib.musit_identifier_series import identifier_num_filter_sql

    return identifier_num_filter_sql(
        oracle_schema=config.oracle_schema,
        identifier_num_at_least=config.identifier_num_at_least,
        identifier_num_below=config.identifier_num_below,
    )


def _fetch_page_object_ids(
    oracle_cursor: Any,
    config: MusitDatasetConfig,
    *,
    after_id: int,
    batch: int,
) -> list[int]:
    """Fetch the next page of OBJECT_IDs strictly after ``after_id`` (keyset pagination)."""
    if config.parent_object_id is not None:
        sql = f"""
        SELECT voa.object_id
          FROM {config.oracle_schema}.museum_object voa
         WHERE voa.parent_object_id = :parent
           AND voa.museum_object_type = 29
           AND voa.object_id > :after_id
         ORDER BY voa.object_id
         FETCH NEXT :batch ROWS ONLY
        """
        oracle_cursor.execute(
            sql,
            {"parent": int(config.parent_object_id), "after_id": after_id, "batch": batch},
        )
        return [int(row[0]) for row in oracle_cursor.fetchall()]
    join_sql, where_sql, extra = _identifier_num_filter_sql(config)
    sql = f"""
    SELECT voa.object_id
      FROM {config.oracle_schema}.v_object_attributes voa
      {join_sql}
     WHERE voa.institutioncode = :icode
       AND voa.collectioncode  = :ccode
       AND voa.object_id > :after_id
       {where_sql}
     ORDER BY voa.object_id
     FETCH NEXT :batch ROWS ONLY
    """
    oracle_cursor.execute(
        sql,
        {
            "icode": config.institutioncode,
            "ccode": config.collectioncode,
            "after_id": after_id,
            "batch": batch,
            **extra,
        },
    )
    return [int(row[0]) for row in oracle_cursor.fetchall()]


def _fetch_specimen_rows(
    oracle_cursor: Any,
    config: MusitDatasetConfig,
    object_ids: list[int],
) -> list[dict]:
    if not object_ids:
        return []
    placeholders = ", ".join([":oid" + str(i) for i in range(len(object_ids))])
    sql = _SPECIMEN_SQL.format(
        schema=config.oracle_schema,
        placeholders=placeholders,
        **_specimen_sql_parts(config),
    )
    binds = {f"oid{i}": oid for i, oid in enumerate(object_ids)}
    oracle_cursor.execute(sql, binds)
    cols = [d[0].lower() for d in oracle_cursor.description]
    return [dict(zip(cols, row)) for row in oracle_cursor.fetchall()]


def _count_total_objects(oracle_cursor: Any, config: MusitDatasetConfig) -> int:
    if config.parent_object_id is not None:
        oracle_cursor.execute(
            f"""
            SELECT COUNT(*)
              FROM {config.oracle_schema}.museum_object voa
             WHERE voa.parent_object_id = :parent
               AND voa.museum_object_type = 29
            """,
            {"parent": int(config.parent_object_id)},
        )
        row = oracle_cursor.fetchone()
        return int(row[0]) if row else 0
    join_sql, where_sql, extra = _identifier_num_filter_sql(config)
    sql = f"""
    SELECT COUNT(*)
      FROM {config.oracle_schema}.v_object_attributes voa
      {join_sql}
     WHERE voa.institutioncode = :icode
       AND voa.collectioncode  = :ccode
       {where_sql}
    """
    oracle_cursor.execute(
        sql,
        {"icode": config.institutioncode, "ccode": config.collectioncode, **extra},
    )
    row = oracle_cursor.fetchone()
    return int(row[0]) if row else 0


def _assert_objects_in_identifier_series(
    oracle_cursor: Any,
    config: MusitDatasetConfig,
    object_ids: list[int],
) -> None:
    """Reject a single-record run whose catalog number is outside this dataset's series."""
    if config.identifier_num_at_least is None and config.identifier_num_below is None:
        return
    schema = config.oracle_schema
    for oid in object_ids:
        oracle_cursor.execute(
            f"SELECT identifier_num FROM {schema}.museum_object WHERE object_id = :oid",
            {"oid": int(oid)},
        )
        row = oracle_cursor.fetchone()
        num = None if row is None or row[0] is None else int(row[0])
        if config.identifier_num_at_least is not None and (
            num is None or num < int(config.identifier_num_at_least)
        ):
            raise RuntimeError(
                f"object_id={oid} identifier_num={num} is below "
                f"{config.identifier_num_at_least} for collection "
                f"{config.specify_collection_code}"
            )
        if (
            config.identifier_num_below is not None
            and num is not None
            and num >= int(config.identifier_num_below)
        ):
            raise RuntimeError(
                f"object_id={oid} identifier_num={num} is not below "
                f"{config.identifier_num_below} for collection "
                f"{config.specify_collection_code}"
            )


# ---------------------------------------------------------------------------
# Context: resolve Specify Collection + Discipline
# ---------------------------------------------------------------------------


@dataclass
class _SpecifyContext:
    collection: Any
    discipline: Any


def _resolve_specify_context(config: MusitDatasetConfig) -> _SpecifyContext:
    from specifyweb.specify.models import Collection, Discipline

    collection = Collection.objects.filter(code__iexact=config.specify_collection_code).first()
    if collection is None:
        raise RuntimeError(
            f"Specify Collection with code={config.specify_collection_code!r} not found. "
            "Run sync_specify_structure_flow first."
        )
    discipline = Discipline.objects.filter(
        name__iexact=config.specify_discipline_name
    ).order_by("id").first()
    if discipline is None:
        raise RuntimeError(
            f"Specify Discipline with name={config.specify_discipline_name!r} not found."
        )
    return _SpecifyContext(collection=collection, discipline=discipline)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def load_musit_dataset(
    config: MusitDatasetConfig,
    *,
    oracle_cursor: Any,
    dry_run: bool,
    limit: int | None = None,
    only_catalog: str | None = None,
    only_object_id: int | None = None,
    page_size: int = 1000,
    run_ts: str,
    skip_media: bool = False,
) -> DatasetLoadStats:
    """Stream Oracle MUSIT objects into Specify for the given dataset config.

    Args:
        config:       Dataset identity (schema, filter codes, target collection).
        oracle_cursor: Open Oracle cursor (caller manages connection lifecycle).
        dry_run:      When True, resolve and count but do not write to Specify or bridge tables.
        limit:        Stop after this many objects (for test runs with time estimates).
        only_catalog: Migrate a single specimen by MUSIT catalog number (e.g. ``O-V-398038``).
        only_object_id: Migrate a single specimen by Oracle ``OBJECT_ID``.
        page_size:    Number of OBJECT_IDs per Oracle page.
        run_ts:       ISO timestamp string stamped on all bridge table rows.
        skip_media:   When True, skip Unimus download / asset-server upload (CO/CE/Det only).

    Returns:
        ``DatasetLoadStats`` with counters and (when ``limit`` is set) a time estimate.
    """
    from flows.lib.migration_oracle_objectmap import (
        ensure_objectmap_table,
        filter_already_migrated_object_ids,
    )
    from flows.lib.migration_oracle_placemap import ensure_placemap_table

    if only_catalog and only_object_id is not None:
        raise ValueError("Specify only one of only_catalog or only_object_id")

    stats = DatasetLoadStats()
    t0 = time.monotonic()

    ctx = _resolve_specify_context(config)
    collection = ctx.collection
    discipline = ctx.discipline

    single_shot = only_catalog is not None or only_object_id is not None
    pinned_object_ids: list[int] = []
    if single_shot:
        pinned_object_ids = resolve_musit_object_ids(
            oracle_cursor,
            oracle_schema=config.oracle_schema,
            institutioncode=config.institutioncode,
            collectioncode=config.collectioncode,
            catalog_number=only_catalog,
            object_id=only_object_id,
            parent_object_id=config.parent_object_id,
        )
        _assert_objects_in_identifier_series(oracle_cursor, config, pinned_object_ids)

    _log(
        "info",
        "load_musit_dataset | collection=%s discipline=%s dry_run=%s limit=%s"
        " only_catalog=%s only_object_id=%s skip_media=%s",
        config.specify_collection_code,
        config.specify_discipline_name,
        dry_run,
        limit,
        only_catalog,
        only_object_id,
        skip_media,
    )
    if single_shot:
        _log(
            "info",
            "load_musit_dataset | single-record mode: object_ids=%s",
            pinned_object_ids,
        )

    ensure_objectmap_table(dry_run=dry_run)
    ensure_placemap_table(dry_run=dry_run)

    agent_cache: dict[int, int] = {}
    cataloger_cache: dict[str, int] = {}
    if not dry_run:
        _log("info", "load_musit_dataset | loading Agent cache for schema=%s …",
             config.oracle_schema.upper())
        t_agents = time.monotonic()
        agent_cache = _load_musit_agent_cache(config.oracle_schema)
        cataloger_cache = _load_cataloger_agent_cache()
        _log(
            "info",
            "load_musit_dataset | Agent cache ready: %s actors, %s cataloger logins in %.1fs",
            len(agent_cache),
            len(cataloger_cache),
            time.monotonic() - t_agents,
        )

    total_oracle = len(pinned_object_ids) if single_shot else _count_total_objects(oracle_cursor, config)
    _log("info", "load_musit_dataset | total Oracle objects for filter: %s", total_oracle)

    museum_object_tabell_id = _resolve_museum_object_tabell_id(
        oracle_cursor, config.oracle_schema
    )
    _log(
        "info",
        "load_musit_dataset | MUSEUM_OBJECT TABELL_ID=%s for schema %s",
        museum_object_tabell_id,
        config.oracle_schema,
    )

    # In-memory locality cache: (discipline_id, place_id) → specify locality pk
    locality_cache: dict[tuple[int, int], int] = {}
    geography_maps_cache: dict[str, Any] = {}
    total_seen = 0          # Oracle objects visited (including skipped)
    total_processed = 0     # New objects written this run
    last_progress_at = 0

    after_id = 0
    while True:
        # Periodic Django connection refresh (long-running flow protection).
        if total_seen > 0 and total_seen % 5000 == 0:
            close_old_connections()

        if single_shot:
            page_ids = pinned_object_ids
        else:
            page_ids = _fetch_page_object_ids(
                oracle_cursor, config, after_id=after_id, batch=page_size,
            )
            if not page_ids:
                break
            after_id = page_ids[-1]
        total_seen += len(page_ids)

        # Batch idempotency check before fetching heavy Oracle joins.
        already_on_page: set[int] = set()
        if not dry_run:
            already_on_page = filter_already_migrated_object_ids(
                source_owner=config.oracle_schema.upper(),
                object_ids=page_ids,
                specify_collection_id=int(collection.id),
                run_ts=run_ts,
            )
        stats.co_skipped += len(already_on_page)
        ids_to_process = [oid for oid in page_ids if oid not in already_on_page]

        # Fetch full specimen rows for pending objects only (one round-trip per page).
        if ids_to_process:
            specimen_rows = _fetch_specimen_rows(oracle_cursor, config, ids_to_process)
            grouped = _group_rows_by_object_id(specimen_rows)
            avbilder_by_object = _fetch_avbilder_media_groups_for_objects(
                oracle_cursor,
                museum_object_tabell_id=museum_object_tabell_id,
                object_ids=ids_to_process,
            )
            beskriver_by_object = _fetch_beskriver_media_groups_for_objects(
                oracle_cursor,
                museum_object_tabell_id=museum_object_tabell_id,
                object_ids=ids_to_process,
            )
            literature_by_object = _fetch_literature_for_objects(
                oracle_cursor,
                config.oracle_schema,
                ids_to_process,
                batch_size=_SPECIMEN_BATCH,
            )
            typification_meta_by_object = _fetch_typification_meta_for_objects(
                oracle_cursor,
                config.oracle_schema,
                ids_to_process,
                batch_size=_SPECIMEN_BATCH,
            )
        else:
            grouped = {}
            avbilder_by_object = {}
            beskriver_by_object = {}
            literature_by_object = {}
            typification_meta_by_object = {}

        for oid in ids_to_process:
            rows = grouped.get(oid)
            if not rows:
                # Object visible in V_OBJECT_ATTRIBUTES but no rows in join — skip.
                _log("debug", "object_id=%s: no specimen rows returned; skipping", oid)
                continue

            _write_one_object(
                object_id=oid,
                rows=rows,
                config=config,
                collection=collection,
                discipline=discipline,
                oracle_cursor=oracle_cursor,
                run_ts=run_ts,
                dry_run=dry_run,
                locality_cache=locality_cache,
                stats=stats,
                avbilder_by_object=avbilder_by_object,
                beskriver_by_object=beskriver_by_object,
                agent_cache=agent_cache,
                geography_maps_cache=geography_maps_cache,
                skip_media=skip_media,
                literature_by_object=literature_by_object,
                typification_meta_by_object=typification_meta_by_object,
                cataloger_cache=cataloger_cache,
            )

            total_processed += 1

            should_log = (
                total_processed <= _PROGRESS_ALWAYS_FIRST_N
                or total_processed % _PROGRESS_EVERY == 0
                or (total_seen - last_progress_at) >= _PROGRESS_EVERY
            )
            if should_log:
                last_progress_at = total_seen
                elapsed = time.monotonic() - t0
                pct = 100.0 * total_seen / total_oracle if total_oracle else 0.0
                rate = total_processed / elapsed if elapsed > 0 else 0.0
                _log(
                    "info",
                    "load_musit_dataset | %s/%s (%.1f%%) co=%s skipped=%s ce=%s loc_new=%s det=%s"
                    " hybrid=%s taxon_ok=%s taxon_fallback=%s taxon_unresolved=%s agent_ok=%s"
                    " att_ok=%s att_fail=%s err=%s rate=%.2f/s elapsed=%s",
                    total_seen,
                    total_oracle,
                    pct,
                    stats.co_created,
                    stats.co_skipped,
                    stats.ce_created,
                    stats.locality_created,
                    stats.determination_created,
                    stats.hybrid_determination,
                    stats.taxon_matched,
                    stats.taxon_fallback_matched,
                    stats.taxon_unresolved,
                    stats.agent_matched,
                    stats.attachments_created,
                    stats.attachments_failed,
                    len(stats.errors),
                    rate,
                    _format_duration(elapsed),
                )

            if limit is not None and total_processed >= limit:
                elapsed = time.monotonic() - t0
                rate = total_processed / elapsed if elapsed > 0 else 0.0
                estimate_s = (total_oracle / rate) if rate > 0 else None
                stats.estimate_total_s = estimate_s
                _log(
                    "info",
                    "load_musit_dataset | limit=%s reached after %s (%.2f obj/s) — "
                    "estimated full migration: %s",
                    limit,
                    _format_duration(elapsed),
                    rate,
                    _format_duration(estimate_s) if estimate_s else "unknown",
                )
                stats.elapsed_s = elapsed
                return stats

        if single_shot:
            break
        if len(page_ids) < page_size:
            break  # last page

    stats.elapsed_s = time.monotonic() - t0
    _log(
        "info",
        "load_musit_dataset | done seen=%s migrated=%s co=%s ce=%s loc_new=%s det=%s"
        " hybrid=%s taxon_ok=%s agent_ok=%s skipped=%s err=%s elapsed=%s",
        total_seen,
        total_processed,
        stats.co_created,
        stats.ce_created,
        stats.locality_created,
        stats.determination_created,
        stats.hybrid_determination,
        stats.taxon_matched,
        stats.agent_matched,
        stats.co_skipped,
        len(stats.errors),
        _format_duration(stats.elapsed_s),
    )
    return stats

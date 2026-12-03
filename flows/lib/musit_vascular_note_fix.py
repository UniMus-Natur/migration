"""Rewrite note fields on specimens that are already in Specify.

Collectors note, Adm note, and the determination note are set from Oracle and
nothing else. The full Adm tab, a copy of the notes, and determiner names that
never became a Determiner row are merged into the existing ``text3`` JSON.
``text8`` keeps only the admin facts that have no field of their own.

One Specify collection per run. Does not rebuild specimens.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from flows.lib.musit_determination_relink import determination_slots
from flows.lib.musit_determination_remarks import (
    determination_agent_archive,
    determination_remarks,
)
from flows.lib.musit_record_archive import admin_archive, admin_summary, note_archive

_PAGE = 200
_MAX_ERRORS = 50
_MAX_EXAMPLES = 20
_FIELD_LIMIT = 4000
_SCHEMA_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_EVENT_GUID_RE = re.compile(r":event:(?P<event_id>\d+)$")
_COLLECTOR_MARKER = "; Collector: "


@dataclass
class NoteFixStats:
    objects_seen: int = 0
    objects_missing: int = 0
    objects_updated: int = 0
    objects_unchanged: int = 0
    objects_unpaired: int = 0
    adm_notes_updated: int = 0
    collectors_notes_updated: int = 0
    determination_notes_updated: int = 0
    admin_lines_updated: int = 0
    json_updated: int = 0
    errors: list[str] = field(default_factory=list)
    examples: list[dict[str, Any]] = field(default_factory=list)
    elapsed_s: float = 0.0


@dataclass(frozen=True)
class NoteFixPlan:
    adm_note: str | None
    collectors_note: str | None
    admin_line: str | None
    text3: str
    determination_notes: tuple[tuple[int, str | None], ...]
    unpaired: bool


def _plain(value: Any) -> str | None:
    if value is None:
        return None
    read = getattr(value, "read", None)
    if callable(read):
        value = read()
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _trunc(value: str | None, limit: int = _FIELD_LIMIT) -> str | None:
    if value is None:
        return None
    return value[:limit]


def _schema(name: str) -> str:
    schema = str(name).strip().upper()
    if not _SCHEMA_RE.match(schema):
        raise ValueError(f"Unsafe Oracle schema name: {name!r}")
    return schema


def _parse_json_object(text: str | None) -> dict[str, Any]:
    if text is None or not str(text).strip():
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {"previous_text3": text}
    if isinstance(parsed, dict):
        return parsed
    return {"previous_text3": parsed}


def collecting_event_id_for_fix(text3: str | None, guid: str | None) -> int | None:
    """Event id the loader stored, preferring the JSON selection over the GUID."""
    body = _parse_json_object(text3)
    if "selected_locality_source" in body:
        event_id = (body.get("selected_locality_source") or {}).get("event_id")
        if event_id is None:
            return None
        try:
            return int(event_id)
        except (TypeError, ValueError):
            return None
    if not guid:
        return None
    match = _EVENT_GUID_RE.search(str(guid).strip())
    if match is None:
        return None
    return int(match.group("event_id"))


def salvage_collector_fallback(remarks: str | None) -> str | None:
    """Pull the old ``Collector: …`` suffix out of a mixed collectors note."""
    text = _plain(remarks)
    if text is None:
        return None
    if text.startswith("Collector: "):
        return text[len("Collector: ") :].strip() or None
    index = text.rfind(_COLLECTOR_MARKER)
    if index < 0:
        return None
    return text[index + len(_COLLECTOR_MARKER) :].strip() or None


def merge_note_fix_json(
    existing: str | None,
    *,
    admin: dict[str, str],
    notes: dict[str, Any],
    determination_agents: list[dict[str, Any]],
    salvaged_collectors: str | None,
) -> str:
    """Merge this fix into the archive without dropping the rest of the JSON."""
    body = _parse_json_object(existing)
    if admin:
        body["admin"] = admin
    else:
        body.pop("admin", None)
    if notes:
        body["notes"] = notes
    else:
        body.pop("notes", None)
    if determination_agents:
        body["determination_agents"] = determination_agents
    else:
        body.pop("determination_agents", None)
    if salvaged_collectors and not _plain(body.get("unresolved_collectors")):
        body["unresolved_collectors"] = salvaged_collectors
    return json.dumps(body, ensure_ascii=False, default=str)


def plan_note_fix(
    *,
    text3: str | None,
    ce_remarks: str | None,
    object_row: dict[str, Any],
    collecting_note: str | None,
    classification_rows: list[dict[str, Any]],
    determinations: list[dict[str, Any]],
    actors_by_event: dict[int, list[int]],
    agent_ids: set[int],
    actor_names: dict[int, str],
) -> NoteFixPlan:
    """Desired note fields for one specimen. Does not touch Specify."""
    slots = determination_slots(classification_rows)
    agents: list[dict[str, Any]] = []
    for slot in slots:
        row = slot["row"]
        try:
            event_id = int(row["class_event_id"])
        except (TypeError, ValueError):
            event_id = None
        actor_ids = actors_by_event.get(event_id, []) if event_id is not None else []
        unresolved_ids = [actor_id for actor_id in actor_ids if actor_id not in agent_ids]
        unresolved_names = [
            actor_names.get(actor_id) or f"ACTOR_ID={actor_id}" for actor_id in unresolved_ids
        ]
        archive = determination_agent_archive(
            row,
            has_resolved_determiner=any(actor_id in agent_ids for actor_id in actor_ids),
            unresolved_determiner_names=unresolved_names,
        )
        if archive:
            agents.append(archive)

    if not slots and len(determinations) == 1:
        paired = ((int(determinations[0]["id"]), None),)
        unpaired = False
    elif len(slots) == len(determinations):
        paired = tuple(
            (int(det["id"]), _trunc(determination_remarks(slot["row"])))
            for slot, det in zip(slots, determinations)
        )
        unpaired = False
    else:
        paired = ()
        unpaired = True

    notes = note_archive(
        classification_rows,
        object_row,
        {"event_notes": collecting_note},
    )
    text = merge_note_fix_json(
        text3,
        admin=admin_archive(object_row),
        notes=notes,
        determination_agents=agents,
        salvaged_collectors=salvage_collector_fallback(ce_remarks),
    )
    return NoteFixPlan(
        adm_note=_trunc(_plain(object_row.get("object_notes"))),
        collectors_note=_trunc(_plain(collecting_note)),
        admin_line=_trunc(admin_summary(object_row)),
        text3=text,
        determination_notes=paired,
        unpaired=unpaired,
    )


def _log(level: str, msg: str, *args: Any) -> None:
    import logging

    try:
        from prefect import get_run_logger

        getattr(get_run_logger(), level)(msg, *args)
    except Exception:
        getattr(logging.getLogger(__name__), level)(msg, *args)


def _note_error(stats: NoteFixStats, message: str) -> None:
    if len(stats.errors) < _MAX_ERRORS:
        stats.errors.append(message)


def _note_example(stats: NoteFixStats, example: dict[str, Any]) -> None:
    if len(stats.examples) < _MAX_EXAMPLES:
        stats.examples.append(example)


def _oracle_in(ids: list[int], prefix: str) -> tuple[str, dict[str, int]]:
    binds = {f"{prefix}{i}": int(value) for i, value in enumerate(ids)}
    placeholders = ", ".join(f":{prefix}{i}" for i in range(len(ids)))
    return placeholders, binds


def _rows(cursor: Any) -> list[dict[str, Any]]:
    cols = [desc[0].lower() for desc in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def _fetch_object_rows(cursor: Any, schema: str, object_ids: list[int]) -> dict[int, dict[str, Any]]:
    placeholders, binds = _oracle_in(object_ids, "oid")
    cursor.execute(
        f"""
        SELECT oa.object_id,
               oa.reg_user,
               oa.korr_user,
               oa.approve_user,
               oa.last_modified_by,
               oa.reg_date,
               oa.korr_date,
               oa.approved_date,
               oa.last_modified,
               oa.is_reg,
               oa.is_corrected,
               oa.is_approved,
               mon.object_notes
          FROM {schema}.object_attributes oa
          LEFT JOIN (
            SELECT mon_in.object_id,
                   LISTAGG(n_in.note_text, '; ')
                     WITHIN GROUP (ORDER BY mon_in.museum_object_note_id) AS object_notes
              FROM {schema}.museum_object_note mon_in
              JOIN {schema}.note n_in
                ON n_in.note_id = mon_in.note_id
             WHERE mon_in.object_id IN ({placeholders})
             GROUP BY mon_in.object_id
          ) mon
            ON mon.object_id = oa.object_id
         WHERE oa.object_id IN ({placeholders})
        """,
        binds,
    )
    out: dict[int, dict[str, Any]] = {}
    for row in _rows(cursor):
        object_id = row.get("object_id")
        if object_id is None:
            continue
        row["object_notes"] = _plain(row.get("object_notes"))
        out[int(object_id)] = row
    return out


def _fetch_event_notes(cursor: Any, schema: str, event_ids: list[int]) -> dict[int, str]:
    out: dict[int, str] = {}
    unique = list(dict.fromkeys(int(event_id) for event_id in event_ids))
    for start in range(0, len(unique), 500):
        chunk = unique[start : start + 500]
        placeholders, binds = _oracle_in(chunk, "eid")
        cursor.execute(
            f"""
            SELECT en_in.event_id,
                   LISTAGG(n_in.note_text, '; ')
                     WITHIN GROUP (ORDER BY en_in.event_note_id) AS event_notes
              FROM {schema}.event_note en_in
              JOIN {schema}.note n_in
                ON n_in.note_id = en_in.note_id
             WHERE en_in.event_id IN ({placeholders})
             GROUP BY en_in.event_id
            """,
            binds,
        )
        for row in _rows(cursor):
            note = _plain(row.get("event_notes"))
            if note and row.get("event_id") is not None:
                out[int(row["event_id"])] = note
    return out


def _fetch_classification_rows(
    cursor: Any, schema: str, object_ids: list[int]
) -> dict[int, list[dict[str, Any]]]:
    placeholders, binds = _oracle_in(object_ids, "oid")
    cursor.execute(
        f"""
        SELECT emo.object_id,
               cte.event_id AS class_event_id,
               ct.class_term_id,
               ct.classterm,
               ct.entered_classterm,
               ct.valid_classterm,
               cts.from_date AS class_from_date,
               cts.to_date AS class_to_date,
               cts.time_as_text AS class_time_as_text,
               cte.detname_orig,
               cte.agg_personnames AS det_agg_personnames,
               ctl.precision_code,
               ctl.relation_type,
               ln.latin_name_id,
               ln.latin_name,
               ln.full_name,
               ln.full_name_author,
               ln.nhm_taxon_id,
               COALESCE(ln.adb_latin_name_id, labd.adb_latin_name) AS adb_latin_name_id,
               txv.adb_taxon_id AS adb_taxon_id
          FROM {schema}.event_museum_object emo
          JOIN {schema}.classification_event cte
            ON cte.event_id = emo.event_id
          LEFT JOIN {schema}.event cev
            ON cev.event_id = cte.event_id
          LEFT JOIN {schema}.timespan cts
            ON cts.timespan_id = cev.timespan_id
          LEFT JOIN {schema}.classification_term ct
            ON ct.class_term_id = cte.class_term_id
          LEFT JOIN {schema}.classterm_latin_name ctl
            ON ctl.classterm_id = ct.class_term_id
          LEFT JOIN {schema}.latin_names ln
            ON ln.latin_name_id = ctl.latin_name_id
          LEFT JOIN {schema}.latinname_adb labd
            ON labd.latin_name_id = ln.latin_name_id
          LEFT JOIN {schema}.taxon txv
            ON txv.valid_latin_name_id = ln.latin_name_id
         WHERE emo.object_id IN ({placeholders})
         ORDER BY emo.object_id, cte.event_id, ln.latin_name_id
        """,
        binds,
    )
    grouped: dict[int, list[dict[str, Any]]] = {int(oid): [] for oid in object_ids}
    for row in _rows(cursor):
        object_id = row.get("object_id")
        if object_id is None:
            continue
        grouped.setdefault(int(object_id), []).append(row)
    return grouped


def _fetch_determiner_actors(
    cursor: Any, schema: str, event_ids: list[int]
) -> dict[int, list[int]]:
    grouped: dict[int, list[int]] = {}
    seen: dict[int, set[int]] = {}
    unique = list(dict.fromkeys(int(event_id) for event_id in event_ids))
    for start in range(0, len(unique), 500):
        chunk = unique[start : start + 500]
        placeholders, binds = _oracle_in(chunk, "eid")
        cursor.execute(
            f"""
            SELECT erpn.event_id, pn.actor_id
              FROM {schema}.event_role_person_name erpn
              JOIN {schema}.person_name pn
                ON pn.person_name_id = erpn.person_name_id
              JOIN {schema}.roles r
                ON r.role_id = erpn.role_id
             WHERE erpn.event_id IN ({placeholders})
               AND pn.actor_id IS NOT NULL
               AND UPPER(r.roleterm) IN ('DET', 'DETSCR')
             ORDER BY erpn.event_id,
                      erpn.sorting_sequence NULLS LAST,
                      erpn.event_person_name_role_id
            """,
            binds,
        )
        for event_id, actor_id in cursor.fetchall():
            if event_id is None or actor_id is None:
                continue
            eid = int(event_id)
            aid = int(actor_id)
            used = seen.setdefault(eid, set())
            if aid in used:
                continue
            used.add(aid)
            grouped.setdefault(eid, []).append(aid)
    return grouped


def _json_equal(left: str | None, right: str | None) -> bool:
    return _parse_json_object(left) == _parse_json_object(right)


def fix_vascular_notes(
    config: Any,
    *,
    oracle_cursor: Any,
    dry_run: bool,
    limit: int | None = None,
    only_object_ids: list[int] | None = None,
) -> NoteFixStats:
    """Rewrite note fields for objects already migrated into ``config``."""
    from django.db import transaction
    from django.db.models import F, Value
    from django.db.models.functions import Coalesce
    from django.utils import timezone

    from specifyweb.specify.models import Collectingevent, Collectionobject, Determination

    from flows.lib.migration_oracle_objectmap import (
        ensure_objectmap_table,
        objectmap_rows_for_ids,
        page_objectmap_rows,
    )
    from flows.lib.musit_dataset_loader import _load_musit_agent_cache, _resolve_specify_context
    from flows.lib.musit_determiner_actors import fetch_actor_display_names

    stats = NoteFixStats()
    started = time.monotonic()
    schema = _schema(config.oracle_schema)
    ensure_objectmap_table(dry_run=False)
    collection_id = int(_resolve_specify_context(config).collection.id)
    owner = schema
    agent_cache = _load_musit_agent_cache(owner)
    agent_ids = set(agent_cache)
    now = timezone.now()

    def consume(pairs: list[tuple[int, int]]) -> None:
        if not pairs:
            return
        object_ids = [object_id for object_id, _co_id in pairs]
        co_ids = [co_id for _object_id, co_id in pairs]
        try:
            object_rows = _fetch_object_rows(oracle_cursor, schema, object_ids)
            classification = _fetch_classification_rows(oracle_cursor, schema, object_ids)
        except Exception as exc:  # noqa: BLE001 — one bad page should not abort the collection
            _note_error(stats, f"oracle page starting {object_ids[0]}: {exc}")
            stats.objects_seen += len(pairs)
            return

        cos = {
            int(row["id"]): row
            for row in Collectionobject.objects.filter(id__in=co_ids).values(
                "id", "catalognumber", "remarks", "text3", "text8", "collectingevent_id"
            )
        }
        ce_ids = [
            int(row["collectingevent_id"])
            for row in cos.values()
            if row["collectingevent_id"] is not None
        ]
        events = {
            int(row["id"]): row
            for row in Collectingevent.objects.filter(id__in=ce_ids).values("id", "guid", "remarks")
        }
        determinations: dict[int, list[dict[str, Any]]] = {}
        for det in (
            Determination.objects.filter(collectionobject_id__in=co_ids)
            .order_by("collectionobject_id", "id")
            .values("id", "collectionobject_id", "remarks")
        ):
            determinations.setdefault(int(det["collectionobject_id"]), []).append(det)

        event_ids: list[int] = []
        for object_id, co_id in pairs:
            co = cos.get(co_id)
            if co is None:
                continue
            event_id = collecting_event_id_for_fix(co["text3"], None)
            ce = events.get(int(co["collectingevent_id"])) if co["collectingevent_id"] else None
            if event_id is None and ce is not None:
                event_id = collecting_event_id_for_fix(co["text3"], ce["guid"])
            if event_id is not None:
                event_ids.append(event_id)
            for row in classification.get(object_id, []):
                class_event_id = row.get("class_event_id")
                if class_event_id is not None:
                    event_ids.append(int(class_event_id))
        try:
            notes_by_event = _fetch_event_notes(oracle_cursor, schema, event_ids)
            actors_by_event = _fetch_determiner_actors(oracle_cursor, schema, event_ids)
        except Exception as exc:  # noqa: BLE001
            _note_error(stats, f"oracle notes page starting {object_ids[0]}: {exc}")
            stats.objects_seen += len(pairs)
            return

        unresolved_actor_ids = [
            actor_id
            for actor_ids in actors_by_event.values()
            for actor_id in actor_ids
            if actor_id not in agent_ids
        ]
        actor_names = fetch_actor_display_names(oracle_cursor, schema, unresolved_actor_ids)

        co_updates: list[tuple[int, dict[str, Any]]] = []
        ce_updates: list[tuple[int, str | None]] = []
        det_updates: list[tuple[int, str | None]] = []

        for object_id, co_id in pairs:
            stats.objects_seen += 1
            co = cos.get(co_id)
            if co is None:
                stats.objects_missing += 1
                _note_error(stats, f"object_id={object_id} co_id={co_id} is missing in Specify")
                continue
            if object_id not in object_rows:
                stats.objects_missing += 1
                _note_error(
                    stats,
                    f"object_id={object_id} catalog={co['catalognumber']} has no Oracle object row",
                )
                continue
            object_row = object_rows[object_id]
            class_rows = classification.get(object_id, [])
            for row in class_rows:
                class_event_id = row.get("class_event_id")
                if class_event_id is not None:
                    row["event_notes"] = notes_by_event.get(int(class_event_id))
            ce = events.get(int(co["collectingevent_id"])) if co["collectingevent_id"] else None
            event_id = collecting_event_id_for_fix(
                co["text3"], ce["guid"] if ce is not None else None
            )
            collecting_note = notes_by_event.get(event_id) if event_id is not None else None
            plan = plan_note_fix(
                text3=co["text3"],
                ce_remarks=ce["remarks"] if ce is not None else None,
                object_row=object_row,
                collecting_note=collecting_note,
                classification_rows=class_rows,
                determinations=determinations.get(co_id, []),
                actors_by_event=actors_by_event,
                agent_ids=agent_ids,
                actor_names=actor_names,
            )
            if plan.unpaired:
                stats.objects_unpaired += 1
                _note_error(
                    stats,
                    f"object_id={object_id} catalog={co['catalognumber']}: "
                    "determination count does not match Oracle, notes left as they are",
                )

            changed: list[str] = []
            co_fields: dict[str, Any] = {}
            if _plain(co["remarks"]) != plan.adm_note:
                co_fields["remarks"] = plan.adm_note
                stats.adm_notes_updated += 1
                changed.append("adm_note")
            if _plain(co["text8"]) != plan.admin_line:
                co_fields["text8"] = plan.admin_line
                stats.admin_lines_updated += 1
                changed.append("administrative")
            if not _json_equal(co["text3"], plan.text3):
                co_fields["text3"] = plan.text3
                stats.json_updated += 1
                changed.append("json")
            if co_fields:
                co_updates.append((co_id, co_fields))
            if ce is not None and _plain(ce["remarks"]) != plan.collectors_note:
                ce_updates.append((int(ce["id"]), plan.collectors_note))
                stats.collectors_notes_updated += 1
                changed.append("collectors_note")
            for det_id, note in plan.determination_notes:
                current = next(
                    (det["remarks"] for det in determinations.get(co_id, []) if int(det["id"]) == det_id),
                    None,
                )
                if _plain(current) != note:
                    det_updates.append((det_id, note))
                    stats.determination_notes_updated += 1
                    changed.append("determination_note")
            if changed:
                stats.objects_updated += 1
                _note_example(
                    stats,
                    {
                        "catalog": co["catalognumber"],
                        "object_id": object_id,
                        "fields": changed,
                    },
                )
            else:
                stats.objects_unchanged += 1

        if dry_run:
            return
        with transaction.atomic():
            for co_id, co_fields in co_updates:
                Collectionobject.objects.filter(pk=co_id).update(
                    **co_fields,
                    version=Coalesce(F("version"), Value(0)) + 1,
                    timestampmodified=now,
                )
            for ce_id, remarks in ce_updates:
                Collectingevent.objects.filter(pk=ce_id).update(
                    remarks=remarks,
                    version=Coalesce(F("version"), Value(0)) + 1,
                    timestampmodified=now,
                )
            for det_id, remarks in det_updates:
                Determination.objects.filter(pk=det_id).update(
                    remarks=remarks,
                    version=Coalesce(F("version"), Value(0)) + 1,
                    timestampmodified=now,
                )

    if only_object_ids is not None:
        wanted = [int(oid) for oid in only_object_ids]
        found = {
            object_id: co_id
            for object_id, co_id in objectmap_rows_for_ids(
                source_owner=owner,
                specify_collection_id=collection_id,
                object_ids=wanted,
            )
        }
        pairs = []
        for object_id in wanted:
            co_id = found.get(object_id)
            if co_id is None:
                stats.objects_missing += 1
                _note_error(stats, f"object_id={object_id} is not in the object map")
                continue
            pairs.append((object_id, co_id))
        consume(pairs[: limit if limit is not None else None])
    else:
        after = 0
        remaining = limit
        pages = 0
        while remaining is None or remaining > 0:
            page = remaining if remaining is not None else _PAGE
            batch = page_objectmap_rows(
                source_owner=owner,
                specify_collection_id=collection_id,
                after_object_id=after,
                limit=min(_PAGE, page),
            )
            if not batch:
                break
            consume(batch)
            after = batch[-1][0]
            pages += 1
            if remaining is not None:
                remaining -= len(batch)
            if pages % 20 == 0:
                from django.db import close_old_connections

                close_old_connections()
            _log(
                "info",
                "vascular fix 1 | %s | objects=%s updated=%s unchanged=%s unpaired=%s",
                config.specify_collection_code,
                stats.objects_seen,
                stats.objects_updated,
                stats.objects_unchanged,
                stats.objects_unpaired,
            )

    stats.elapsed_s = time.monotonic() - started
    _log(
        "info",
        "vascular fix 1 done | %s | objects=%s updated=%s unchanged=%s unpaired=%s "
        "dry_run=%s in %.1fs",
        config.specify_collection_code,
        stats.objects_seen,
        stats.objects_updated,
        stats.objects_unchanged,
        stats.objects_unpaired,
        dry_run,
        stats.elapsed_s,
    )
    return stats

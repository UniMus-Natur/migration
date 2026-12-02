"""Record a MUSIT original Specify could not fetch, on the attachment itself.

The collection object link is a normal ``Collectionobjectattachment``. The
file ids and the reason are ``Attachmentmetadata`` rows. There is no file on
the asset server (``attachmentlocation`` is empty), and the remarks do not
contain ``mediafil_id=``, so a later run still tries the download. A download
that succeeds deletes this attachment.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

ACCESS = "access"
UNAVAILABLE = "unavailable"
# Attachmentmetadata.value is VARCHAR(128). Name is VARCHAR(64).
_VALUE_LIMIT = 128
_REMARKS_LIMIT = 4000


def inaccessible_attributes(
    *,
    source_owner: str,
    source_object_id: int | None,
    media_group_id: int,
    mediafil_id: Any,
    fil_storrelse: int | None,
    media_kind: str,
    reason: str,
) -> dict[str, str]:
    """Name/value attributes stored on the attachment."""
    values: dict[str, str] = {
        ACCESS: UNAVAILABLE,
        "media_group_id": str(int(media_group_id)),
        "media_kind": _clip(media_kind, _VALUE_LIMIT) or "image",
        "access_error": _clip(reason, _VALUE_LIMIT) or "unknown",
    }
    owner = _clip(source_owner, _VALUE_LIMIT)
    if owner:
        values["source_owner"] = owner
    if source_object_id is not None:
        values["source_object_id"] = str(int(source_object_id))
    mediafil = _mediafil_key(mediafil_id)
    if mediafil:
        values["mediafil_id"] = str(mediafil)
    size = _positive(fil_storrelse)
    if size is not None:
        values["file_bytes"] = str(size)
    return values


def inaccessible_remarks(*, media_group_id: int, reason: str) -> str:
    """Full error text. Avoids the token the stored-file skip logic matches."""
    text = f"MUSIT file not retrieved. media group {int(media_group_id)}. {reason}"
    text = " ".join(text.split())
    text = text.replace("mediafil_id", "mediafil")
    return text[:_REMARKS_LIMIT]


def remember_inaccessible_file(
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
    """Create or refresh the attachment that stands in for a file we cannot fetch."""
    try:
        _remember(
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
    except Exception:
        logger.warning("could not record inaccessible file on attachment", exc_info=True)


def forget_inaccessible_file(
    *,
    co: Any,
    media_group_id: int,
    mediafil_id: Any,
) -> None:
    """Remove the stand-in attachment once the file has been stored."""
    try:
        Attachment, _Metadata, _Link = _models()
        for att in _matching(
            Attachment,
            co_id=int(co.id),
            media_group_id=int(media_group_id),
            mediafil_id=mediafil_id,
        ):
            att.metadata.all().delete()
            att.collectionobjectattachments.all().delete()
            att.delete()
    except Exception:
        logger.warning("could not remove inaccessible attachment", exc_info=True)


def _remember(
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
    ordinal: int | None,
) -> None:
    Attachment, Metadata, Link = _models()
    attributes = inaccessible_attributes(
        source_owner=source_owner,
        source_object_id=source_object_id,
        media_group_id=media_group_id,
        mediafil_id=mediafil_id,
        fil_storrelse=fil_storrelse,
        media_kind=media_kind,
        reason=reason,
    )
    name = _clip(filename, 255) or f"mediagruppe_{int(media_group_id)}"
    remarks = inaccessible_remarks(media_group_id=int(media_group_id), reason=reason)
    existing = _matching(
        Attachment,
        co_id=int(co.id),
        media_group_id=int(media_group_id),
        mediafil_id=mediafil_id,
    )
    if existing:
        att = existing[0]
        att.origfilename = name
        att.title = name[:255]
        att.remarks = remarks
        att.metadatatext = attributes["access_error"]
        att.save()
        _write_attributes(Metadata, att, attributes)
        for extra in existing[1:]:
            extra.metadata.all().delete()
            extra.collectionobjectattachments.all().delete()
            extra.delete()
        return

    model = getattr(co, "specify_model", None)
    table_id = int(getattr(model, "tableId", 1) or 1)
    att = Attachment(
        attachmentlocation=None,
        origfilename=name,
        title=name[:255],
        mimetype=None,
        tableid=table_id,
        ispublic=False,
        type=UNAVAILABLE,
        metadatatext=attributes["access_error"],
        remarks=remarks,
    )
    att.save()
    if ordinal is None:
        from django.db.models import Max

        current = Link.objects.filter(collectionobject_id=co.id).aggregate(m=Max("ordinal"))["m"]
        ordinal = int(current or 0) + 1
    Link.objects.create(
        attachment=att,
        collectionobject=co,
        collectionmemberid=int(co.collectionmemberid),
        ordinal=int(ordinal),
    )
    _write_attributes(Metadata, att, attributes)


def _write_attributes(Metadata: Any, att: Any, attributes: dict[str, str]) -> None:
    current = {row.name: row for row in att.metadata.all()}
    for name, value in attributes.items():
        row = current.get(name)
        if row is None:
            Metadata.objects.create(attachment=att, name=name[:64], value=value[:_VALUE_LIMIT])
        elif row.value != value:
            row.value = value[:_VALUE_LIMIT]
            row.save()
    for name, row in current.items():
        if name not in attributes and name in _MANAGED:
            row.delete()


_MANAGED = frozenset(
    {
        ACCESS,
        "media_group_id",
        "mediafil_id",
        "source_object_id",
        "source_owner",
        "file_bytes",
        "media_kind",
        "access_error",
    }
)


def _matching(Attachment: Any, *, co_id: int, media_group_id: int, mediafil_id: Any) -> list[Any]:
    rows = Attachment.objects.filter(
        collectionobjectattachments__collectionobject_id=co_id,
        metadata__name=ACCESS,
        metadata__value=UNAVAILABLE,
    ).distinct()
    mediafil = _mediafil_key(mediafil_id)
    matched: list[Any] = []
    for att in rows:
        meta = {row.name: row.value for row in att.metadata.all()}
        if meta.get(ACCESS) != UNAVAILABLE:
            continue
        if mediafil:
            if meta.get("mediafil_id") == str(mediafil):
                matched.append(att)
        elif meta.get("media_group_id") == str(int(media_group_id)) and not meta.get("mediafil_id"):
            matched.append(att)
    return matched


def _models() -> tuple[Any, Any, Any]:
    from specifyweb.specify.models import Attachment, Attachmentmetadata, Collectionobjectattachment

    return Attachment, Attachmentmetadata, Collectionobjectattachment


def _mediafil_key(mediafil_id: Any) -> int:
    if mediafil_id is None:
        return 0
    try:
        value = int(mediafil_id)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _positive(size: int | None) -> int | None:
    if size is None:
        return None
    try:
        value = int(size)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _clip(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    return text[:limit]

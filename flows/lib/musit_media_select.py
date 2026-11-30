"""Choose which MUSIT ``MEDIA_FIL`` rows are originals worth storing in Specify.

Version ids are ``USD_FELLES.MEDIA_VERSJONSTYPE``:

* 2 ``opplastet_digital`` — the file the user uploaded (TIFF, JPEG, or anything else)
* 3 ``raw`` — camera raw or other source files stored beside the upload
* 4 ``small_jpeg`` — generated web JPEG
* 5 ``large_jpeg`` — generated full-size JPEG of an uploaded photo
* 7 ``pdf`` — PDF document (usually a separate Beskriver group)

Generated JPEGs are not originals. A group whose only upload is a JPEG keeps that
JPEG. A group with a TIFF upload and JPEG derivatives keeps the TIFF.
"""

from __future__ import annotations

import re
from typing import Any

# USD_FELLES.MEDIA_VERSJONSTYPE
VERSION_UPLOADED = 2
VERSION_RAW = 3
VERSION_SMALL_JPEG = 4
VERSION_LARGE_JPEG = 5
VERSION_PDF = 7

_ORIGINAL_VERSIONS = {VERSION_UPLOADED, VERSION_RAW, VERSION_PDF}

# Unimus image endpoint returns this JPEG when the requested file is missing.
UNIMUS_STANDIN_JPEG_BYTES = 19682

_DERIVATIVE_STORAGE_NAME = re.compile(
    r"^(?:musit_|usd_).+\.(?:jpg|jpeg)$",
    re.IGNORECASE,
)


def is_derivative_storage_name(filename: str | None) -> bool:
    """True for generated names such as ``MUSIT_…_FOTO_n.jpg`` or ``USD_…_n.jpg``."""
    if not filename:
        return False
    return _DERIVATIVE_STORAGE_NAME.match(filename.strip()) is not None


def is_original_media_row(row: dict[str, Any]) -> bool:
    """True for an uploaded/raw/PDF source row, false for generated JPEGs."""
    version = _as_int(row.get("media_versjonstype_id"))
    name = (row.get("opprinnelig_filnavn") or "").strip().lower()
    if name.endswith(".pdf"):
        return True
    if version is None:
        return False
    return version in _ORIGINAL_VERSIONS


def select_original_files(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return original rows in input order. Derivatives are dropped."""
    return [row for row in rows if is_original_media_row(row)]


def original_filename(row: dict[str, Any], group: dict[str, Any] | None) -> str | None:
    """Name to store and, for PDFs, to pass to ``web_hent_pdf.php``.

    ``OPPRINNELIG_FILNAVN`` when it is a real source name. Otherwise the group
    ``FILMNR_NEGATIVNR`` (Bergen JPEGs and PDFs keep the name only there).
    Derivative ``ID_I_SAMLING`` names are ignored. Returns None when no source
    name exists — image downloads can still use the media-group id.
    """
    group = group or {}
    for candidate in (
        row.get("opprinnelig_filnavn"),
        group.get("filmnr_negativnr"),
        row.get("id_i_samling"),
    ):
        text = (candidate or "").strip()
        if text and not is_derivative_storage_name(text):
            return text
    return None


def is_pdf_media(row: dict[str, Any], filename: str | None) -> bool:
    """True when the file must be fetched from ``web_hent_pdf.php``."""
    if _as_int(row.get("media_versjonstype_id")) == VERSION_PDF:
        return True
    return (filename or "").strip().lower().endswith(".pdf")


def stored_filename(filename: str | None, *, media_group_id: int, media_kind: str) -> str:
    """Attachment ``origfilename``, with an extension that matches the bytes."""
    ext = {
        "tiff": ".tif",
        "jpeg": ".jpg",
        "png": ".png",
        "pdf": ".pdf",
    }.get(media_kind)
    base = (filename or "").strip() or f"mediagruppe_{int(media_group_id)}"
    if not ext:
        return base
    root, current = _split_ext(base)
    known = {".tif", ".tiff", ".jpg", ".jpeg", ".png", ".pdf"}
    if current.lower() in known:
        return base
    return f"{root}{ext}"


def _split_ext(filename: str) -> tuple[str, str]:
    dot = filename.rfind(".")
    if dot <= 0:
        return filename, ""
    return filename[:dot], filename[dot:]


def _as_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None

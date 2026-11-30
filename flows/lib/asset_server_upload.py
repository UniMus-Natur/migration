"""Download MUSIT/Unimus media and upload originals to the Specify asset server."""

from __future__ import annotations

import logging
import mimetypes
import os
import time
from os.path import splitext
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree
from urllib.parse import quote, urlparse

import hmac
import requests
from django.conf import settings

logger = logging.getLogger(__name__)

# Public (rate-limited / scraping-blocked under bulk load). Used only when
# ``UNIMUS_IMAGE_API_BASE`` is unset.
UNIMUS_PUBLIC_ORIGINAL_URL = (
    "https://www.unimus.no/felles/bilder/web_hent_bilde.php?id={media_group_id}&type=orig"
)
UNIMUS_PUBLIC_PDF_URL = (
    "https://www.unimus.no/felles/bilder/web_hent_pdf.php?filename={filename}"
)

# Back-compat alias for older imports/tests.
UNIMUS_ORIGINAL_URL = UNIMUS_PUBLIC_ORIGINAL_URL

# Env: private Unimus image API base URL including the path token, e.g.
#   https://api.unimus.no/img-<token>
# Injected via Kubernetes Secret (``specify-secret``). Never commit the real value.
UNIMUS_IMAGE_API_BASE_ENV = "UNIMUS_IMAGE_API_BASE"

# Intermittent asset-server/S3 failures during large TIFF uploads (~0.3% in staging).
UPLOAD_MAX_ATTEMPTS = 4
UPLOAD_RETRY_BACKOFF_S = (5, 15, 30)

# Unimus downloads can still stall on large originals; keep retries short on the
# private API (no scraping throttle) so one bad file does not block for 40+ min.
DOWNLOAD_MAX_ATTEMPTS = 3
DOWNLOAD_RETRY_BACKOFF_S = (5, 15, 30)
DOWNLOAD_TIMEOUT_S = 120

_server_urls: dict[str, str] | None = None
_server_time_delta: int = 0


class AssetServerError(Exception):
    pass


class AssetServerNotConfigured(AssetServerError):
    pass


def _generate_token(timestamp: int, filename: str) -> str:
    key = settings.WEB_ATTACHMENT_KEY
    if not key:
        raise AssetServerError("WEB_ATTACHMENT_KEY / ATTACHMENT_KEY is not set")
    msg = str(timestamp).encode() + filename.encode()
    mac = hmac.new(key.encode(), msg, "md5")
    return ":".join((mac.hexdigest(), str(timestamp)))


def _get_timestamp() -> int:
    return int(time.time()) + _server_time_delta


def _update_time_delta(response: requests.Response) -> None:
    global _server_time_delta
    timestamp = response.headers.get("X-Timestamp")
    if timestamp is not None:
        _server_time_delta = int(timestamp) - int(time.time())


def make_attachment_filename(filename: str) -> str:
    _name, extension = splitext(filename)
    if not extension:
        extension = ".bin"
    return str(uuid4()) + extension


def asset_server_collection_name(*, fallback_collection_name: str) -> str:
    if getattr(settings, "WEB_ATTACHMENT_COLLECTION", None):
        return str(settings.WEB_ATTACHMENT_COLLECTION)
    return fallback_collection_name


def _rewrite_url_for_internal_upload(url: str) -> str:
    """Prefer in-cluster asset server for uploads when ASSET_SERVER_INTERNAL_BASE is set."""
    internal_base = (os.environ.get("ASSET_SERVER_INTERNAL_BASE") or "").strip().rstrip("/")
    if not internal_base:
        return url
    path = urlparse(url).path or "/fileupload"
    return f"{internal_base}{path}"


def _ensure_server_urls() -> dict[str, str]:
    global _server_urls

    if _server_urls is not None:
        return _server_urls

    url = getattr(settings, "WEB_ATTACHMENT_URL", None)
    if not url:
        raise AssetServerNotConfigured("WEB_ATTACHMENT_URL / ASSET_SERVER_URL is not set")

    response = requests.get(url, timeout=60)
    response.raise_for_status()
    _update_time_delta(response)

    try:
        urls_xml = ElementTree.fromstring(response.text)
    except ElementTree.ParseError as exc:
        raise AssetServerError(f"Failed to parse asset server XML: {exc}") from exc

    parsed = {node.attrib["type"]: (node.text or "").strip() for node in urls_xml.findall("url")}
    if not parsed.get("write"):
        raise AssetServerError("Asset server XML is missing a write URL")

    parsed["write"] = _rewrite_url_for_internal_upload(parsed["write"])
    _server_urls = parsed
    return parsed


def reset_asset_server_cache() -> None:
    """Clear cached server URLs (for tests)."""
    global _server_urls, _server_time_delta
    _server_urls = None
    _server_time_delta = 0


def warm_asset_server_urls() -> None:
    """Resolve the asset-server write URL once, before concurrent uploads."""
    _ensure_server_urls()


def validate_media_bytes(file_bytes: bytes, *, source: str) -> str:
    """Reject HTML/empty downloads; return a coarse media kind for logging."""
    if not file_bytes:
        raise AssetServerError(f"Empty response from {source}")
    head = file_bytes[:512].lstrip().lower()
    if head.startswith((b"<!doctype", b"<html", b"<?xml")):
        snippet = file_bytes[:200].decode("utf-8", errors="replace")
        raise AssetServerError(
            f"Expected media bytes but got HTML/XML from {source}: {snippet[:120]}"
        )
    if file_bytes.startswith((b"II", b"MM")):
        return "tiff"
    if file_bytes.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if file_bytes.startswith(b"\x89PNG"):
        return "png"
    if file_bytes[:4] == b"%PDF":
        return "pdf"
    return "unknown"


def _is_retryable_download_status(status_code: int) -> bool:
    """True for transient Unimus/proxy failures during large media downloads."""
    return status_code in {408, 429, 500, 502, 503, 504}


def unimus_image_api_base() -> str | None:
    """Return the private Unimus image API base URL from the environment, if set."""
    base = (os.environ.get(UNIMUS_IMAGE_API_BASE_ENV) or "").strip().rstrip("/")
    return base or None


def build_unimus_original_url(
    *,
    media_group_id: int,
    filename: str | None = None,
) -> str:
    """Build the Unimus original-download URL.

    When ``UNIMUS_IMAGE_API_BASE`` is set (K8s secret), use the private API host
    with path token. Prefer ``filename=<OPPRINNELIG_FILNAVN>`` when that name looks
    like a master (``.tif`` / ``.tiff`` / ``.jpg`` master under ``OPPRINNELIG_FILNAVN``);
    otherwise ``id=<media_group_id>&type=orig``. Both return the same TIFF for botany
    masters (verified: size matches ``MEDIA_FIL.FIL_STORRELSE``).

    Note: ``filename=`` with derivative ``ID_I_SAMLING`` JPEG names returns a small
    web/thumb image — only use ``OPPRINNELIG_FILNAVN`` for masters.

    Without the env var, use the public ``www.unimus.no`` endpoint (rate-limited /
    scraping-blocked under bulk load).
    """
    base = unimus_image_api_base()
    gid = int(media_group_id)
    fname = (filename or "").strip() or None
    if base:
        if fname and _looks_like_master_filename(fname):
            return (
                f"{base}/web_hent_bilde.php?type=orig&filename={quote(fname, safe='')}"
            )
        return f"{base}/web_hent_bilde.php?id={gid}&type=orig"
    return UNIMUS_PUBLIC_ORIGINAL_URL.format(media_group_id=gid)


def _looks_like_master_filename(filename: str) -> bool:
    """True for Oracle ``OPPRINNELIG_FILNAVN`` masters (not ``ID_I_SAMLING`` derivatives)."""
    lower = filename.strip().lower()
    if lower.startswith("musit_") and lower.endswith(".jpg"):
        # Derivative naming convention: MUSIT_<SCHEMA>_FOTO_<n>.jpg
        return False
    return lower.endswith((".tif", ".tiff", ".jpg", ".jpeg", ".png", ".pdf"))


def build_unimus_pdf_url(*, filename: str) -> str:
    """URL for one PDF. ``filename`` is the full ``FILMNR_NEGATIVNR``.

    The leading catalog number is not unique: ``2014235`` returns only the ``-a``
    file and drops ``2014235-b``. A missing name is HTTP 500 with an empty body.
    """
    fname = (filename or "").strip()
    if not fname:
        raise AssetServerError("PDF download needs the full FILMNR_NEGATIVNR")
    quoted = quote(fname, safe="")
    base = unimus_image_api_base()
    if base:
        return f"{base}/web_hent_pdf.php?filename={quoted}"
    return UNIMUS_PUBLIC_PDF_URL.format(filename=quoted)


def build_unimus_filename_url(*, filename: str) -> str | None:
    """Private-API URL by filename (any name; caller must pass a master name for TIFF)."""
    base = unimus_image_api_base()
    fname = (filename or "").strip()
    if not base or not fname:
        return None
    return f"{base}/web_hent_bilde.php?type=orig&filename={quote(fname, safe='')}"



def _positive_size(expected_size: int | None) -> int | None:
    if expected_size is None:
        return None
    try:
        size = int(expected_size)
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None


def _accept_downloaded_bytes(
    file_bytes: bytes,
    *,
    source: str,
    expected_size: int | None,
    require_pdf: bool,
) -> str:
    """Validate a download. Reject the 19,682-byte stand-in and size mismatches.

    ``FIL_STORRELSE`` matches the real body exactly for originals we checked.
    The image endpoint answers a bad filename with a small JPEG and HTTP 200.
    """
    from flows.lib.musit_media_select import UNIMUS_STANDIN_JPEG_BYTES

    kind = validate_media_bytes(file_bytes, source=source)
    expected = _positive_size(expected_size)
    if expected is not None and len(file_bytes) != expected:
        raise AssetServerError(
            f"Size mismatch from {source}: got {len(file_bytes)} bytes, "
            f"Oracle FIL_STORRELSE={expected}"
        )
    if (
        kind == "jpeg"
        and len(file_bytes) == UNIMUS_STANDIN_JPEG_BYTES
        and expected != UNIMUS_STANDIN_JPEG_BYTES
    ):
        raise AssetServerError(
            f"Unimus returned the missing-file stand-in JPEG from {source}"
        )
    if require_pdf and kind != "pdf":
        raise AssetServerError(f"Expected a PDF from {source}, got {kind}")
    return kind


def _download_unimus_url(
    url: str,
    *,
    source: str,
    failure_label: str,
    timeout_s: int,
    max_attempts: int,
    retry_backoff_s: tuple[int, ...],
    expected_size: int | None,
    require_pdf: bool,
) -> tuple[bytes, str | None, str]:
    """GET ``url`` with retries. Returns bytes, content-type, and media kind."""
    errors: list[str] = []
    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.get(url, timeout=timeout_s)
            if response.status_code != 200 or not response.content:
                detail = (
                    f"HTTP {response.status_code}"
                    if response.status_code != 200
                    else "empty response"
                )
                msg = (
                    f"Unimus download failed (attempt {attempt}/{max_attempts}) "
                    f"for {failure_label}: {detail}"
                )
                errors.append(msg)
                retry = response.status_code != 200 and _is_retryable_download_status(
                    response.status_code
                )
                if attempt < max_attempts and (retry or not response.content):
                    delay = retry_backoff_s[min(attempt - 1, len(retry_backoff_s) - 1)]
                    logger.warning("%s; retrying in %ss", msg, delay)
                    time.sleep(delay)
                    continue
                raise AssetServerError(
                    f"Unimus download failed for {failure_label}: " + "; ".join(errors)
                )
            kind = _accept_downloaded_bytes(
                response.content,
                source=source,
                expected_size=expected_size,
                require_pdf=require_pdf,
            )
            return response.content, response.headers.get("Content-Type"), kind
        except requests.RequestException as exc:
            msg = (
                f"Unimus download failed (attempt {attempt}/{max_attempts}) "
                f"for {failure_label}: {exc}"
            )
            errors.append(msg)
            if attempt < max_attempts:
                delay = retry_backoff_s[min(attempt - 1, len(retry_backoff_s) - 1)]
                logger.warning("%s; retrying in %ss", msg, delay)
                time.sleep(delay)
                continue
            raise AssetServerError(
                f"Unimus download failed for {failure_label}: " + "; ".join(errors)
            ) from exc
    raise AssetServerError(
        f"Unimus download failed for {failure_label}: " + "; ".join(errors)
    )


def download_unimus_original(
    media_group_id: int,
    *,
    filename: str | None = None,
    expected_size: int | None = None,
    timeout_s: int = DOWNLOAD_TIMEOUT_S,
    max_attempts: int = DOWNLOAD_MAX_ATTEMPTS,
    retry_backoff_s: tuple[int, ...] = DOWNLOAD_RETRY_BACKOFF_S,
) -> tuple[bytes, str | None]:
    """Download the original image bytes for a MUSIT media group.

    Pass ``filename`` only for a real source name. A made-up name returns the
    19,682-byte stand-in JPEG. ``id=<group>&type=orig`` returns the uploaded
    original, including Bergen JPEGs whose file row has no name.
    """
    url = build_unimus_original_url(media_group_id=media_group_id, filename=filename)
    via = "private-api" if unimus_image_api_base() else "public"
    source = f"unimus id={media_group_id} type=orig via={via}"
    if filename:
        source = f"{source} filename={filename}"
    file_bytes, content_type, _kind = _download_unimus_url(
        url,
        source=source,
        failure_label=f"media_group_id={media_group_id}",
        timeout_s=timeout_s,
        max_attempts=max_attempts,
        retry_backoff_s=retry_backoff_s,
        expected_size=expected_size,
        require_pdf=False,
    )
    return file_bytes, content_type


def download_unimus_pdf(
    *,
    filename: str,
    media_group_id: int | None = None,
    expected_size: int | None = None,
    timeout_s: int = DOWNLOAD_TIMEOUT_S,
    max_attempts: int = DOWNLOAD_MAX_ATTEMPTS,
    retry_backoff_s: tuple[int, ...] = DOWNLOAD_RETRY_BACKOFF_S,
) -> tuple[bytes, str | None]:
    """Download one PDF via ``web_hent_pdf.php?filename=``."""
    url = build_unimus_pdf_url(filename=filename)
    via = "private-api" if unimus_image_api_base() else "public"
    label = f"pdf filename={filename}"
    if media_group_id is not None:
        label = f"{label} media_group_id={int(media_group_id)}"
    file_bytes, content_type, _kind = _download_unimus_url(
        url,
        source=f"unimus {label} via={via}",
        failure_label=label,
        timeout_s=timeout_s,
        max_attempts=max_attempts,
        retry_backoff_s=retry_backoff_s,
        expected_size=expected_size,
        require_pdf=True,
    )
    return file_bytes, content_type


def _resolve_upload_mime(
    orig_filename: str,
    mime_type: str,
    content_type: str | None,
    media_kind: str,
) -> str:
    if mime_type:
        return mime_type
    guessed, _ = mimetypes.guess_type(orig_filename)
    if guessed:
        return guessed
    if content_type:
        return content_type.split(";", 1)[0].strip()
    if media_kind == "jpeg":
        return "image/jpeg"
    if media_kind == "tiff":
        return "image/tiff"
    if media_kind == "png":
        return "image/png"
    if media_kind == "pdf":
        return "application/pdf"
    return "application/octet-stream"


def _is_retryable_upload_status(status_code: int) -> bool:
    """True for transient asset-server/proxy failures seen during bulk migration."""
    return status_code in {400, 408, 429, 502, 503, 504}


def _upload_failure_message(
    *,
    status_code: int | None,
    orig_filename: str,
    file_bytes: bytes,
    response_text: str,
    attempt: int,
    max_attempts: int,
    exc: Exception | None = None,
) -> str:
    size_mb = len(file_bytes) / (1024 * 1024)
    prefix = f"Asset server upload failed (attempt {attempt}/{max_attempts})"
    if status_code is not None:
        return (
            f"{prefix} ({status_code}) for {orig_filename} "
            f"({size_mb:.1f} MB): {response_text[:500]}"
        )
    return f"{prefix} for {orig_filename} ({size_mb:.1f} MB): {exc}"


def upload_original_to_asset_server(
    *,
    file_bytes: bytes,
    orig_filename: str,
    mime_type: str,
    collection_name: str,
    timeout_s: int = 600,
    max_attempts: int = UPLOAD_MAX_ATTEMPTS,
    retry_backoff_s: tuple[int, ...] = UPLOAD_RETRY_BACKOFF_S,
) -> str:
    """Upload bytes to the asset server and return ``attachmentlocation`` (stored filename)."""
    server_urls = _ensure_server_urls()
    write_url = server_urls["write"]
    resolved_mime = mime_type or "application/octet-stream"
    errors: list[str] = []

    for attempt in range(1, max_attempts + 1):
        attachment_location = make_attachment_filename(orig_filename)
        token = _generate_token(_get_timestamp(), attachment_location)
        try:
            response = requests.post(
                write_url,
                data={
                    "token": token,
                    "store": attachment_location,
                    "type": "O",
                    "coll": collection_name,
                },
                files={
                    "file": (orig_filename, file_bytes, resolved_mime),
                },
                timeout=timeout_s,
            )
        except requests.RequestException as exc:
            msg = _upload_failure_message(
                status_code=None,
                orig_filename=orig_filename,
                file_bytes=file_bytes,
                response_text="",
                attempt=attempt,
                max_attempts=max_attempts,
                exc=exc,
            )
            errors.append(msg)
            if attempt < max_attempts:
                delay = retry_backoff_s[min(attempt - 1, len(retry_backoff_s) - 1)]
                logger.warning(
                    "%s; retrying in %ss",
                    msg,
                    delay,
                )
                time.sleep(delay)
                continue
            raise AssetServerError(
                f"Asset server upload failed after {max_attempts} attempts for "
                f"{orig_filename}: " + "; ".join(errors)
            ) from exc

        _update_time_delta(response)
        if response.status_code == 200:
            return attachment_location

        msg = _upload_failure_message(
            status_code=response.status_code,
            orig_filename=orig_filename,
            file_bytes=file_bytes,
            response_text=response.text,
            attempt=attempt,
            max_attempts=max_attempts,
        )
        errors.append(msg)
        if (
            attempt < max_attempts
            and _is_retryable_upload_status(response.status_code)
        ):
            delay = retry_backoff_s[min(attempt - 1, len(retry_backoff_s) - 1)]
            logger.warning(
                "%s; retrying in %ss",
                msg,
                delay,
            )
            time.sleep(delay)
            continue

        raise AssetServerError(
            f"Asset server upload failed after {attempt} attempt(s) for "
            f"{orig_filename}: " + "; ".join(errors)
        )

    raise AssetServerError(
        f"Asset server upload failed after {max_attempts} attempts for "
        f"{orig_filename}: " + "; ".join(errors)
    )


def _upload_downloaded_original(
    *,
    file_bytes: bytes,
    content_type: str | None,
    orig_filename: str,
    mime_type: str,
    collection_name: str,
    source: str,
    timeout_s: int,
    media_group_id: int,
) -> dict[str, Any]:
    from flows.lib.musit_media_select import stored_filename

    media_kind = validate_media_bytes(file_bytes, source=source)
    orig_filename = stored_filename(
        orig_filename,
        media_group_id=int(media_group_id),
        media_kind=media_kind,
    )
    resolved_mime = _resolve_upload_mime(
        orig_filename, mime_type, content_type, media_kind
    )
    attachment_location = upload_original_to_asset_server(
        file_bytes=file_bytes,
        orig_filename=orig_filename,
        mime_type=resolved_mime,
        collection_name=collection_name,
        timeout_s=timeout_s,
    )
    return {
        "attachmentlocation": attachment_location,
        "bytes": len(file_bytes),
        "mime_type": resolved_mime,
        "media_kind": media_kind,
    }


def migrate_unimus_original_to_asset_server(
    *,
    media_group_id: int,
    orig_filename: str,
    mime_type: str,
    collection_name: str,
    timeout_s: int = DOWNLOAD_TIMEOUT_S,
    expected_size: int | None = None,
    download_by_filename: bool = True,
) -> dict[str, Any]:
    """Download the Unimus image original and upload it to the asset server.

    ``download_by_filename=False`` uses ``id=<group>&type=orig``, which returns
    the uploaded original even when ``OPPRINNELIG_FILNAVN`` is null.
    """
    source = f"unimus id={media_group_id} type=orig"
    file_bytes, content_type = download_unimus_original(
        media_group_id,
        filename=orig_filename if download_by_filename else None,
        expected_size=expected_size,
        timeout_s=timeout_s,
    )
    return _upload_downloaded_original(
        file_bytes=file_bytes,
        content_type=content_type,
        orig_filename=orig_filename,
        mime_type=mime_type,
        collection_name=collection_name,
        source=source,
        timeout_s=timeout_s,
        media_group_id=int(media_group_id),
    )


def migrate_unimus_pdf_to_asset_server(
    *,
    media_group_id: int,
    orig_filename: str,
    collection_name: str,
    timeout_s: int = DOWNLOAD_TIMEOUT_S,
    expected_size: int | None = None,
) -> dict[str, Any]:
    """Download one Unimus PDF and upload it to the asset server."""
    source = f"unimus pdf filename={orig_filename}"
    file_bytes, content_type = download_unimus_pdf(
        filename=orig_filename,
        media_group_id=media_group_id,
        expected_size=expected_size,
        timeout_s=timeout_s,
    )
    return _upload_downloaded_original(
        file_bytes=file_bytes,
        content_type=content_type,
        orig_filename=orig_filename,
        mime_type="application/pdf",
        collection_name=collection_name,
        source=source,
        timeout_s=timeout_s,
        media_group_id=int(media_group_id),
    )

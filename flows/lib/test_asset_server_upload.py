"""Unit tests for Unimus media download validation and asset-server upload retries."""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

# asset_server_upload imports django at module load time.
if "django" not in sys.modules:
    django = types.ModuleType("django")
    django_conf = types.ModuleType("django.conf")
    django_conf.settings = MagicMock(
        WEB_ATTACHMENT_KEY="test-key",
        WEB_ATTACHMENT_URL="https://example.test/web_asset_store.xml",
    )
    django.conf = django_conf
    sys.modules["django"] = django
    sys.modules["django.conf"] = django_conf

from flows.lib.asset_server_upload import (  # noqa: E402
    AssetServerError,
    _is_retryable_download_status,
    _is_retryable_upload_status,
    _multipart_reader,
    build_unimus_original_url,
    build_unimus_pdf_url,
    _write_response_body,
    clear_media_spool,
    download_unimus_original,
    migrate_unimus_original_to_asset_server,
    reset_asset_server_cache,
    upload_original_file,
    upload_original_to_asset_server,
    validate_media_bytes,
)


class _StreamBody:
    """Minimal streamed HTTP response. Does not expose ``.content``."""

    def __init__(self, body: bytes, status_code: int = 200, headers: dict | None = None) -> None:
        self._body = body
        self.status_code = status_code
        self.headers = headers or {}
        self.text = ""

    def __enter__(self) -> "_StreamBody":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def iter_content(self, chunk_size: int = 1) -> object:
        step = chunk_size if chunk_size and chunk_size > 0 else len(self._body) or 1
        for start in range(0, len(self._body), step):
            yield self._body[start : start + step]


def _mock_response(*, status_code: int, text: str = "Ok.") -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.text = text
    response.headers = {}
    return response


class AssetServerUploadTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_asset_server_cache()
        self._server_urls_patcher = patch(
            "flows.lib.asset_server_upload._ensure_server_urls",
            return_value={"write": "http://asset-server/fileupload"},
        )
        self._server_urls_patcher.start()

    def tearDown(self) -> None:
        self._server_urls_patcher.stop()
        reset_asset_server_cache()

    def test_validate_rejects_html(self) -> None:
        with self.assertRaises(AssetServerError) as ctx:
            validate_media_bytes(b"<!DOCTYPE HTML><html><body>x</body></html>", source="test")
        self.assertIn("HTML/XML", str(ctx.exception))

    def test_validate_detects_tiff_and_jpeg(self) -> None:
        self.assertEqual(validate_media_bytes(b"II*\x00", source="t"), "tiff")
        self.assertEqual(validate_media_bytes(b"\xff\xd8\xff\xe0", source="j"), "jpeg")

    def test_retryable_status_includes_400_and_503(self) -> None:
        self.assertTrue(_is_retryable_upload_status(400))
        self.assertTrue(_is_retryable_upload_status(503))
        self.assertFalse(_is_retryable_upload_status(403))

    def test_retryable_download_status_includes_503_not_404(self) -> None:
        self.assertTrue(_is_retryable_download_status(503))
        self.assertFalse(_is_retryable_download_status(404))

    def test_build_url_uses_public_host_without_secret(self) -> None:
        with patch.dict("os.environ", {}, clear=False):
            # Ensure unset even if shell has it.
            env = {k: v for k, v in os.environ.items() if k != "UNIMUS_IMAGE_API_BASE"}
            with patch.dict("os.environ", env, clear=True):
                url = build_unimus_original_url(media_group_id=42)
        self.assertIn("www.unimus.no", url)
        self.assertIn("id=42", url)
        self.assertIn("type=orig", url)

    def test_build_url_uses_private_base_from_env(self) -> None:
        with patch.dict(
            "os.environ",
            {"UNIMUS_IMAGE_API_BASE": "https://api.unimus.no/img-testdev"},
            clear=False,
        ):
            url = build_unimus_original_url(media_group_id=13081392)
        self.assertEqual(
            url,
            "https://api.unimus.no/img-testdev/web_hent_bilde.php?id=13081392&type=orig",
        )
        self.assertNotIn("www.unimus.no", url)

    def test_build_url_prefers_tiff_filename_on_private_api(self) -> None:
        with patch.dict(
            "os.environ",
            {"UNIMUS_IMAGE_API_BASE": "https://api.unimus.no/img-testdev"},
            clear=False,
        ):
            url = build_unimus_original_url(
                media_group_id=13081392,
                filename="O-V-2011266-01.tif",
            )
        self.assertIn("filename=O-V-2011266-01.tif", url)
        self.assertIn("type=orig", url)
        self.assertNotIn("id=", url)

    def test_build_pdf_url_uses_private_base_and_full_name(self) -> None:
        with patch.dict(
            "os.environ",
            {"UNIMUS_IMAGE_API_BASE": "https://api.unimus.no/img-testdev"},
            clear=False,
        ):
            url = build_unimus_pdf_url(filename="2014235-b Coniogramme fraxinea.pdf")
        self.assertTrue(url.startswith("https://api.unimus.no/img-testdev/web_hent_pdf.php?"))
        self.assertIn("filename=2014235-b%20Coniogramme%20fraxinea.pdf", url)

    def test_download_rejects_size_mismatch(self) -> None:
        with patch("flows.lib.asset_server_upload.requests.get") as mock_get:
            ok = _mock_response(status_code=200, text="")
            ok.content = b"\xff\xd8\xff" + b"x" * 20
            ok.headers = {"Content-Type": "image/jpeg"}
            mock_get.return_value = ok
            with self.assertRaises(AssetServerError) as ctx:
                download_unimus_original(1, expected_size=1000, max_attempts=1)
        self.assertIn("Size mismatch", str(ctx.exception))

    def test_build_url_ignores_derivative_jpg_filename(self) -> None:
        with patch.dict(
            "os.environ",
            {"UNIMUS_IMAGE_API_BASE": "https://api.unimus.no/img-testdev"},
            clear=False,
        ):
            url = build_unimus_original_url(
                media_group_id=13081392,
                filename="MUSIT_BOTANIKK_FELLES_FOTO_7357555.jpg",
            )
        self.assertIn("id=13081392", url)
        self.assertNotIn("filename=", url)

    @patch("flows.lib.asset_server_upload.time.sleep")
    @patch("flows.lib.asset_server_upload.requests.get")
    def test_download_retries_premature_response(
        self,
        mock_get: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        import requests
        from urllib3.exceptions import ProtocolError

        ok = _mock_response(status_code=200, text="")
        ok.content = b"II*\x00" + b"x" * 100

        mock_get.side_effect = [
            requests.exceptions.ChunkedEncodingError(ProtocolError("Response ended prematurely")),
            ok,
        ]

        data, _ct = download_unimus_original(
            13085828,
            max_attempts=4,
            retry_backoff_s=(0, 0, 0),
        )

        self.assertTrue(data.startswith(b"II"))
        self.assertEqual(mock_get.call_count, 2)
        mock_sleep.assert_called_once_with(0)

    @patch("flows.lib.asset_server_upload.time.sleep")
    @patch("flows.lib.asset_server_upload.requests.get")
    def test_download_does_not_retry_404(
        self,
        mock_get: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        mock_get.return_value = _mock_response(status_code=404, text="not found")

        with self.assertRaises(AssetServerError) as ctx:
            download_unimus_original(
                999,
                max_attempts=4,
                retry_backoff_s=(0, 0, 0),
            )

        self.assertEqual(mock_get.call_count, 1)
        mock_sleep.assert_not_called()
        self.assertIn("HTTP 404", str(ctx.exception))

    @patch("flows.lib.asset_server_upload.time.sleep")
    @patch("flows.lib.asset_server_upload.requests.post")
    def test_upload_retries_transient_400_then_succeeds(
        self,
        mock_post: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        mock_post.side_effect = [
            _mock_response(status_code=400, text="<html>400 Bad Request</html>"),
            _mock_response(status_code=200, text="Ok."),
        ]

        location = upload_original_to_asset_server(
            file_bytes=b"II*\x00" + b"x" * 100,
            orig_filename="O-V-2000709-01.tif",
            mime_type="image/tiff",
            collection_name="NHM-karplanter",
            max_attempts=4,
            retry_backoff_s=(0, 0, 0),
        )

        self.assertTrue(location.endswith(".tif"))
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(0)

    @patch("flows.lib.asset_server_upload.time.sleep")
    @patch("flows.lib.asset_server_upload.requests.post")
    def test_upload_does_not_retry_auth_failure(
        self,
        mock_post: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        mock_post.return_value = _mock_response(
            status_code=403,
            text="Auth token timestamp out of range",
        )

        with self.assertRaises(AssetServerError) as ctx:
            upload_original_to_asset_server(
                file_bytes=b"II*\x00",
                orig_filename="test.tif",
                mime_type="image/tiff",
                collection_name="NHM-karplanter",
                max_attempts=4,
                retry_backoff_s=(0, 0, 0),
            )

        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()
        self.assertIn("403", str(ctx.exception))

    @patch("flows.lib.asset_server_upload.time.sleep")
    @patch("flows.lib.asset_server_upload.requests.post")
    def test_upload_retries_network_error(
        self,
        mock_post: MagicMock,
        mock_sleep: MagicMock,
    ) -> None:
        import requests

        mock_post.side_effect = [
            requests.ConnectionError("connection reset"),
            _mock_response(status_code=200, text="Ok."),
        ]

        upload_original_to_asset_server(
            file_bytes=b"II*\x00",
            orig_filename="test.tif",
            mime_type="image/tiff",
            collection_name="NHM-karplanter",
            max_attempts=4,
            retry_backoff_s=(0, 0, 0),
        )

        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(0)

    def test_multipart_reader_yields_the_file_in_chunks(self) -> None:
        payload = b"II*\x00" + b"x" * (2 * 1024 * 1024)
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(payload)
            path = handle.name
        reader = _multipart_reader(
            path=path,
            filename="O-V-1.tif",
            mime_type="image/tiff",
            fields={"token": "t", "store": "s", "type": "O", "coll": "c"},
        )
        try:
            import requests

            prepared = requests.Request(
                "POST",
                "http://asset-server/fileupload",
                data=reader,
                headers={
                    "Content-Type": f"multipart/form-data; boundary={reader.boundary}",
                    "Content-Length": str(len(reader)),
                },
            ).prepare()
            self.assertEqual(prepared.headers["Content-Length"], str(len(reader)))
            self.assertNotIn("chunked", prepared.headers.get("Transfer-Encoding", ""))
            self.assertIs(prepared.body, reader)
            first = reader.read(1024)
            self.assertLess(len(first), len(payload))
            self.assertIn(b'filename="O-V-1.tif"', first)
        finally:
            reader.close()
            os.unlink(path)

    @patch("flows.lib.asset_server_upload.requests.post")
    def test_upload_file_streams_the_body(self, mock_post: MagicMock) -> None:
        payload = b"II*\x00" + b"y" * 3000
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(payload)
            path = handle.name
        captured: dict[str, object] = {}

        def consume(*_args: object, **kwargs: object) -> MagicMock:
            reader = kwargs["data"]
            chunks: list[bytes] = []
            while True:
                chunk = reader.read(1024)  # type: ignore[attr-defined]
                if not chunk:
                    break
                self.assertLessEqual(len(chunk), 1024 * 1024)
                chunks.append(chunk)
            captured["body"] = b"".join(chunks)
            captured["headers"] = kwargs["headers"]
            self.assertNotIn("files", kwargs)
            return _mock_response(status_code=200, text="Ok.")

        mock_post.side_effect = consume
        try:
            location = upload_original_file(
                path=path,
                size_bytes=len(payload),
                orig_filename="sheet.tif",
                mime_type="image/tiff",
                collection_name="NHM-karplanter",
                max_attempts=1,
            )
        finally:
            os.unlink(path)
        self.assertTrue(location.endswith(".tif"))
        body = captured["body"]
        assert isinstance(body, bytes)
        self.assertIn(payload, body)
        headers = captured["headers"]
        assert isinstance(headers, dict)
        self.assertEqual(headers["Content-Length"], str(len(body)))

    @patch("flows.lib.asset_server_upload.requests.post")
    @patch("flows.lib.asset_server_upload.requests.get")
    def test_migrate_spools_to_disk_and_deletes_the_file(
        self,
        mock_get: MagicMock,
        mock_post: MagicMock,
    ) -> None:
        payload = b"II*\x00" + b"z" * 200
        mock_get.return_value = _StreamBody(payload, headers={"Content-Type": "image/tiff"})
        mock_post.return_value = _mock_response(status_code=200, text="Ok.")
        created: list[str] = []
        real_mkstemp = tempfile.mkstemp

        def tracking_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
            fd, path = real_mkstemp(*args, **kwargs)
            created.append(path)
            return fd, path

        with patch("flows.lib.asset_server_upload.tempfile.mkstemp", tracking_mkstemp):
            uploaded = migrate_unimus_original_to_asset_server(
                media_group_id=42,
                orig_filename="O-V-1.tif",
                mime_type="",
                collection_name="NHM-karplanter",
                download_by_filename=False,
                expected_size=len(payload),
            )
        self.assertEqual(uploaded["bytes"], len(payload))
        self.assertEqual(uploaded["media_kind"], "tiff")
        self.assertTrue(created)
        self.assertTrue(all(not os.path.exists(path) for path in created))
        self.assertTrue(mock_get.call_args.kwargs.get("stream"))


class MediaSpoolTests(unittest.TestCase):
    def test_clear_removes_only_in_transit_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            keep = os.path.join(directory, "stored.tif")
            leftover = os.path.join(directory, "musit-media-abc")
            nested = os.path.join(directory, "musit-media-dir")
            with open(keep, "wb"), open(leftover, "wb"):
                pass
            os.mkdir(nested)
            with patch.dict(os.environ, {"MUSIT_MEDIA_SPOOL_DIR": directory}):
                removed = clear_media_spool()
            self.assertEqual(removed, 1)
            self.assertTrue(os.path.exists(keep))
            self.assertFalse(os.path.exists(leftover))
            self.assertTrue(os.path.isdir(nested))

    def test_clear_is_a_noop_when_the_spool_is_unset(self) -> None:
        env = os.environ.copy()
        env.pop("MUSIT_MEDIA_SPOOL_DIR", None)
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(clear_media_spool(), 0)

    def test_download_is_written_into_the_spool_dir(self) -> None:
        class _Body:
            def iter_content(self, chunk_size: int):
                yield b"abc"

        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"MUSIT_MEDIA_SPOOL_DIR": directory}):
                path, size = _write_response_body(_Body())
            try:
                self.assertEqual(size, 3)
                self.assertEqual(os.path.dirname(path), directory)
                self.assertTrue(os.path.basename(path).startswith("musit-media-"))
            finally:
                os.unlink(path)

    def test_missing_mount_is_not_created_on_the_container_filesystem(self) -> None:
        missing = os.path.join(tempfile.gettempdir(), "musit-media-spool-missing")
        self.assertFalse(os.path.exists(missing))
        with patch.dict(os.environ, {"MUSIT_MEDIA_SPOOL_DIR": missing}):
            with self.assertRaises(AssetServerError):
                _write_response_body(MagicMock())
            self.assertEqual(clear_media_spool(), 0)
        self.assertFalse(os.path.exists(missing))


if __name__ == "__main__":
    unittest.main()

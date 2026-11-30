"""Selection rules for MUSIT originals (uploaded file + PDFs, not derivatives)."""

from __future__ import annotations

import unittest

from flows.lib.musit_media_select import (
    VERSION_LARGE_JPEG,
    VERSION_PDF,
    VERSION_RAW,
    VERSION_SMALL_JPEG,
    VERSION_UPLOADED,
    is_pdf_media,
    original_filename,
    select_original_files,
    stored_filename,
)


def _row(version: int, name: str | None, *, mediafil_id: int = 1) -> dict:
    return {
        "mediafil_id": mediafil_id,
        "media_versjonstype_id": version,
        "opprinnelig_filnavn": name,
        "id_i_samling": None,
    }


class SelectOriginalFilesTests(unittest.TestCase):
    def test_tiff_upload_drops_generated_jpegs(self) -> None:
        rows = [
            _row(VERSION_UPLOADED, "O-V-2014340.tif", mediafil_id=1),
            _row(VERSION_LARGE_JPEG, None, mediafil_id=2),
            _row(VERSION_SMALL_JPEG, None, mediafil_id=3),
        ]
        chosen = select_original_files(rows)
        self.assertEqual([r["mediafil_id"] for r in chosen], [1])

    def test_jpeg_only_upload_is_kept(self) -> None:
        rows = [
            _row(VERSION_UPLOADED, "20150815_122614.jpg", mediafil_id=10),
            _row(VERSION_LARGE_JPEG, None, mediafil_id=11),
            _row(VERSION_SMALL_JPEG, None, mediafil_id=12),
        ]
        chosen = select_original_files(rows)
        self.assertEqual([r["mediafil_id"] for r in chosen], [10])

    def test_pdf_version_is_kept_without_a_file_row_name(self) -> None:
        rows = [_row(VERSION_PDF, None, mediafil_id=7)]
        chosen = select_original_files(rows)
        self.assertEqual(len(chosen), 1)

    def test_raw_source_is_kept(self) -> None:
        rows = [_row(VERSION_RAW, "sheet.cr2", mediafil_id=3)]
        self.assertEqual(select_original_files(rows)[0]["mediafil_id"], 3)

    def test_derivative_only_group_selects_nothing(self) -> None:
        rows = [
            _row(VERSION_LARGE_JPEG, None, mediafil_id=2),
            _row(VERSION_SMALL_JPEG, None, mediafil_id=3),
        ]
        self.assertEqual(select_original_files(rows), [])

    def test_filename_falls_back_to_group_name(self) -> None:
        row = _row(VERSION_UPLOADED, None)
        row["id_i_samling"] = "USD_BOTANIKK_BERGEN_3820435.jpg"
        name = original_filename(row, {"filmnr_negativnr": "bgkar2005-09-20_100714.jpg"})
        self.assertEqual(name, "bgkar2005-09-20_100714.jpg")

    def test_pdf_uses_the_full_group_name(self) -> None:
        row = _row(VERSION_PDF, None)
        name = original_filename(
            row,
            {"filmnr_negativnr": "2014235-b Coniogramme fraxinea.pdf"},
        )
        self.assertEqual(name, "2014235-b Coniogramme fraxinea.pdf")
        self.assertTrue(is_pdf_media(row, name))

    def test_stored_filename_adds_extension_from_bytes(self) -> None:
        self.assertEqual(
            stored_filename(None, media_group_id=12, media_kind="jpeg"),
            "mediagruppe_12.jpg",
        )
        self.assertEqual(
            stored_filename("G1112.tif", media_group_id=1, media_kind="tiff"),
            "G1112.tif",
        )


if __name__ == "__main__":
    unittest.main()

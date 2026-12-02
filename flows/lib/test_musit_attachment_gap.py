"""An inaccessible original is a Specify attachment with metadata attributes."""

from __future__ import annotations

import re
import unittest
from unittest.mock import patch

from flows.lib.musit_attachment_gap import (
    inaccessible_attributes,
    inaccessible_remarks,
    remember_inaccessible_file,
)

_STORED_MEDIAFIL = re.compile(r"mediafil_ids?=([0-9,]+)")


class AttributeTests(unittest.TestCase):
    def test_attributes_carry_the_ids_and_a_short_reason(self) -> None:
        values = inaccessible_attributes(
            source_owner="MUSIT_BOTANIKK_FELLES",
            source_object_id=4242,
            media_group_id=13032279,
            mediafil_id=17088199,
            fil_storrelse=243_100_000,
            media_kind="image",
            reason="Unimus download failed: HTTP 500",
        )
        self.assertEqual(values["access"], "unavailable")
        self.assertEqual(values["media_group_id"], "13032279")
        self.assertEqual(values["mediafil_id"], "17088199")
        self.assertEqual(values["source_object_id"], "4242")
        self.assertEqual(values["file_bytes"], "243100000")
        self.assertLessEqual(len(values["access_error"]), 128)

    def test_remarks_do_not_look_like_a_stored_file(self) -> None:
        remarks = inaccessible_remarks(
            media_group_id=13032279,
            reason="failed mediafil_id=17088199 HTTP 500",
        )
        self.assertIsNone(_STORED_MEDIAFIL.search(remarks))
        self.assertIn("13032279", remarks)
        self.assertIn("HTTP 500", remarks)


class _Row:
    def __init__(self, name: str, value: str) -> None:
        self.name = name
        self.value = value
        self.deleted = False

    def save(self) -> None:
        self.saved = True

    def delete(self) -> None:
        self.deleted = True


class _MetaSet:
    def __init__(self) -> None:
        self.rows: list[_Row] = []

    def all(self) -> list[_Row]:
        return [row for row in self.rows if not row.deleted]

    def delete(self) -> None:
        for row in self.rows:
            row.deleted = True


class _Attachment:
    created: list[_Attachment] = []

    def __init__(self, **kwargs: object) -> None:
        self.__dict__.update(kwargs)
        self.metadata = _MetaSet()
        self.collectionobjectattachments = _MetaSet()
        self.deleted = False
        self.saved = False
        _Attachment.created.append(self)

    def save(self) -> None:
        self.saved = True

    def delete(self) -> None:
        self.deleted = True

    class objects:
        @staticmethod
        def filter(**_kwargs: object) -> "_Query":
            return _Query([att for att in _Attachment.created if not att.deleted])


class _Query:
    def __init__(self, items: list[_Attachment]) -> None:
        self._items = items

    def distinct(self) -> list[_Attachment]:
        return self._items


class _Metadata:
    class objects:
        @staticmethod
        def create(*, attachment: _Attachment, name: str, value: str) -> _Row:
            row = _Row(name, value)
            attachment.metadata.rows.append(row)
            return row


class _Link:
    created: list[dict[str, object]] = []

    class objects:
        @staticmethod
        def create(**kwargs: object) -> dict[str, object]:
            _Link.created.append(kwargs)
            link = _Row("link", "")
            kwargs["attachment"].collectionobjectattachments.rows.append(link)
            return kwargs

        @staticmethod
        def filter(**_kwargs: object) -> "_Query":
            raise AssertionError("ordinal was supplied")


class RememberTests(unittest.TestCase):
    def setUp(self) -> None:
        _Attachment.created = []
        _Link.created = []
        self._patch = patch(
            "flows.lib.musit_attachment_gap._models",
            return_value=(_Attachment, _Metadata, _Link),
        )
        self._patch.start()
        self.co = type(
            "CO",
            (),
            {"id": 3971015, "collectionmemberid": 4, "specify_model": type("M", (), {"tableId": 1})()},
        )()

    def tearDown(self) -> None:
        self._patch.stop()

    def test_remember_links_an_attachment_and_its_attributes(self) -> None:
        remember_inaccessible_file(
            co=self.co,
            source_owner="MUSIT_BOTANIKK_FELLES",
            source_object_id=4242,
            media_group_id=13032279,
            mediafil_id=17088199,
            filename="O-V-2013666-01.tif",
            fil_storrelse=243_100_000,
            media_kind="image",
            reason="HTTP 500",
            ordinal=3,
        )
        self.assertEqual(len(_Attachment.created), 1)
        att = _Attachment.created[0]
        self.assertTrue(att.saved)
        self.assertIsNone(att.attachmentlocation)
        self.assertFalse(att.ispublic)
        self.assertEqual(att.origfilename, "O-V-2013666-01.tif")
        names = {row.name: row.value for row in att.metadata.all()}
        self.assertEqual(names["access"], "unavailable")
        self.assertEqual(names["mediafil_id"], "17088199")
        self.assertEqual(names["source_object_id"], "4242")
        self.assertEqual(_Link.created[0]["collectionobject"], self.co)
        self.assertEqual(_Link.created[0]["ordinal"], 3)

    def test_remember_again_updates_the_same_attachment(self) -> None:
        kwargs = dict(
            co=self.co,
            source_owner="MUSIT_BOTANIKK_FELLES",
            source_object_id=4242,
            media_group_id=9,
            mediafil_id=8,
            filename="a.tif",
            fil_storrelse=10,
            media_kind="image",
            reason="HTTP 500",
            ordinal=1,
        )
        remember_inaccessible_file(**kwargs)
        remember_inaccessible_file(**{**kwargs, "reason": "HTTP 400"})
        self.assertEqual(len(_Attachment.created), 1)
        names = {row.name: row.value for row in _Attachment.created[0].metadata.all()}
        self.assertEqual(names["access_error"], "HTTP 400")
        self.assertEqual(len(_Link.created), 1)

    def test_a_write_failure_does_not_raise(self) -> None:
        with patch("flows.lib.musit_attachment_gap._models", side_effect=RuntimeError("db down")):
            remember_inaccessible_file(
                co=self.co,
                source_owner="MUSIT_BOTANIKK_FELLES",
                source_object_id=1,
                media_group_id=2,
                mediafil_id=3,
                filename="a.tif",
                fil_storrelse=10,
                media_kind="image",
                reason="HTTP 500",
            )


if __name__ == "__main__":
    unittest.main()

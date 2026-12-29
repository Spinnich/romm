import json

import pytest

from islands.postgresql_migration.values import clean_json, clean_text


@pytest.mark.parametrize(
    "value, expected",
    [
        ("plain", "plain"),
        ("a\x00b\x00", "ab"),
        ("\x00", ""),
        ("é😀", "é😀"),
    ],
)
def test_clean_text_drops_only_null_characters(value: str, expected: str) -> None:
    assert clean_text(value) == expected


@pytest.mark.parametrize(
    "document, expected",
    [
        (r'{"a": "x\u0000y"}', {"a": "xy"}),
        (r'{"a\u0000": "\u0000"}', {"a": ""}),
        # An escaped backslash followed by the text `u0000`, which is not a null character.
        (r'{"path": "C:\\u0000"}', {"path": "C:\\u0000"}),
        (r'{"path": "C:\\\u0000"}', {"path": "C:\\"}),
        (r'["\ud83d\ude00"]', ["😀"]),
        (r'["\uD83D"]', ["\ufffd"]),
        (r'["\ude00 \ud83d x"]', ["\ufffd \ufffd x"]),
        (r'["\ud83d\ud83d\ude00"]', ["\ufffd😀"]),
        (r'["\u00e9\n\"\u0001"]', ['é\n"\x01']),
    ],
)
def test_clean_json_changes_only_what_jsonb_refuses(
    document: str, expected: object
) -> None:
    assert json.loads(clean_json(document)) == expected


@pytest.mark.parametrize("document", ["null", "[]", '{"a": 1.10}', r'"\u00e9"'])
def test_clean_json_leaves_a_valid_document_as_it_was(document: str) -> None:
    assert clean_json(document) is document

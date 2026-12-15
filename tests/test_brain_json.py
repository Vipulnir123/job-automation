"""Tests for src/brain.py :: _extract_json (no API calls)."""
from __future__ import annotations

import pytest

from src.brain import _extract_json


def test_clean_json_object():
    out = _extract_json('{"answers": [{"id": "f0", "value": "x"}]}')
    assert out == {"answers": [{"id": "f0", "value": "x"}]}


def test_json_fenced_block_with_prose():
    text = (
        "Sure, here are the answers you asked for:\n\n"
        "```json\n"
        '{"answers": [{"id": "f1", "value": "Alice", "confidence": 0.9}]}\n'
        "```\n\n"
        "Let me know if you want changes."
    )
    out = _extract_json(text)
    assert out["answers"][0]["value"] == "Alice"


def test_fence_without_json_language_tag():
    text = "```\n{\"ok\": true}\n```"
    assert _extract_json(text) == {"ok": True}


def test_json_embedded_in_prose():
    text = 'The best answer here is {"answers": [], "note": "done"} overall.'
    out = _extract_json(text)
    assert out == {"answers": [], "note": "done"}


def test_raises_on_non_json():
    with pytest.raises(ValueError):
        _extract_json("there is no json in this sentence at all")


def test_raises_on_empty():
    with pytest.raises(ValueError):
        _extract_json("")

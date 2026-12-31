import pytest

from app.llm import LLMBadOutput, extract_json
from app import analysis


def test_extract_plain_json():
    assert extract_json('{"a": 1}') == {"a": 1}


def test_extract_from_think_and_fence():
    text = '<think>reasoning {not json}</think>\nHere you go:\n```json\n{"a": [1, 2]}\n```'
    assert extract_json(text) == {"a": [1, 2]}


def test_extract_embedded_object():
    assert extract_json('Sure! {"x": "y"} hope that helps') == {"x": "y"}


def test_extract_garbage_raises():
    with pytest.raises(LLMBadOutput):
        extract_json("no json here")


def test_invalid_report(monkeypatch):
    monkeypatch.setattr(analysis, "snapshot", lambda: {})
    monkeypatch.setattr(analysis.LMStudioClient, "chat_json", lambda *args: ({"severity":"bad"}, "stub"))
    with pytest.raises(LLMBadOutput):
        analysis.analyze()

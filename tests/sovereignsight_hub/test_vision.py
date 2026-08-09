"""Vision client: fake describe, data-URI encoding, GB10 request shape."""

from __future__ import annotations

import base64

from sovereignsight_hub.vision import (
    DEFAULT_DESCRIBE_PROMPT,
    FakeVisionClient,
    Gb10VisionClient,
    image_data_uri,
)

_JPEG = b"\xff\xd8\xff\xe0hello\xff\xd9"
_PNG = b"\x89PNG\r\n\x1a\nrest"


def test_fake_client_returns_result_and_records_call():
    client = FakeVisionClient()
    result = client.describe(_JPEG, "what is this?")
    assert result.model == "fake-vl"
    assert result.prompt == "what is this?"
    assert "image/jpeg" in result.text
    assert client.calls == [(len(_JPEG), "what is this?")]


def test_fake_client_default_prompt():
    client = FakeVisionClient(answer="a cat")
    result = client.describe(_JPEG)
    assert result.text == "a cat"
    assert result.prompt == DEFAULT_DESCRIBE_PROMPT


def test_media_type_sniffing():
    assert image_data_uri(_JPEG).startswith("data:image/jpeg;base64,")
    assert image_data_uri(_PNG).startswith("data:image/png;base64,")
    webp = b"RIFF\x00\x00\x00\x00WEBPvp8"
    assert image_data_uri(webp).startswith("data:image/webp;base64,")


def test_data_uri_roundtrips_bytes():
    uri = image_data_uri(_JPEG)
    b64 = uri.split(",", 1)[1]
    assert base64.b64decode(b64) == _JPEG


def test_gb10_request_body_is_multimodal_chat():
    client = Gb10VisionClient(vl_url="http://127.0.0.1:8003", model="qwen3-vl")
    body = client._body(_JPEG, "describe")
    assert body["model"] == "qwen3-vl"
    content = body["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "describe"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

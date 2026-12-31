"""Request limits: body size, output canvas, padding, cell count and cell bounds."""

import asyncio
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import chromacut.app as api
from chromacut.engine import pad_and_resize

client = TestClient(api.app)

CELL = {"index": 0, "name": "icon", "x": 0, "y": 0, "w": 100, "h": 100}


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (100, 100), (200, 50, 50, 255)).save(buf, "PNG")
    return buf.getvalue()


def _extract(settings):
    raw = settings if isinstance(settings, str) else json.dumps(settings)
    return client.post(
        "/api/extract",
        files={"file": ("test.png", _png(), "image/png")},
        data={"settings": raw},
    )


def _stream_upload(path: str, chunks: int, chunk_size: int, content_length: int | None = None):
    """Drive the ASGI app directly; return (status, body, chunks the app pulled)."""
    head = (
        b"--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.png\"\r\n"
        b"Content-Type: image/png\r\n\r\n"
    )
    headers = [(b"content-type", b"multipart/form-data; boundary=b")]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "headers": headers, "client": ("test", 1), "server": ("test", 80),
    }
    pulled = 0
    sent = []

    async def receive():
        nonlocal pulled
        pulled += 1
        body = head if pulled == 1 else b"x" * chunk_size
        return {"type": "http.request", "body": body, "more_body": pulled < chunks}

    async def send(message):
        sent.append(message)

    asyncio.run(api.app(scope, receive, send))
    body = b"".join(m.get("body", b"") for m in sent)
    return sent[0]["status"], json.loads(body), pulled


@pytest.mark.parametrize("route", ["analyze", "extract", "preview"])
def test_oversized_stream_is_cut_off_early(monkeypatch, route):
    monkeypatch.setattr(api, "MAX_UPLOAD_BYTES", 4096)
    monkeypatch.setattr(api, "MAX_FORM_OVERHEAD_BYTES", 1024)
    status, body, pulled = _stream_upload(f"/api/{route}", chunks=1000, chunk_size=1024)
    assert status == 413
    assert body == {"error": "File too large (max 50 MB)"}
    assert pulled <= 7


def test_oversized_content_length_is_refused_without_reading(monkeypatch):
    monkeypatch.setattr(api, "MAX_UPLOAD_BYTES", 4096)
    monkeypatch.setattr(api, "MAX_FORM_OVERHEAD_BYTES", 1024)
    status, body, pulled = _stream_upload(
        "/api/analyze", chunks=1000, chunk_size=1024, content_length=1_000_000
    )
    assert status == 413
    assert body == {"error": "File too large (max 50 MB)"}
    assert pulled == 0


@pytest.mark.parametrize("size", [16, 256, 2048])
def test_extract_accepts_output_size_in_range(size):
    resp = _extract({"cells": [CELL], "output_size": size})
    assert resp.status_code == 200
    assert Image.open(io.BytesIO(resp.content)).size == (size, size)


@pytest.mark.parametrize("size", [15, 2049, 100_000, 0, -1, 512.5, "512", None, True])
def test_extract_rejects_bad_output_size(size):
    resp = _extract({"cells": [CELL], "output_size": size})
    assert resp.status_code == 400
    assert "output_size" in resp.json()["error"]


@pytest.mark.parametrize("padding", [0, 0.3, 0.49])
def test_extract_accepts_padding_in_range(padding):
    assert _extract({"cells": [CELL], "padding": padding}).status_code == 200


@pytest.mark.parametrize("padding", [-0.1, 0.5, 1, 5, "0.1", None, True, float("nan"), float("inf"), 10**400])
def test_extract_rejects_bad_padding(padding):
    resp = _extract({"cells": [CELL], "padding": padding})
    assert resp.status_code == 400
    assert "padding" in resp.json()["error"]


def test_extract_accepts_the_maximum_cell_count():
    resp = _extract({"cells": [CELL] * api.MAX_CELLS, "output_size": 16})
    assert resp.status_code == 200


@pytest.mark.parametrize("cells", [[], [CELL] * 201, "cells", None, {"0": CELL}, ["cell"], [None]])
def test_extract_rejects_bad_cells(cells):
    resp = _extract({"cells": cells})
    assert resp.status_code == 400
    assert "cell" in resp.json()["error"]


@pytest.mark.parametrize("field", ["w", "h"])
@pytest.mark.parametrize("value", [0, -1, 0.4, "10", None, True, float("nan"), float("inf")])
def test_extract_rejects_bad_cell_dimensions(field, value):
    resp = _extract({"cells": [{**CELL, field: value}]})
    assert resp.status_code == 400
    assert "cell" in resp.json()["error"]


@pytest.mark.parametrize("field", ["x", "y"])
@pytest.mark.parametrize("value", ["0", None, float("nan"), float("-inf"), 10**400])
def test_extract_rejects_bad_cell_origin(field, value):
    assert _extract({"cells": [{**CELL, field: value}]}).status_code == 400


@pytest.mark.parametrize("name", [None, 7, ["a"]])
def test_extract_rejects_non_string_names(name):
    assert _extract({"cells": [{**CELL, "name": name}]}).status_code == 400


def test_extract_still_clamps_cells_that_overhang_the_image():
    resp = _extract({"cells": [{**CELL, "x": -20, "y": 90, "w": 500, "h": 500}], "output_size": 64})
    assert resp.status_code == 200


def test_extract_defaults_to_the_whole_image():
    resp = _extract({})
    assert resp.status_code == 200
    assert Image.open(io.BytesIO(resp.content)).size == (512, 512)


@pytest.mark.parametrize("route", ["extract", "preview"])
@pytest.mark.parametrize("settings", ["[]", "1", "null", '"x"'])
def test_settings_must_be_an_object(route, settings):
    resp = client.post(
        f"/api/{route}",
        files={"file": ("test.png", _png(), "image/png")},
        data={"settings": settings},
    )
    assert resp.status_code == 400


def test_preview_rejects_infinite_bounds():
    resp = client.post(
        "/api/preview",
        files={"file": ("test.png", _png(), "image/png")},
        data={"settings": '{"x": 0, "y": 0, "w": Infinity, "h": 50}'},
    )
    assert resp.status_code == 400


@pytest.mark.parametrize("kwargs", [
    {"canvas_size": 0}, {"canvas_size": -5},
    {"padding_pct": -0.1}, {"padding_pct": 1.0}, {"padding_pct": float("nan")},
])
def test_engine_rejects_impossible_canvas(kwargs):
    with pytest.raises(ValueError):
        pad_and_resize(Image.new("RGBA", (10, 10), (1, 2, 3, 255)), **kwargs)


def test_extract_limits_the_total_output():
    at_limit = {"cells": [CELL] * 16, "output_size": 2048}
    assert api.MAX_EXPORT_PIXELS == 16 * 2048**2
    assert _extract(at_limit).status_code == 200
    resp = _extract({**at_limit, "cells": [CELL] * 17})
    assert resp.status_code == 400
    assert "Export fewer cells" in resp.json()["error"]


def test_extract_limits_the_total_cropped_area(monkeypatch):
    monkeypatch.setattr(api, "MAX_SOURCE_PIXELS", 30_000)
    assert _extract({"cells": [CELL] * 3, "output_size": 16}).status_code == 200
    # Bounds are clamped to the 100x100 image before they are counted.
    assert _extract({"cells": [{**CELL, "w": 9999}], "output_size": 16}).status_code == 200
    resp = _extract({"cells": [{}] * 4, "output_size": 16})
    assert resp.status_code == 400
    assert "Export fewer cells" in resp.json()["error"]


def test_every_cell_of_a_dense_detected_sheet_can_be_exported():
    sheet = Image.new("RGB", (2000, 2000), (0, 255, 0))
    for row in range(7):
        for col in range(10):
            sheet.paste((200, 50, 50), (col * 200 + 40, row * 285 + 30, col * 200 + 160, row * 285 + 250))
    buf = io.BytesIO()
    sheet.save(buf, "PNG")
    files = {"file": ("sheet.png", buf.getvalue(), "image/png")}
    cells = client.post("/api/analyze", files=files).json()["cells"]
    assert len(cells) == 70
    settings = json.dumps({"cells": [{**c, "name": f"icon-{c['index']}"} for c in cells]})
    assert client.post("/api/extract", files=files, data={"settings": settings}).status_code == 200

"""FastAPI application with extraction and guide endpoints."""

import base64
import io
import json
import math
import re
import warnings
import zipfile
from pathlib import Path

import markdown
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from starlette.exceptions import HTTPException

from chromacut.engine import despill_crop, despill_extract, pad_and_resize
from chromacut.grid import analyze_image
from chromacut.utils import sanitize_name

STATIC_DIR = Path(__file__).parent / "static"
GUIDES_DIR = Path(__file__).parent / "guides"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_FORM_OVERHEAD_BYTES = 1024 * 1024  # multipart framing plus the settings field

# Export limits. The UI offers 256-1024 px and 0-30% padding.
MIN_OUTPUT_SIZE = 16
MAX_OUTPUT_SIZE = 2048
MAX_PADDING = 0.5  # exclusive
MAX_CELLS = 200  # a cell is at least 5% x 10% of the sheet, so detection finds no more
MAX_EXPORT_PIXELS = 64 * 1024 * 1024  # all output canvases together
MAX_SOURCE_PIXELS = 256_000_000  # all cropped cells together

# Decompression-bomb guard: cap the total pixel count Pillow will decode and
# promote its soft warning to a hard error. A small file can still expand to a
# huge raster on load(); without this, the byte-size cap above wouldn't stop it.
# ~64 MP (≈8000×8000) is far above any real chroma-key icon sheet. The resulting
# DecompressionBombError/Warning is caught by each endpoint's try/except → 400.
Image.MAX_IMAGE_PIXELS = 64_000_000
warnings.simplefilter("error", Image.DecompressionBombWarning)

TOO_LARGE = {"error": "File too large (max 50 MB)"}


class _BodyTooLarge(HTTPException):
    """An HTTPException so FastAPI's form parsing re-raises it unchanged."""

    def __init__(self) -> None:
        super().__init__(status_code=413)


class _BodyLimitMiddleware:
    """Stop reading a request body once it exceeds the upload limit.

    Starlette spools the whole multipart body to disk before an endpoint runs,
    so the per-file check in `_read_image` alone cannot stop a long upload.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = MAX_UPLOAD_BYTES + MAX_FORM_OVERHEAD_BYTES
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await JSONResponse(TOO_LARGE, status_code=413)(scope, receive, send)
            return

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise _BodyTooLarge
            return message

        await self.app(scope, limited_receive, send)


app = FastAPI(title="chromacut")
app.add_middleware(_BodyLimitMiddleware)


@app.exception_handler(_BodyTooLarge)
async def _body_too_large(request, exc):
    return JSONResponse(TOO_LARGE, status_code=413)

# Serve static files (CSS, JS)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Guide cache
_guide_cache: dict[str, str] = {}


@app.get("/", response_class=HTMLResponse)
async def index():
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return HTMLResponse(index_file.read_text())
    return HTMLResponse("<h1>chromacut</h1><p>Static files not found.</p>")


async def _read_image(file: UploadFile, mode: str | None = None) -> Image.Image | JSONResponse:
    contents = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(contents) > MAX_UPLOAD_BYTES:
        return JSONResponse(TOO_LARGE, status_code=413)
    try:
        img = Image.open(io.BytesIO(contents))
        if mode is not None:
            img = img.convert(mode)
        img.load()
    except Exception:
        return JSONResponse({"error": "Invalid image file"}, status_code=400)
    return img


@app.post("/api/analyze")
async def analyze(file: UploadFile = File(...)):
    img = await _read_image(file)
    if isinstance(img, JSONResponse):
        return img
    result = analyze_image(img)

    # Generate despilled preview crops for each cell
    img_rgba = img.convert("RGBA")
    previews = []
    for cell in result["cells"]:
        preview = despill_crop(img_rgba, cell)
        buf_preview = io.BytesIO()
        preview.save(buf_preview, "PNG")
        b64 = base64.b64encode(buf_preview.getvalue()).decode("ascii")
        previews.append(f"data:image/png;base64,{b64}")
    result["previews"] = previews

    return JSONResponse(result)


def _is_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        return False


def _export_settings_error(config) -> str | None:
    """Describe the first invalid /api/extract setting, or return None."""
    if not isinstance(config, dict):
        return "Settings must be a JSON object"

    size = config.get("output_size", 512)
    if type(size) is not int or not MIN_OUTPUT_SIZE <= size <= MAX_OUTPUT_SIZE:
        return f"output_size must be an integer from {MIN_OUTPUT_SIZE} to {MAX_OUTPUT_SIZE}"

    padding = config.get("padding", 0.15)
    if not _is_number(padding) or not 0 <= padding < MAX_PADDING:
        return f"padding must be at least 0 and less than {MAX_PADDING}"

    cells = config.get("cells", [{}])
    if not isinstance(cells, list) or not 1 <= len(cells) <= MAX_CELLS:
        return f"cells must be a list of 1 to {MAX_CELLS} items"
    if len(cells) * size * size > MAX_EXPORT_PIXELS:
        return "Too many cells at this output_size. Export fewer cells or choose a smaller size"
    for cell in cells:
        if not isinstance(cell, dict) or not isinstance(cell.get("name", ""), str):
            return "Each cell must be an object with a text name"
        if not all(_is_number(cell.get(key, 0)) for key in ("x", "y")):
            return "cell x and y must be numbers"
        if not all(_is_number(cell.get(key, 1)) and cell.get(key, 1) >= 1 for key in ("w", "h")):
            return "cell w and h must be at least 1"
    return None


@app.post("/api/extract")
async def extract(file: UploadFile = File(...), settings: str = Form(...)):
    try:
        config = json.loads(settings)
    except (json.JSONDecodeError, TypeError):
        return JSONResponse({"error": "Invalid settings JSON"}, status_code=400)

    if error := _export_settings_error(config):
        return JSONResponse({"error": error}, status_code=400)

    img = await _read_image(file, mode="RGBA")
    if isinstance(img, JSONResponse):
        return img

    output_size = config.get("output_size", 512)
    padding = config.get("padding", 0.15)
    art_style = config.get("art_style", "lanczos")
    resample = "nearest" if art_style == "pixel" else "lanczos"
    cells = config.get("cells", [{"index": 0, "name": "icon"}])

    # Clamp the client-provided bounds to the image
    crops = []
    for cell_req in cells:
        name = sanitize_name(cell_req.get("name", f"icon-{cell_req.get('index', 0)}"))

        cx = max(0, min(cell_req.get("x", 0), img.width - 1))
        cy = max(0, min(cell_req.get("y", 0), img.height - 1))
        cw = min(cell_req.get("w", img.width), img.width - cx)
        ch = min(cell_req.get("h", img.height), img.height - cy)
        crops.append((name, cx, cy, cw, ch))

    if sum(cw * ch for _, _, _, cw, ch in crops) > MAX_SOURCE_PIXELS:
        return JSONResponse(
            {"error": "The cells cover too many pixels. Export fewer cells at a time"},
            status_code=400,
        )

    def render(cx, cy, cw, ch) -> bytes:
        processed = despill_extract(img.crop((cx, cy, cx + cw, cy + ch)))
        png_buf = io.BytesIO()
        pad_and_resize(processed, output_size, padding, resample).save(png_buf, "PNG")
        return png_buf.getvalue()

    if len(crops) == 1:
        name, *bounds = crops[0]
        return Response(
            content=render(*bounds),
            media_type="image/png",
            headers={"Content-Disposition": f'attachment; filename="{name}.png"'},
        )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, *bounds in crops:
            zf.writestr(f"{name}.png", render(*bounds))
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=chromacut-export.zip"},
    )


@app.post("/api/preview")
async def preview(file: UploadFile = File(...), settings: str = Form(...)):
    try:
        config = json.loads(settings)
    except (json.JSONDecodeError, TypeError):
        return JSONResponse({"error": "Invalid settings JSON"}, status_code=400)

    try:
        cx = int(config["x"])
        cy = int(config["y"])
        cw = int(config["w"])
        ch = int(config["h"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return JSONResponse({"error": "Missing or non-numeric bounds (x, y, w, h required)"}, status_code=400)

    img = await _read_image(file, mode="RGBA")
    if isinstance(img, JSONResponse):
        return img

    cx = max(0, min(cx, img.width - 1))
    cy = max(0, min(cy, img.height - 1))
    cw = min(cw, img.width - cx)
    ch = min(ch, img.height - cy)

    if cw < 20 or ch < 20:
        return JSONResponse({"error": "Crop area too small (min 20x20)"}, status_code=400)

    cell = {"x": cx, "y": cy, "w": cw, "h": ch}
    result = despill_crop(img, cell)
    buf = io.BytesIO()
    result.save(buf, "PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return JSONResponse({"preview": f"data:image/png;base64,{b64}"})


@app.get("/api/guides/{topic}")
async def get_guide(topic: str):
    # Allowlist the topic: guide slugs are lowercase-alphanumeric + hyphen. This
    # blocks path traversal (encoded dot-segments, separators) and bounds the
    # cache keyspace before the topic touches the filesystem.
    if not re.fullmatch(r"[a-z0-9-]{1,64}", topic):
        return JSONResponse({"error": "Guide not found"}, status_code=404)
    if topic in _guide_cache:
        return JSONResponse({"html": _guide_cache[topic]})

    md_file = GUIDES_DIR / f"{topic}.md"
    if not md_file.exists():
        return JSONResponse({"error": "Guide not found"}, status_code=404)

    html = markdown.markdown(md_file.read_text(), extensions=["fenced_code", "tables"])
    _guide_cache[topic] = html
    return JSONResponse({"html": html})

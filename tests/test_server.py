import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import io

from PIL import Image

from cloudflare_image_mcp.server import (
    CloudflareError,
    ImageFormatError,
    UnsupportedImageFormatError,
    ValidationError,
    _call_cloudflare,
    _decode_image_response,
    detect_image_format,
    ensure_png_bytes,
    generate_image,
    load_credentials,
    mcp,
    normalize_model,
    project_root,
    resolve_output_path,
    validate_height,
    validate_prompt,
    validate_steps,
    validate_width,
)


def _make_png_bytes(color: str = "red", size: tuple[int, int] = (4, 4)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(color: str = "blue", size: tuple[int, int] = (4, 4)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


class FakeResponse:
    def __init__(self, status_code: int, body: object, text: str | None = None):
        self.status_code = status_code
        self._body = body
        if text is None:
            self.text = body if isinstance(body, str) else json.dumps(body)
        else:
            self.text = text
        self.headers = {}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        if isinstance(self.text, str):
            return json.loads(self.text)
        return self._body

    async def aiter_bytes(self, chunk_size):
        yield self.text.encode()


class FakeClient:
    def __init__(self, response: FakeResponse):
        self.response = response
        self.requests: list[tuple[str, dict]] = []

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs):
        assert method == "POST"
        self.requests.append((url, kwargs))
        yield self.response

    async def aclose(self):
        return None


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.mark.asyncio
async def test_mcp_exposes_generate_image():
    tools = await mcp.list_tools()
    assert any(tool.name == "generate_image" for tool in tools)


def test_normalize_model_aliases():
    assert normalize_model("flux-2-klein-4b") == "flux-2-klein-4b"
    assert normalize_model("@cf/black-forest-labs/flux-1-schnell") == "flux-1-schnell"
    with pytest.raises(ValidationError):
        normalize_model("nope")


def test_validate_prompt():
    assert validate_prompt("hi") == "hi"
    with pytest.raises(ValidationError):
        validate_prompt("")
    with pytest.raises(ValidationError):
        validate_prompt("x" * 2049)


def test_validate_steps_width_height():
    assert validate_steps(4) == 4
    with pytest.raises(ValidationError):
        validate_steps(0)
    with pytest.raises(ValidationError):
        validate_steps(9)
    assert validate_width(512) == 512
    with pytest.raises(ValidationError):
        validate_width(10)
    assert validate_height(512) == 512
    with pytest.raises(ValidationError):
        validate_height(5000)


def test_load_credentials(tmp_path):
    path = tmp_path / "cloudflare.env"
    path.write_text(
        'CLOUDFLARE_ACCOUNT_ID="acct123"\n'
        "CLOUDFLARE_API_TOKEN=token456\n",
        encoding="utf-8",
    )
    account_id, token = load_credentials(path)
    assert account_id == "acct123"
    assert token == "token456"
    with pytest.raises(FileNotFoundError):
        load_credentials(tmp_path / "missing.env")


def test_resolve_output_path_security(tmp_path):
    base = tmp_path / "project"
    base.mkdir()

    resolved = resolve_output_path("images/out.png", base_dir=base)
    assert resolved == (base / "images" / "out.png").resolve()
    assert resolved.parent.exists()

    with pytest.raises(ValidationError):
        resolve_output_path("../escape.png", base_dir=base)
    with pytest.raises(ValidationError):
        resolve_output_path(str(base.parent / "escape.png"), base_dir=base)

    # symlink escape
    link = base / "link"
    link.symlink_to(base.parent)
    with pytest.raises(ValidationError):
        resolve_output_path("link/escape.png", base_dir=base)

    # existing file, no overwrite
    existing = base / "exists.png"
    existing.write_bytes(b"x")
    with pytest.raises(ValidationError):
        resolve_output_path("exists.png", base_dir=base)
    overwritten = resolve_output_path("exists.png", base_dir=base, overwrite=True)
    assert overwritten == existing.resolve()


def test_project_root_uses_cwd_or_environment_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert project_root() == tmp_path
    assert resolve_output_path("from-cwd.png").parent == tmp_path

    override = tmp_path / "explicit-root"
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_ROOT", str(override))
    assert project_root() == override
    output = resolve_output_path("nested/image.png")
    assert output == override / "nested/image.png"
    assert output.parent.is_dir()

    output_override = tmp_path / "output-root"
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_OUTPUT_ROOT", str(output_override))
    assert resolve_output_path("output.png").parent == output_override


@pytest.mark.asyncio
async def test_call_cloudflare_flux_schnell():
    payload_bytes = b"PNGDATA-schnell"
    b64 = _b64(payload_bytes)
    response = FakeResponse(200, {"success": True, "result": {"image": b64}})
    client = FakeClient(response)

    data = await _call_cloudflare(
        "flux-1-schnell",
        "a prompt",
        {"steps": 3},
        "acct",
        "token",
        http_client=client,
    )
    assert data == payload_bytes
    url, kwargs = client.requests[0]
    assert "flux-1-schnell" in url
    assert kwargs["json"] == {"prompt": "a prompt", "steps": 3}
    assert kwargs["headers"]["Authorization"] == "Bearer token"


@pytest.mark.asyncio
async def test_call_cloudflare_flux_klein_multipart():
    payload_bytes = b"PNGDATA-klein"
    b64 = _b64(payload_bytes)
    response = FakeResponse(200, {"result": {"image": b64}})
    client = FakeClient(response)

    data = await _call_cloudflare(
        "flux-2-klein-4b",
        "another prompt",
        {"width": 512, "height": 768, "guidance": 2.5, "seed": 7},
        "acct",
        "token",
        http_client=client,
    )
    assert data == payload_bytes
    url, kwargs = client.requests[0]
    assert "flux-2-klein-4b" in url
    files = kwargs["files"]
    assert files["prompt"] == (None, "another prompt")
    assert files["width"] == (None, "512")
    assert files["height"] == (None, "768")
    assert files["guidance"] == (None, "2.5")
    assert files["seed"] == (None, "7")


@pytest.mark.asyncio
async def test_call_cloudflare_data_uri_and_error():
    payload_bytes = b"PNGDATA-uri"
    b64 = _b64(payload_bytes)
    data_uri = "data:image/png;base64," + b64
    response = FakeResponse(200, {"result": {"image": data_uri}})
    client = FakeClient(response)
    data = await _call_cloudflare(
        "flux-2-klein-4b",
        "p",
        {"width": 256, "height": 256},
        "acct",
        "token",
        http_client=client,
    )
    assert data == payload_bytes

    err_response = FakeResponse(400, {"success": False, "errors": [{"message": "bad param"}]})
    err_client = FakeClient(err_response)
    with pytest.raises(CloudflareError, match="HTTP 400"):
        await _call_cloudflare(
            "flux-1-schnell",
            "p",
            {"steps": 4},
            "acct",
            "token",
            http_client=err_client,
        )

    invalid = FakeResponse(200, None, text="not json")
    invalid._body = ValueError("boom")
    # make json() raise
    class BadResponse(FakeResponse):
        def json(self):
            raise ValueError("bad json")

    bad_client = FakeClient(BadResponse(200, None, text="not json"))
    with pytest.raises(CloudflareError):
        await _call_cloudflare(
            "flux-2-klein-4b",
            "p",
            {"width": 256, "height": 256},
            "acct",
            "token",
            http_client=bad_client,
        )


@pytest.mark.asyncio
async def test_generate_image_tool_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_LEGACY_AUTO_APPROVE_USD", "0.01")
    monkeypatch.setenv("CLOUDFLARE_CREDENTIALS_PATH", str(tmp_path / "cf.env"))
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_ROOT", str(tmp_path / "project"))
    (tmp_path / "cf.env").write_text(
        "CLOUDFLARE_ACCOUNT_ID=acct\nCLOUDFLARE_API_TOKEN=tok\n", encoding="utf-8"
    )
    (tmp_path / "project").mkdir()

    png_bytes = _make_png_bytes()
    mock = AsyncMock(return_value=png_bytes)
    monkeypatch.setattr("cloudflare_image_mcp.server._call_cloudflare", mock)

    result = await generate_image(
        prompt="draw a cat",
        model="flux-2-klein-4b",
        output_path="cat.png",
        width=512,
        height=512,
    )
    assert result["model"] == "@cf/black-forest-labs/flux-2-klein-4b"
    out = Path(result["output_path"])
    assert out.read_bytes() == png_bytes
    assert out.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert out.parent == (tmp_path / "project").resolve()

    # no overwrite by default
    with pytest.raises(ValidationError):
        await generate_image(
            prompt="draw a cat",
            model="flux-2-klein-4b",
            output_path="cat.png",
        )


@pytest.mark.asyncio
async def test_generate_image_tool_flux_schnell(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_LEGACY_AUTO_APPROVE_USD", "0.01")
    monkeypatch.setenv("CLOUDFLARE_CREDENTIALS_PATH", str(tmp_path / "cf.env"))
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_ROOT", str(tmp_path / "project"))
    (tmp_path / "cf.env").write_text(
        "CLOUDFLARE_ACCOUNT_ID=acct\nCLOUDFLARE_API_TOKEN=tok\n", encoding="utf-8"
    )
    (tmp_path / "project").mkdir()

    png_bytes = _make_png_bytes("green")
    mock = AsyncMock(return_value=png_bytes)
    monkeypatch.setattr("cloudflare_image_mcp.server._call_cloudflare", mock)

    result = await generate_image(
        prompt="schnell prompt",
        model="flux-1-schnell",
        steps=8,
    )
    assert result["model"] == "@cf/black-forest-labs/flux-1-schnell"
    assert Path(result["output_path"]).read_bytes() == png_bytes
    assert Path(result["output_path"]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    # verify params passed
    args, kwargs = mock.call_args
    assert args[2]["steps"] == 8


@pytest.mark.asyncio
async def test_generate_image_converts_jpeg_to_png(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_LEGACY_AUTO_APPROVE_USD", "0.01")
    monkeypatch.setenv("CLOUDFLARE_CREDENTIALS_PATH", str(tmp_path / "cf.env"))
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_ROOT", str(tmp_path / "project"))
    (tmp_path / "cf.env").write_text(
        "CLOUDFLARE_ACCOUNT_ID=acct\nCLOUDFLARE_API_TOKEN=tok\n", encoding="utf-8"
    )
    (tmp_path / "project").mkdir()

    jpeg_bytes = _make_jpeg_bytes()
    mock = AsyncMock(return_value=jpeg_bytes)
    monkeypatch.setattr("cloudflare_image_mcp.server._call_cloudflare", mock)

    result = await generate_image(
        prompt="draw a dog",
        model="flux-2-klein-4b",
        output_path="dog.png",
        width=512,
        height=512,
    )
    out = Path(result["output_path"])
    data = out.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert data != jpeg_bytes
    # verify it is a valid PNG with expected dimensions
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "PNG"
        assert image.size == (4, 4)


def test_ensure_png_bytes_preserves_png():
    png_bytes = _make_png_bytes()
    assert ensure_png_bytes(png_bytes) == png_bytes
    assert detect_image_format(png_bytes) == "png"


def test_ensure_png_bytes_converts_jpeg():
    jpeg_bytes = _make_jpeg_bytes()
    png_bytes = ensure_png_bytes(jpeg_bytes)
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    assert png_bytes != jpeg_bytes
    assert detect_image_format(jpeg_bytes) == "jpeg"


def test_ensure_png_bytes_rejects_unknown():
    with pytest.raises((UnsupportedImageFormatError, ImageFormatError, ValueError)):
        ensure_png_bytes(b"not an image at all")


def test_detect_image_format_unknown_returns_none():
    assert detect_image_format(b"garbage") is None

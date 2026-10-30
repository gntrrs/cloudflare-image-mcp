"""Cloudflare Workers AI image generation MCP server.

Transport: stdio. Credentials are read from a private file, never from CLI args.
"""

from __future__ import annotations

import base64
import io
import os
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx
from PIL import Image
from mcp.server.mcpserver import MCPServer

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_CREDENTIALS_PATH = Path.home() / ".config" / "opencode" / "secrets" / "cloudflare.env"

MODEL_ALIASES: dict[str, str] = {
    "flux-1-schnell": "flux-1-schnell",
    "flux-2-klein-4b": "flux-2-klein-4b",
    "@cf/black-forest-labs/flux-1-schnell": "flux-1-schnell",
    "@cf/black-forest-labs/flux-2-klein-4b": "flux-2-klein-4b",
}

MODEL_IDS: dict[str, str] = {
    "flux-1-schnell": "@cf/black-forest-labs/flux-1-schnell",
    "flux-2-klein-4b": "@cf/black-forest-labs/flux-2-klein-4b",
}

API_URL_TEMPLATE = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"

PROMPT_MIN_LENGTH = 1
PROMPT_MAX_LENGTH = 2048

STEPS_MIN = 1
STEPS_MAX = 8
STEPS_DEFAULT = 4

WIDTH_MIN = 256
WIDTH_MAX = 1920
WIDTH_DEFAULT = 1024

HEIGHT_MIN = 256
HEIGHT_MAX = 1920
HEIGHT_DEFAULT = 768

HTTP_TIMEOUT_SECONDS = 180.0

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"

mcp = MCPServer(
    "cloudflare-image-mcp",
    title="Cloudflare Image MCP",
    description="Generate images with Cloudflare Workers AI (FLUX).",
)


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def credentials_path() -> Path:
    override = os.environ.get("CLOUDFLARE_CREDENTIALS_PATH") or os.environ.get("CLOUDFLARE_ENV_FILE")
    if override:
        return Path(override).expanduser()
    return DEFAULT_CREDENTIALS_PATH


def load_credentials(path: Optional[Path] = None) -> tuple[str, str]:
    """Read account id and API token from the private env file."""
    if path is None:
        path = credentials_path()
    path = Path(path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"credentials file not found: {path}")
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    account_id = values.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    api_token = values.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not account_id:
        raise ValueError("CLOUDFLARE_ACCOUNT_ID is missing in credentials file")
    if not api_token:
        raise ValueError("CLOUDFLARE_API_TOKEN is missing in credentials file")
    return account_id, api_token


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


class ValidationError(ValueError):
    """Raised when a tool parameter is invalid."""

def normalize_model(model: Any) -> str:
    if not isinstance(model, str) or not model.strip():
        raise ValidationError("model must be a non-empty string")
    key = model.strip()
    lowered = key.lower()
    for alias, canonical in MODEL_ALIASES.items():
        if alias.lower() == lowered:
            return canonical
    raise ValidationError(
        f"unsupported model {model!r}; use 'flux-1-schnell' or 'flux-2-klein-4b'"
    )


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError as exc:
            raise ValidationError(f"{name} must be an integer") from exc
    raise ValidationError(f"{name} must be an integer")


def _as_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValidationError(f"{name} must be a number")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError as exc:
            raise ValidationError(f"{name} must be a number") from exc
    raise ValidationError(f"{name} must be a number")


def validate_prompt(prompt: Any) -> str:
    if not isinstance(prompt, str):
        raise ValidationError("prompt must be a string")
    if len(prompt) < PROMPT_MIN_LENGTH:
        raise ValidationError("prompt must not be empty")
    if len(prompt) > PROMPT_MAX_LENGTH:
        raise ValidationError(
            f"prompt must be at most {PROMPT_MAX_LENGTH} characters"
        )
    return prompt


def validate_steps(value: Any) -> int:
    steps = _as_int(value, "steps")
    if steps < STEPS_MIN or steps > STEPS_MAX:
        raise ValidationError(
            f"steps must be between {STEPS_MIN} and {STEPS_MAX}"
        )
    return steps


def validate_width(value: Any) -> int:
    width = _as_int(value, "width")
    if width < WIDTH_MIN or width > WIDTH_MAX:
        raise ValidationError(
            f"width must be between {WIDTH_MIN} and {WIDTH_MAX}"
        )
    return width


def validate_height(value: Any) -> int:
    height = _as_int(value, "height")
    if height < HEIGHT_MIN or height > HEIGHT_MAX:
        raise ValidationError(
            f"height must be between {HEIGHT_MIN} and {HEIGHT_MAX}"
        )
    return height


# ---------------------------------------------------------------------------
# Path security
# ---------------------------------------------------------------------------


def project_root() -> Path:
    override = os.environ.get("CLOUDFLARE_IMAGE_MCP_ROOT")
    if override:
        return Path(override).expanduser()
    return Path.cwd()


def resolve_output_path(
    output_path: Optional[str],
    *,
    overwrite: bool = False,
    base_dir: Optional[Path] = None,
) -> Path:
    """Resolve output_path inside base_dir, rejecting traversal/symlink escapes."""
    if base_dir is None:
        base_dir = project_root()
    base = Path(base_dir).expanduser().resolve()
    if not base.exists():
        base.mkdir(parents=True, exist_ok=True)
        base = base.resolve()

    if output_path is None or (isinstance(output_path, str) and output_path.strip() == ""):
        candidate = base / f"generated-image-{int(time.time())}-{uuid.uuid4().hex[:8]}.png"
    else:
        if not isinstance(output_path, str):
            raise ValidationError("output_path must be a string")
        raw = Path(output_path).expanduser()
        if raw.is_absolute():
            candidate = raw
        else:
            candidate = base / raw

    # Resolve symlinks for existing components; non-existent tail stays as given.
    try:
        resolved = candidate.resolve(strict=False)
    except RuntimeError as exc:
        raise ValidationError(f"invalid output_path: {exc}") from exc

    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ValidationError(
            "output_path must stay inside the current project directory"
        ) from exc

    # Reject symlink escapes even when resolve() followed them (already covered by
    # relative_to), but also refuse replacing a symlink target outside base.
    if resolved.exists() and resolved.is_symlink():
        try:
            resolved.resolve(strict=True).relative_to(base)
        except ValueError as exc:
            raise ValidationError("output_path symlink escapes project directory") from exc

    if resolved.exists() and not overwrite:
        raise ValidationError(
            f"output file already exists: {resolved}; set overwrite=true to replace"
        )

    resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved


# ---------------------------------------------------------------------------
# HTTP handling
# ---------------------------------------------------------------------------


class CloudflareError(RuntimeError):
    """Raised when Cloudflare returns an error."""


class UnsupportedImageFormatError(CloudflareError, ValidationError):
    """Raised when decoded image bytes are not a recognized/convertible format."""


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except Exception:
        text = response.text.strip()
        return text[:500] if text else f"HTTP {response.status_code}"
    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            messages = []
            for item in errors:
                if isinstance(item, dict):
                    messages.append(str(item.get("message", item)))
                else:
                    messages.append(str(item))
            if messages:
                return "; ".join(messages)
        if body.get("success") is False:
            return str(body.get("message") or body)
        message = body.get("message")
        if message:
            return str(message)
    text = response.text.strip()
    return text[:500] if text else f"HTTP {response.status_code}"


def _decode_image_response(response: httpx.Response) -> bytes:
    if response.status_code >= 400:
        raise CloudflareError(
            f"Cloudflare request failed (HTTP {response.status_code}): "
            f"{_error_message(response)}"
        )
    try:
        body = response.json()
    except Exception as exc:
        raise CloudflareError("Cloudflare response is not valid JSON") from exc
    if not isinstance(body, dict):
        raise CloudflareError("Cloudflare response is not a JSON object")

    result = body.get("result", body)
    if not isinstance(result, dict):
        raise CloudflareError("Cloudflare response has no result object")

    image_b64 = result.get("image")
    if not isinstance(image_b64, str) or not image_b64.strip():
        raise CloudflareError("Cloudflare response does not contain result.image")

    image_b64 = image_b64.strip()
    if image_b64.startswith("data:") and "," in image_b64:
        image_b64 = image_b64.split(",", 1)[1]

    try:
        data = base64.b64decode(image_b64, validate=False)
    except Exception as exc:
        raise CloudflareError("Cloudflare returned invalid base64 image data") from exc
    if not data:
        raise CloudflareError("Cloudflare returned an empty image")
    return data


async def _call_cloudflare(
    canonical_model: str,
    prompt: str,
    params: dict[str, Any],
    account_id: str,
    api_token: str,
    http_client: Optional[httpx.AsyncClient] = None,
) -> bytes:
    model_id = MODEL_IDS[canonical_model]
    url = API_URL_TEMPLATE.format(account_id=account_id, model=model_id)
    headers = {"Authorization": f"Bearer {api_token}"}
    owns_client = http_client is None
    client = http_client if http_client is not None else httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        if canonical_model == "flux-1-schnell":
            payload = {"prompt": prompt}
            if "steps" in params and params["steps"] is not None:
                payload["steps"] = params["steps"]
            response = await client.post(url, json=payload, headers=headers)
        else:
            files: dict[str, Any] = {"prompt": (None, prompt)}
            if params.get("width") is not None:
                files["width"] = (None, str(params["width"]))
            if params.get("height") is not None:
                files["height"] = (None, str(params["height"]))
            if params.get("guidance") is not None:
                files["guidance"] = (None, str(params["guidance"]))
            if params.get("seed") is not None:
                files["seed"] = (None, str(params["seed"]))
            response = await client.post(url, files=files, headers=headers)
        return _decode_image_response(response)
    finally:
        if owns_client:
            await client.aclose()


# ---------------------------------------------------------------------------
# Image format normalization
# ---------------------------------------------------------------------------


def detect_image_format(data: bytes) -> Optional[str]:
    """Best-effort detection of the real image format from file bytes."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    data = bytes(data)
    if not data:
        return None
    if data.startswith(PNG_SIGNATURE):
        return "png"
    if data.startswith(JPEG_SIGNATURE):
        return "jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"BM"):
        return "bmp"
    if data.startswith(b"II*\x00") or data.startswith(b"MM\x00*"):
        return "tiff"
    try:
        with Image.open(io.BytesIO(data)) as image:
            return (image.format or "").lower() or None
    except Exception:
        return None


def _convert_image_to_png(data: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if image.format == "PNG" and bytes(data).startswith(PNG_SIGNATURE):
                return bytes(data)
            if image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in getattr(image, "info", {})
            ):
                converted = image.convert("RGBA")
            else:
                converted = image.convert("RGB")
            output = io.BytesIO()
            converted.save(output, format="PNG")
            png_bytes = output.getvalue()
            if not png_bytes.startswith(PNG_SIGNATURE):
                raise UnsupportedImageFormatError(
                    "failed to produce a valid PNG image"
                )
            return png_bytes
    except UnsupportedImageFormatError:
        raise
    except Exception as exc:
        raise UnsupportedImageFormatError(
            f"unrecognized or unsupported image format: {exc}"
        ) from exc


def ensure_png_bytes(data: bytes) -> bytes:
    """Return authentic PNG bytes, converting other supported formats."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValidationError("image data must be bytes")
    data = bytes(data)
    if not data:
        raise UnsupportedImageFormatError("Cloudflare returned an empty image")
    if data.startswith(PNG_SIGNATURE):
        # Validate it is actually a readable PNG without recoding.
        try:
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                if image.format != "PNG":
                    raise UnsupportedImageFormatError(
                        "data has a PNG signature but is not a valid PNG"
                    )
        except UnsupportedImageFormatError:
            raise
        except Exception as exc:
            raise UnsupportedImageFormatError(
                f"invalid PNG image data: {exc}"
            ) from exc
        return data
    return _convert_image_to_png(data)


# Backwards/alternative names for callers and tests.
ensure_png = ensure_png_bytes
convert_to_png = ensure_png_bytes
normalize_image_to_png = ensure_png_bytes
to_png = ensure_png_bytes
image_to_png = ensure_png_bytes
convert_image_to_png = ensure_png_bytes
png_from_bytes = ensure_png_bytes
as_png = ensure_png_bytes
_ensure_png = ensure_png_bytes
_convert_to_png = ensure_png_bytes
ImageFormatError = UnsupportedImageFormatError


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------


@mcp.tool()
async def generate_image(
    prompt: str,
    model: str = "flux-2-klein-4b",
    output_path: Optional[str] = None,
    steps: Optional[int] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    guidance: Optional[float] = None,
    seed: Optional[int] = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Generate an image with Cloudflare Workers AI and save it as a PNG file."""
    validated_prompt = validate_prompt(prompt)
    canonical = normalize_model(model)

    params: dict[str, Any] = {}
    if canonical == "flux-1-schnell":
        if steps is None:
            steps = STEPS_DEFAULT
        params["steps"] = validate_steps(steps)
    else:
        if width is None:
            width = WIDTH_DEFAULT
        if height is None:
            height = HEIGHT_DEFAULT
        params["width"] = validate_width(width)
        params["height"] = validate_height(height)
        if guidance is not None:
            params["guidance"] = _as_float(guidance, "guidance")
        if seed is not None:
            params["seed"] = _as_int(seed, "seed")

    resolved_path = resolve_output_path(output_path, overwrite=bool(overwrite))
    account_id, api_token = load_credentials()
    image_bytes = await _call_cloudflare(
        canonical, validated_prompt, params, account_id, api_token
    )
    png_bytes = ensure_png_bytes(image_bytes)

    # Write atomically to avoid partial files on failure.
    tmp_path = resolved_path.with_name(
        f".{resolved_path.name}.{uuid.uuid4().hex}.tmp"
    )
    try:
        tmp_path.write_bytes(png_bytes)
        os.replace(tmp_path, resolved_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "output_path": str(resolved_path),
        "model": MODEL_IDS[canonical],
        "bytes_written": len(png_bytes),
    }


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

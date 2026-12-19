"""Cloudflare image and video MCP server.

Transport: stdio. Credentials are read from a private file, never from CLI args.
"""

from __future__ import annotations

import base64
import io
import logging
import math
import os
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx
from PIL import Image
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import StrictBool, StrictFloat, StrictInt
from pydantic import ValidationError as ArgumentError

from . import artifacts, catalog, files, pricing, transport, video
from .errors import CloudflareError, CredentialsNotFound, UnsupportedImageFormatError, ValidationError

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_CREDENTIALS_PATH = files.DEFAULT_CREDENTIALS_PATH
MODEL_IDS = {name: model.id for name, model in catalog.MODELS.items()
             if model.implemented and not model.video}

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

class MediaServer(MCPServer):
    """Do not silently drop unknown tool args (which might be spending safeguards)."""

    async def list_tools(self):
        tools = await super().list_tools()
        return [tool.model_copy(update={"input_schema": {
            **tool.input_schema, "additionalProperties": False,
        }}) for tool in tools]

    async def call_tool(self, name, arguments, context=None):
        spec = next((tool for tool in await self.list_tools() if tool.name == name), None)
        if spec is not None and set(arguments) - spec.input_schema.get("properties", {}).keys():
            raise ToolError("Unknown tool argument. Consult the tool schema before requesting inference.")
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            if isinstance(exc.__cause__, ArgumentError):
                fields = sorted({str(error["loc"][0]) for error in exc.__cause__.errors() if error["loc"]})
                raise ToolError("Invalid types or missing tool arguments: " + ", ".join(fields)) from None
            raise


mcp = MediaServer(
    "cloudflare-image-mcp",
    title="Cloudflare Image MCP",
    description="Generate and edit images via Workers AI; generate video via AI Gateway.",
)


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


credentials_path = files.credentials_path


def load_credentials(path: Optional[Path] = None) -> tuple[str, str]:
    """Read account id and API token from the private env file."""
    if path is None:
        path = credentials_path()
    path = Path(os.path.abspath(Path(path).expanduser()))
    try:
        text = files.read_bytes(path, 16_384, distinguish_missing=True).decode("utf-8")
    except FileNotFoundError:
        raise CredentialsNotFound("Cloudflare credentials file not found") from None
    except ValueError:
        raise ValidationError("Unable to read Cloudflare credentials file") from None
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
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
        raise ValidationError("CLOUDFLARE_ACCOUNT_ID is missing in credentials file")
    if not api_token:
        raise ValidationError("CLOUDFLARE_API_TOKEN is missing in credentials file")
    if not transport.SAFE_ID.fullmatch(account_id) or not all(32 < ord(c) < 127 for c in api_token):
        raise ValidationError("Invalid Cloudflare credential format")
    return account_id, api_token


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def normalize_model(model: Any) -> str:
    return catalog.get_model(model, video=False).name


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


def validate_prompt(prompt: Any, limit: int = PROMPT_MAX_LENGTH) -> str:
    if not isinstance(prompt, str):
        raise ValidationError("prompt must be a string")
    if len(prompt) < PROMPT_MIN_LENGTH or not prompt.strip():
        raise ValidationError("prompt must not be empty")
    if len(prompt) > limit:
        raise ValidationError(
            f"prompt must be at most {limit} characters"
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


project_root = files.project_root
resolve_output_path = files.resolve_output_path


# ---------------------------------------------------------------------------
# HTTP handling
# ---------------------------------------------------------------------------


def _decode_image_response(response: transport.BoundedResponse) -> bytes:
    body = transport.checked_json(response)
    result = body.get("result", body)
    if not isinstance(result, dict):
        raise CloudflareError("Cloudflare response has no result object")

    image_b64 = result.get("image")
    if not isinstance(image_b64, str) or not image_b64.strip():
        raise CloudflareError("Cloudflare response does not contain result.image")

    image_b64 = image_b64.strip()
    if image_b64.startswith("data:"):
        prefix, _, image_b64 = image_b64.partition(",")
        if not prefix.startswith("data:image/") or not prefix.endswith(";base64"):
            raise CloudflareError("Unexpected image data URI")

    try:
        data = base64.b64decode(image_b64, validate=True)
    except ValueError:
        raise CloudflareError("Cloudflare returned invalid base64 image data") from None
    if not data or len(data) > files.MAX_IMAGE_BYTES:
        raise CloudflareError("Cloudflare returned an empty or oversized image")
    return data


async def _call_cloudflare(
    canonical_model: str,
    prompt: str,
    params: dict[str, Any],
    account_id: str,
    api_token: str,
    http_client: Optional[httpx.AsyncClient] = None,
    *,
    references: tuple[files.Reference, ...] = (),
    timeout: int | float = HTTP_TIMEOUT_SECONDS,
) -> bytes:
    model_id = MODEL_IDS[canonical_model]
    url = f"{transport.inference_url(account_id)}/{model_id}"
    headers = {"Authorization": f"Bearer {api_token}", "Accept-Encoding": "identity"}
    owns_client = http_client is None
    client = http_client if http_client is not None else transport.new_client(timeout)
    try:
        if canonical_model == "flux-1-schnell":
            payload = {"prompt": prompt}
            if "steps" in params and params["steps"] is not None:
                payload["steps"] = params["steps"]
            options = {"json": payload}
        else:
            parts: dict[str, Any] = {"prompt": (None, prompt)}
            for name in ("width", "height", "guidance", "seed"):
                if params.get(name) is not None:
                    parts[name] = (None, str(params[name]))
            for i, ref in enumerate(references):
                extension = "png" if ref.mime == "image/png" else "jpg"
                parts[f"input_image_{i}"] = (f"reference-{i}.{extension}", ref.data, ref.mime)
            options = {"files": parts}
        response = await transport.submit(
            client, url, timeout=timeout, limit=(files.MAX_IMAGE_BYTES * 4 // 3) + 65536,
            headers=headers, **options,
        )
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
            if image.width * image.height > files.MAX_PIXELS or getattr(image, "is_animated", False):
                raise UnsupportedImageFormatError("Image dimensions or frame count exceed local limits")
            image.verify()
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
            if not png_bytes.startswith(PNG_SIGNATURE) or len(png_bytes) > files.MAX_IMAGE_BYTES:
                raise UnsupportedImageFormatError(
                    "failed to produce a valid PNG image"
                )
            return png_bytes
    except UnsupportedImageFormatError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise UnsupportedImageFormatError("Unrecognized or unsupported image format") from None


def ensure_png_bytes(data: bytes) -> bytes:
    """Return authentic PNG bytes, converting other supported formats."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValidationError("image data must be bytes")
    data = bytes(data)
    if not data or len(data) > files.MAX_IMAGE_BYTES:
        raise UnsupportedImageFormatError("Cloudflare returned an empty or oversized image")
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


def image_options(
    model: catalog.Model, steps: int | None, width: int | None, height: int | None,
    guidance: float | None, seed: int | None, count: int,
) -> dict[str, Any]:
    if count > model.reference_limit:
        raise ValidationError(f"This model supports at most {model.reference_limit} references")
    if model.name == "flux-1-schnell":
        if any(value is not None for value in (width, height, guidance, seed)):
            raise ValidationError("Schnell accepts prompt and steps, not width, height, guidance or seed")
        return {"steps": validate_steps(STEPS_DEFAULT if steps is None else steps)}
    if steps is not None:
        raise ValidationError("Klein uses 4 fixed steps; omit steps")
    params: dict[str, Any] = {
        "width": validate_width(WIDTH_DEFAULT if width is None else width),
        "height": validate_height(HEIGHT_DEFAULT if height is None else height),
    }
    if guidance is not None:
        params["guidance"] = _as_float(guidance, "guidance")
        if not math.isfinite(params["guidance"]):
            raise ValidationError("guidance must be finite")
    if seed is not None:
        params["seed"] = _as_int(seed, "seed")
    return params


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
    overwrite: StrictBool = False,
    reference_paths: list[str] | None = None,
    share_references: StrictBool = False,
    confirm_cost: StrictBool | None = None,
    max_cost_usd: StrictFloat | None = None,
    write_manifest: StrictBool = False,
    include_private_metadata: StrictBool = False,
    timeout_seconds: StrictInt = 180,
) -> dict[str, Any]:
    """Generate or edit a PNG via Workers AI. Klein accepts up to four local reference_paths (<512 px per axis).

    Use estimate_cost first and ask the user to approve provider, files and max_cost_usd.
    Only set share_references=true for material explicitly approved for transmission.
    """
    validated_prompt = validate_prompt(prompt)
    spec = catalog.get_model(model, video=False)
    paths = reference_paths or []
    params = image_options(spec, steps, width, height, guidance, seed, len(paths))
    timeout = video.timeout_seconds(timeout_seconds, maximum=600)
    if paths and share_references is not True:
        raise ValidationError("Sending references requires share_references=true and approved material")
    refs = files.load_references(paths, klein=True)
    cost = pricing.estimate(spec, params, [(ref.width, ref.height) for ref in refs])
    pricing.authorize(spec, cost, confirm_cost=confirm_cost, max_cost_usd=max_cost_usd,
                      has_references=bool(refs))
    resolved_path = resolve_output_path(output_path, overwrite=overwrite)
    artifacts.prepare(resolved_path, overwrite=overwrite, write_manifest=write_manifest)
    credentials = load_credentials()
    generation_id = uuid.uuid4().hex
    image_bytes = await _call_cloudflare(
        spec.name, validated_prompt, params, *credentials, references=tuple(refs), timeout=timeout,
    )
    png_bytes = ensure_png_bytes(image_bytes)
    with Image.open(io.BytesIO(png_bytes)) as image:
        dimensions = {"format": "png", "width": image.width, "height": image.height}
    if "width" in params and (dimensions["width"], dimensions["height"]) != (params["width"], params["height"]):
        dimensions["warning"] = "Returned PNG dimensions differ from the requested dimensions."
    metadata = artifacts.metadata(
        generation_id, spec, prompt, params,
        [ref.metadata(include_name=include_private_metadata) for ref in refs],
        cost, include_private=include_private_metadata, credentials=credentials,
    ) if write_manifest else None
    result = artifacts.save(resolved_path, png_bytes, dimensions, metadata, overwrite=overwrite)
    return {**result, "model": spec.id, "generation_id": generation_id,
            "status": "completed", "cost_estimate": cost}


@mcp.tool()
def list_models(model: str | None = None) -> dict[str, Any]:
    """List documented capabilities and local configuration without contacting Cloudflare."""
    try:
        load_credentials()
        credentials_configured = True
    except (OSError, ValueError):
        credentials_configured = False
    try:
        video.require_probe()
        video_ready = (os.getenv("CLOUDFLARE_IMAGE_MCP_ENABLE_VIDEO") == "1"
                       and bool(transport.hosts_from_env(video.DOWNLOAD_HOSTS)))
    except ValidationError:
        video_ready = False
    selected = [catalog.get_model(model, require_adapter=False)] if model else catalog.MODELS.values()
    models = []
    for spec in selected:
        models.append({
            "id": spec.id, "alias": spec.name, "provider": spec.provider, "transport": spec.transport,
            "modality": "video" if spec.video else "image", "image_generation": not spec.video,
            "image_editing": not spec.video and spec.reference_limit > 0, "video_generation": spec.video,
            "max_references": spec.reference_limit, "reference_transport": spec.reference_transport,
            "start_frame": spec.video and spec.reference_limit > 0,
            "end_frame": spec.video and spec.reference_limit > 0,
            "max_middle_keyframes": spec.middle_limit,
            "resolutions": list(spec.resolutions) if spec.video else (
                {"width": [WIDTH_MIN, WIDTH_MAX], "height": [HEIGHT_MIN, HEIGHT_MAX]}
                if spec.transport == "workers_multipart" and spec.implemented else None),
            "durations_seconds": list(spec.durations), "aspect_ratios": list(spec.aspects),
            "fps": list(spec.fps_values), "can_disable_audio": "audio" in spec.parameters,
            "documented_controls": list(spec.parameters),
            "accepted_model_parameters": list(spec.parameters) if spec.implemented else None,
            "pricing_uses_workers_free_allocation": not spec.video,
            "authentication": catalog.PERMISSION + (
                "; authenticated AI Gateway, Unified Billing credits or applicable stored provider key"
                if spec.video else ""),
            "billing": "AI Gateway / third-party (no Workers free allowance)" if spec.video else "Workers AI neurons",
            "documented": True, "implemented": spec.implemented,
            "configured_locally": bool(spec.implemented and credentials_configured
                                       and (video_ready if spec.video else True)),
            "tested_with_simulated_response": spec.implemented,
            "account_availability": "unknown_not_checked",
            "verified_with_real_generation": "not_verified_by_this_server_release",
            "documentation": spec.documentation, "pricing_source": spec.pricing_source,
            "price_as_of": pricing.RATES["as_of"], "rate": pricing.RATES["models"].get(spec.name),
            "limitations": spec.note or None,
        })
    return {"models": models, "inference_disabled": os.getenv("CLOUDFLARE_IMAGE_MCP_DISABLE_INFERENCE") == "1",
            "local_reference_root_configured": bool(os.getenv("CLOUDFLARE_IMAGE_MCP_INPUT_ROOT")),
            "remote_reference_hosts_configured": bool(os.getenv(video.REFERENCE_HOSTS)),
            "approval_is_required": True, "free_balance": "unknown"}


@mcp.tool()
def estimate_cost(
    model: str = "flux-2-klein-4b",
    steps: int | None = None, width: int | None = None, height: int | None = None,
    guidance: float | None = None, seed: int | None = None, reference_paths: list[str] | None = None,
    duration: int | None = None, resolution: str | None = None, aspect_ratio: str | None = None,
    fps: int | None = None, audio: bool | None = None, has_video_frames: bool = False,
) -> dict[str, Any]:
    """Estimate paid list-price USD offline. Image references are read locally, never sent by this tool."""
    spec = catalog.get_model(model, require_adapter=False)
    if spec.video:
        if reference_paths or any(v is not None for v in (steps, width, height, guidance, seed)):
            raise ValidationError("Use video options only; priced by seconds and resolution, not frames")
        if has_video_frames and not spec.reference_limit:
            raise ValidationError("This model is text-to-video only")
        options, tier = catalog.video_options(spec, duration, resolution, aspect_ratio, fps, audio,
                                              has_frames=has_video_frames)
        return {**pricing.estimate(spec, options, tier=tier), "implemented": spec.implemented}
    if has_video_frames or any(v is not None for v in (duration, resolution, aspect_ratio, fps, audio)):
        raise ValidationError("Use image options only")
    if not spec.implemented:
        return {**pricing.estimate(spec, {}), "implemented": False, "model_rate": pricing.RATES["models"].get(spec.name)}
    paths = reference_paths or []
    params = image_options(spec, steps, width, height, guidance, seed, len(paths))
    refs = files.load_references(paths, klein=True)
    return {**pricing.estimate(spec, params, [(ref.width, ref.height) for ref in refs]), "implemented": True}


@mcp.tool()
async def generate_video(
    prompt: str, model: str = "kling-v4", start_image: str | None = None,
    end_image: str | None = None, keyframes: list[str] | None = None,
    duration: int | None = None, resolution: str | None = None, aspect_ratio: str | None = None,
    fps: int | None = None, audio: bool | None = None, output_path: str | None = None,
    timeout_seconds: StrictInt = 300, background: StrictBool = True, overwrite: StrictBool = False,
    share_references: StrictBool = False, confirm_cost: StrictBool = False, max_cost_usd: StrictFloat | None = None,
    write_manifest: StrictBool = False, include_private_metadata: StrictBool = False,
) -> dict[str, Any]:
    """Generate a paid MP4. Kling uses local PNG/JPEG start_image, ordered intermediate keyframes and end_image.

    LTX only accepts separately approved HTTPS start/end URLs and can generate without audio.
    background=true returns a local job ID. Use get_video_status; never resubmit after a timeout.
    Ask the user to approve the exact provider, reference material and limit before enabling the cost/share flags.
    """
    spec = catalog.get_model(model, video=True)
    is_kling = spec.reference_transport == "local_base64"
    validate_prompt(prompt, 26000 if is_kling else 10000)
    timeout = video.timeout_seconds(timeout_seconds)
    has_frames = any((start_image is not None, end_image is not None, bool(keyframes)))
    options, tier = catalog.video_options(spec, duration, resolution, aspect_ratio, fps, audio,
                                          has_frames=has_frames)
    quote = pricing.estimate(spec, options, tier=tier)
    pricing.authorize(spec, quote, confirm_cost=confirm_cost, max_cost_usd=max_cost_usd,
                      has_references=has_frames)
    video.require_probe()
    if not transport.hosts_from_env(video.DOWNLOAD_HOSTS):
        raise ValidationError(f"Configure {video.DOWNLOAD_HOSTS} before requesting third-party video")
    payload, references = video.build_input(
        spec, prompt, options, start=start_image, end=end_image,
        middle=keyframes or [], share=share_references, include_names=include_private_metadata and write_manifest,
    )
    path = files.resolve_output_path(output_path, suffix=".mp4", overwrite=overwrite)
    artifacts.prepare(path, overwrite=overwrite, write_manifest=write_manifest)
    credentials = load_credentials()
    job_id = uuid.uuid4().hex
    metadata = artifacts.metadata(
        job_id, spec, prompt, options, references, quote, include_private=include_private_metadata,
        credentials=credentials,
    ) if write_manifest else None
    return await video.start_job(
        spec, payload, credentials, path, quote, metadata,
        overwrite=overwrite, timeout=timeout, background=background, job_id=job_id,
    )


@mcp.tool()
def get_video_status(job_id: str) -> dict[str, Any]:
    """Read the persisted status of a local video job. Does not query a remote provider."""
    return video.status(job_id)


@mcp.tool()
async def recover_video(job_id: str) -> dict[str, Any]:
    """Retry only the validated result download for an existing local job; never starts inference."""
    return await video.recover(job_id)


@mcp.tool()
def get_manifest(output_path: str) -> dict[str, Any]:
    """Read the sidecar from an authorized PNG/MP4 path and verify its media hash."""
    return artifacts.read_manifest(output_path)


def main() -> None:
    # HTTPX INFO logs include full request URLs (account IDs and signed asset URLs).
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    mcp.run()


if __name__ == "__main__":
    main()

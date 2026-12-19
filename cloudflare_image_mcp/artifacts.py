"""Validated asset publication and optional reproducibility sidecar."""

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import files
from .catalog import Model
from .errors import ValidationError


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def metadata(
    generation_id: str, model: Model, prompt: str, parameters: dict[str, Any],
    references: list[dict[str, Any]], quote: dict[str, Any], *,
    include_private: bool, credentials: tuple[str, str],
) -> dict[str, Any]:
    if include_private:
        # Do not persist credentials or token-bearing URLs pasted into a prompt.
        for secret in credentials:
            prompt = prompt.replace(secret, "[redacted]")
        prompt = re.sub(r"(?i)https?://\S+", "[URL redacted]", prompt)
        prompt = re.sub(r"(?i)data:[^\s]+", "[data URI redacted]", prompt)
        for reference in references:
            if "name" in reference:
                for secret in credentials:
                    reference["name"] = reference["name"].replace(secret, "[redacted]")
    return {
        "schema_version": 1, "generation_id": generation_id, "created_at": timestamp(),
        "model": model.id, "provider": model.provider, "transport": model.transport,
        "prompt": prompt if include_private else None,
        "parameters": parameters, "references": references, "cost_estimate": quote,
        "limitations": ([model.note] if model.note else []) + [
            "A seed (when supported) does not guarantee identical output after provider updates.",
            "Generated content may differ from the reference geometry, branding and text.",
        ],
    }


def manifest_path(path: Path) -> Path:
    return path.with_name(path.name + ".manifest.json")


def prepare(path: Path, *, overwrite: bool, write_manifest: bool) -> None:
    # A previous sidecar must never silently survive an unrelated overwrite.
    files.with_destination(manifest_path(path), overwrite and write_manifest)


def save(
    path: Path, data: bytes, result_metadata: dict[str, Any], metadata: dict[str, Any] | None,
    *, overwrite: bool,
) -> dict[str, Any]:
    prepare(path, overwrite=overwrite, write_manifest=metadata is not None)
    result_metadata = {**result_metadata, "size_bytes": len(data), "sha256": files.sha256(data)}
    files.atomic_write(path, data, overwrite=overwrite)
    result = {"output_path": str(path), "bytes_written": len(data), **result_metadata}
    if metadata is not None:
        try:
            files.save_json(manifest_path(path), {**metadata, "status": "completed",
                            "completed_at": timestamp(), "result": result_metadata}, overwrite=overwrite)
            result["manifest_path"] = str(manifest_path(path))
        except ValidationError:
            # The artifact has already been saved; do not signal a failed inference.
            result["manifest_warning"] = "Asset saved, but sidecar could not be written."
    return result


def read_manifest(output_path: str) -> dict[str, Any]:
    suffix = Path(output_path).suffix.lower()
    if suffix not in {".png", ".mp4"}:
        raise ValidationError("Provide the original .png or .mp4 output path")
    path = files.resolve_output_path(output_path, suffix=suffix, preflight=False)
    value = files.read_json(manifest_path(path))
    expected = value.get("result")
    if value.get("schema_version") != 1 or value.get("status") != "completed" or not isinstance(expected, dict):
        raise ValidationError("Not a supported generation manifest")
    data = files.read_bytes(path, files.MAX_IMAGE_BYTES if suffix == ".png" else files.MAX_VIDEO_BYTES)
    if expected.get("sha256") != files.sha256(data) or expected.get("size_bytes") != len(data):
        raise ValidationError("The manifest does not match the current asset")
    return value

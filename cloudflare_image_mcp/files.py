"""Project-scoped I/O. Walk paths by directory descriptor, without symlinks."""

import hashlib
import io
import json
import os
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .errors import ValidationError

DEFAULT_CREDENTIALS_PATH = Path.home() / ".config/opencode/secrets/cloudflare.env"
STATE_DIR = ".cloudflare-media-jobs"
MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_TOTAL_INPUT_BYTES = 24 * 1024 * 1024
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_VIDEO_BYTES = 128 * 1024 * 1024
MAX_JSON_BYTES = 128 * 1024
MAX_PIXELS = 20_000_000
IMAGE_TYPES = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG"}


def credentials_path() -> Path:
    override = os.getenv("CLOUDFLARE_CREDENTIALS_PATH") or os.getenv("CLOUDFLARE_ENV_FILE")
    return Path(override).expanduser() if override else DEFAULT_CREDENTIALS_PATH


def project_root() -> Path:
    return Path(os.getenv("CLOUDFLARE_IMAGE_MCP_ROOT") or Path.cwd()).expanduser()


def _root(path: Path) -> Path:
    if path.anchor != "/" or ".." in path.parts:
        raise ValidationError("Configure an absolute project directory without traversal")
    home = Path.home().resolve()
    if path == home or path in home.parents or path == Path(path.anchor):
        raise ValidationError("A project root cannot grant access to HOME or the filesystem")
    return path


def _target(raw: str, root: Path, *, internal: bool = False) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValidationError("Expected a non-empty file path")
    path = Path(raw).expanduser()
    if ".." in path.parts:
        raise ValidationError("Path traversal is not allowed")
    candidate = root / path
    if not candidate.is_relative_to(root) or candidate == root:
        raise ValidationError("Path is outside the authorized project directory")
    private = {DEFAULT_CREDENTIALS_PATH.parent, Path.home() / ".ssh"}
    if (candidate == Path(os.path.abspath(credentials_path()))
            or any(candidate.is_relative_to(p) for p in private)
            or any(p in {".git", ".venv", "secrets"} for p in candidate.relative_to(root).parts)
            or (not internal and STATE_DIR in candidate.parts)):
        raise ValidationError("Path is reserved or private")
    return candidate


def output_root() -> Path:
    return _root(Path(os.getenv("CLOUDFLARE_IMAGE_MCP_OUTPUT_ROOT") or project_root()).expanduser())


@contextmanager
def directory_fd(path: Path, *, create: bool = False):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def check_destination(parent: int, name: str, overwrite: bool) -> None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValidationError("Output must not replace a symlink, special file or hard link")
    if not overwrite:
        raise ValidationError("Output already exists; choose another path or set overwrite=true")


def resolve_output_path(
    output_path: str | None, *, overwrite: bool = False,
    base_dir: Path | None = None, suffix: str = ".png", create: bool = True,
    preflight: bool = True,
) -> Path:
    root = output_root() if base_dir is None else _root(base_dir.expanduser())
    kind = "image" if suffix == ".png" else "video"
    if output_path is None or (isinstance(output_path, str) and not output_path.strip()):
        output_path = f"generated-{kind}-{uuid.uuid4().hex}{suffix}"
    path = _target(output_path, root)
    if path.suffix.lower() != suffix:
        raise ValidationError(f"Output path must use the {suffix} extension")
    if preflight:
        with_destination(path, overwrite, create=create)
    return path


def with_destination(path: Path, overwrite: bool, *, create: bool = False) -> None:
    try:
        with directory_fd(path.parent, create=create) as fd:
            check_destination(fd, path.name, overwrite)
    except OSError:
        raise ValidationError("Output directory unavailable or contains a symlink") from None


def read_bytes(path: Path, limit: int, *, distinguish_missing: bool = False) -> bytes:
    try:
        with directory_fd(path.parent) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValidationError("Expected a regular, non-linked file")
                if info.st_size > limit:
                    raise ValidationError("File exceeds the size limit")
                data = file.read(limit + 1)
                if len(data) > limit:
                    raise ValidationError("File exceeds the size limit")
                return data
    except OSError as exc:
        if distinguish_missing and isinstance(exc, FileNotFoundError):
            raise
        raise ValidationError("File unavailable or contains a symlink") from None


def atomic_write(path: Path, data: bytes, *, overwrite: bool = False) -> None:
    try:
        with directory_fd(path.parent) as parent:
            check_destination(parent, path.name, overwrite)
            temp = f".cf-{uuid.uuid4().hex}.tmp"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
                if overwrite:
                    os.replace(temp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                else:
                    # os.replace would silently overwrite a file created during inference.
                    os.link(temp, path.name, src_dir_fd=parent, dst_dir_fd=parent,
                            follow_symlinks=False)
                os.fsync(parent)
            finally:
                try:
                    os.unlink(temp, dir_fd=parent)
                except FileNotFoundError:
                    pass
    except FileExistsError:
        raise ValidationError("Output was created by another operation; not overwritten") from None
    except OSError:
        raise ValidationError("Could not save file inside the authorized directory") from None


def save_json(path: Path, document: dict[str, Any], *, overwrite: bool = False) -> None:
    data = json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2).encode()
    if len(data) > MAX_JSON_BYTES:
        raise ValidationError("Metadata exceeds the size limit")
    atomic_write(path, data, overwrite=overwrite)


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(read_bytes(path, MAX_JSON_BYTES))
    except (ValueError, RecursionError):
        raise ValidationError("Missing or invalid metadata file") from None
    if not isinstance(value, dict):
        raise ValidationError("Invalid metadata file")
    return value


def state_path(job_id: str) -> Path:
    if (not isinstance(job_id, str) or len(job_id) != 32
            or any(c not in "0123456789abcdef" for c in job_id)):
        raise ValidationError("Invalid local job ID")
    path = _target(f"{STATE_DIR}/{job_id}.json", output_root(), internal=True)
    try:
        with directory_fd(path.parent, create=True) as fd:
            status = os.fstat(fd)
            if status.st_uid != os.getuid() or status.st_mode & 0o077:
                raise ValidationError(f"{STATE_DIR} must be owned by the server user (mode 0700)")
    except OSError:
        raise ValidationError("Private job directory unavailable") from None
    return path


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Reference:
    data: bytes = field(repr=False)
    mime: str
    width: int
    height: int
    source_hash: str
    name: str

    def metadata(self, *, include_name: bool = False) -> dict[str, Any]:
        return {"sha256": self.source_hash, "transmitted_sha256": sha256(self.data),
                "width": self.width, "height": self.height, "mime": self.mime,
                **({"name": self.name} if include_name else {})}


def load_references(paths: list[str], *, klein: bool = False) -> list[Reference]:
    if not paths:
        return []
    configured = os.getenv("CLOUDFLARE_IMAGE_MCP_INPUT_ROOT")
    if not configured:
        raise ValidationError("Local references require CLOUDFLARE_IMAGE_MCP_INPUT_ROOT")
    root = _root(Path(configured).expanduser())
    references = []
    total = 0
    for raw in paths:
        path = _target(raw, root)
        expected = IMAGE_TYPES.get(path.suffix.lower())
        if not expected:
            raise ValidationError("References must use .png, .jpg or .jpeg")
        source = read_bytes(path, MAX_INPUT_BYTES)
        try:
            with Image.open(io.BytesIO(source), formats=["PNG", "JPEG"]) as image:
                if (image.format != expected or image.width * image.height > MAX_PIXELS
                        or getattr(image, "is_animated", False)):
                    raise ValidationError("Reference type, dimensions or frame count are not allowed")
                image.verify()
            with Image.open(io.BytesIO(source), formats=["PNG", "JPEG"]) as image:
                image = ImageOps.exif_transpose(image)
                w, h = image.size
                if klein and max(w, h) >= 512:
                    raise ValidationError("Klein references must be smaller than 512 px on both axes")
                if not klein and (min(w, h) < 300 or 5*w < 2*h or 2*w > 5*h):
                    raise ValidationError("Kling needs ≥300 px per side and a ratio from 2:5 to 5:2")
                mode = "RGBA" if expected == "PNG" and (
                    "A" in image.getbands() or "transparency" in image.info) else "RGB"
                clean = image.convert(mode)
                clean.info.clear()
                output = io.BytesIO()
                clean.save(output, format=expected, **({"quality": 95} if expected == "JPEG" else {}))
        except ValidationError:
            raise
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            raise ValidationError("Reference is not a valid PNG or JPEG") from None
        data = output.getvalue()
        total += len(data)
        if len(data) > MAX_INPUT_BYTES or total > MAX_TOTAL_INPUT_BYTES:
            raise ValidationError("Prepared references exceed the per-file or combined size limit")
        references.append(Reference(data, f"image/{expected.lower()}", w, h, sha256(source), path.name))
    return references

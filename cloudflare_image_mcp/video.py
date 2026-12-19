"""One Gateway POST per local video job; recovery only downloads existing media."""

import asyncio
import base64
import fcntl
import ipaddress
import json
import math
import os
import shutil
import socket
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

from . import artifacts, files, transport
from .catalog import Model, video_options
from .errors import CloudflareError, ValidationError

DOWNLOAD_HOSTS = "CLOUDFLARE_IMAGE_MCP_VIDEO_DOWNLOAD_HOSTS"
REFERENCE_HOSTS = "CLOUDFLARE_IMAGE_MCP_VIDEO_REFERENCE_HOSTS"
ACTIVE: dict[str, asyncio.Task] = {}
MAX_ACTIVE = 2


def timeout_seconds(value: int, maximum: int = 900) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValidationError(f"timeout_seconds must be an integer between 1 and {maximum}")
    return value


def build_input(
    model: Model, prompt: str, options: dict[str, Any], *, start: str | None,
    end: str | None, middle: list[str], share: bool, include_names: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    payload = {"prompt": prompt, **options}
    if any(frame is not None and not frame.strip() for frame in (start, end, *middle)):
        raise ValidationError("Frame paths or URLs cannot be blank")
    if not any((start, end, middle)):
        return payload, []
    if share is not True:
        raise ValidationError("Sending references requires share_references=true and operator-approved material")
    if not start:
        raise ValidationError("Provide start_image when using end_image or keyframes")
    frames = [start, *middle, *([end] if end else [])]
    if model.reference_transport == "https_uri":
        if middle:
            raise ValidationError("This model accepts only a start and optional end frame")
        hosts = transport.hosts_from_env(REFERENCE_HOSTS)
        metadata = []
        for frame in frames:
            transport.validate_https_url(frame, hosts)
            metadata.append({"kind": "https_reference", "url_sha256": files.sha256(frame.encode()),
                             "content_hash": None})
        payload["image_uri"] = start
        if end:
            payload["last_frame_uri"] = end
        return payload, metadata
    if len(middle) > model.middle_limit or len(frames) > model.reference_limit:
        raise ValidationError("Kling accepts at most 9 middle frames and 10 frames in total")
    references = files.load_references(frames)
    encoded = [f"data:{ref.mime};base64,{base64.b64encode(ref.data).decode('ascii')}" for ref in references]
    payload["first_frame"] = encoded[0]
    if middle:
        payload["middle_frames"] = encoded[1:1+len(middle)]
    if end:
        payload["last_frame"] = encoded[-1]
    return payload, [ref.metadata(include_name=include_names) for ref in references]


def gateway_headers(token: str, job_id: str) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}", "Accept-Encoding": "identity",
        "cf-aig-collect-log": "false", "cf-aig-collect-log-payload": "false",
        "cf-aig-skip-cache": "true", "cf-aig-max-attempts": "1", "cf-aig-event-id": job_id,
    }
    gateway = os.getenv("CLOUDFLARE_IMAGE_MCP_GATEWAY_ID")
    if gateway:
        if not transport.SAFE_ID.fullmatch(gateway):
            raise ValidationError("Invalid gateway ID in server configuration")
        headers["cf-aig-gateway-id"] = gateway
    return headers


def decode_run(response: transport.BoundedResponse) -> tuple[str, str | None, str | None]:
    body = transport.checked_json(response)
    run = body.get("result") if isinstance(body.get("result"), dict) and "state" not in body else body
    # The documented run has state and result.video. Accept an outer Cloudflare
    # success envelope as well; reject arbitrary URLs or provider error bodies.
    result = run.get("result")
    remote = run.get("id")
    if not isinstance(remote, str) or not transport.SAFE_ID.fullmatch(remote):
        remote = None
    state = run.get("state")
    if not isinstance(state, str):
        raise CloudflareError("Cloudflare video response has no run state")
    if state.casefold() == "completed" and isinstance(result, dict) and isinstance(result.get("video"), str):
        transport.validate_https_url(result["video"], None)
        return "download_pending", remote, result["video"]
    if state.casefold() in {"queued", "pending", "running", "processing", "inprogress", "in_progress"}:
        return "remote_pending", remote, None
    if state.casefold() in {"failed", "error", "cancelled", "canceled"}:
        return "provider_failed", remote, None
    raise CloudflareError("Cloudflare returned an unexpected video state or missing result")


async def _public_ip(host: str) -> str:
    records = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or any(not address.is_global or address.is_multicast for address in addresses):
        raise ValidationError("Video origin did not resolve exclusively to public addresses")
    # Bind the check to the connection. Preserve Host and TLS SNI/cert verification.
    return str(next((address for address in addresses if address.version == 4), addresses[0]))


async def download(url: str) -> bytes:
    host = transport.validate_https_url(url, transport.hosts_from_env(DOWNLOAD_HOSTS))
    try:
        async with asyncio.timeout(120), transport.new_client(30) as client:
            address = await _public_ip(host)
            target = httpx.URL(url).copy_with(host=address)
            response = await transport.bounded_request(
                client, "GET", str(target), files.MAX_VIDEO_BYTES, video_download=True,
                headers={"Host": host, "Accept-Encoding": "identity"},
                extensions={"sni_hostname": host},
            )
            return response.content
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, OSError):
        raise CloudflareError("Video download failed or timed out; only retry the download.",
                              code="download_connection") from None


def require_probe() -> str:
    if sys.platform != "linux" or not Path("/proc/self/fd").is_dir():
        raise ValidationError("Video requires Linux with /proc/self/fd available")
    if not Path("/proc/self/fd").is_dir():
        raise ValidationError("Video probing requires Linux with /proc/self/fd available")
    probe = shutil.which("ffprobe")
    if not probe:
        raise ValidationError("Install ffprobe before requesting video generation")
    return probe


async def inspect_mp4(data: bytes) -> dict[str, Any]:
    if len(data) < 16 or data[4:8] != b"ftyp" or data[8:12] == b"qt  ":
        raise CloudflareError("Downloaded data is not an MP4 file", code="invalid_video")
    with tempfile.TemporaryFile() as file:
        file.write(data)
        file.seek(0)
        fd = file.fileno()
        process = await asyncio.create_subprocess_exec(
            require_probe(), "-v", "error", "-f", "mov", "-protocol_whitelist", "file",
            "-enable_drefs", "0", "-use_absolute_path", "0", "-read_intervals", "%+#16",
            "-show_entries", "format=duration:stream=codec_type,width,height:packet=codec_type",
            "-of", "json", f"/proc/self/fd/{fd}", pass_fds=(fd,),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=20)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    try:
        if process.returncode:
            raise ValueError
        info = json.loads(stdout)
        stream = next(s for s in info["streams"] if s.get("codec_type") == "video")
        duration = float(info["format"]["duration"])
        width, height = int(stream["width"]), int(stream["height"])
        if (not math.isfinite(duration) or not 0 < duration <= 60
                or min(width, height) < 1 or max(width, height) > 4096
                or not any(p.get("codec_type") == "video" for p in info.get("packets", []))):
            raise ValueError
    except (ValueError, StopIteration, KeyError, TypeError):
        raise CloudflareError("MP4 does not contain a valid, bounded video stream", code="invalid_video") from None
    return {"format": "mp4", "duration_seconds": duration, "width": width, "height": height,
            "has_audio": any(s.get("codec_type") == "audio" for s in info["streams"])}


@contextmanager
def job_lock(path: Path):
    with files.directory_fd(path.parent) as parent:
        fd = os.open(path.stem + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=parent)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)


def public_job(job: dict[str, Any]) -> dict[str, Any]:
    return {k: job[k] for k in (
        "job_id", "remote_task_id", "gateway_request_id", "status", "created_at", "updated_at", "error",
        "model", "cost_estimate", "asset", "recovery",
    ) if k in job}


def _write(path: Path, job: dict[str, Any], *, new: bool = False) -> None:
    job["updated_at"] = artifacts.timestamp()
    files.save_json(path, job, overwrite=not new)


def _read(path: Path) -> dict[str, Any]:
    job = files.read_json(path)
    if job.get("job_id") != path.stem or job.get("version") != 1:
        raise ValidationError("Unknown or invalid video job")
    return job


async def _finish(path: Path, job: dict[str, Any]) -> None:
    require_probe()
    target = files.resolve_output_path(job["output_path"], suffix=".mp4", overwrite=job["overwrite"])
    sidecar = job.get("manifest")
    artifacts.prepare(target, overwrite=job["overwrite"], write_manifest=sidecar is not None)
    data = await download(job["download_url"])
    result = await inspect_mp4(data)
    if job.get("require_silent") and result["has_audio"]:
        raise CloudflareError("Provider returned an audio stream despite requesting silent video",
                              code="unexpected_audio")
    if sidecar is not None and job.get("remote_task_id"):
        sidecar["remote_task_id"] = job["remote_task_id"]
    job["asset"] = artifacts.save(target, data, result, sidecar, overwrite=job["overwrite"])
    for key in ("download_url", "manifest", "error", "recovery"):
        job.pop(key, None)
    job["status"] = "completed"
    _write(path, job)


async def _recover(path: Path, job: dict[str, Any]) -> None:
    try:
        await _finish(path, job)
    except (ValidationError, CloudflareError, OSError, TimeoutError) as exc:
        job["status"] = "download_pending"
        job["error"] = ("download_timeout" if isinstance(exc, TimeoutError)
                        else getattr(exc, "code", "download_validation_or_local"))
        job["recovery"] = "Check the approved download origin, MP4, and destination, then use recover_video. Never resubmit."
        _write(path, job)


async def _run(
    path: Path, job: dict[str, Any], payload: dict[str, Any], url: str,
    headers: dict[str, str], timeout: int,
) -> dict[str, Any]:
    with job_lock(path) as acquired:
        if not acquired:
            return public_job(_read(path))
        try:
            job["status"] = "submitting"
            _write(path, job)
            async with asyncio.timeout(timeout), transport.new_client(timeout) as client:
                response = await transport.submit(
                    client, url, timeout=timeout, limit=1024 * 1024, headers=headers,
                    json={"model": job["model"], "input": payload},
                )
                remote = response.headers.get("cf-aig-request-id")
                if remote and transport.SAFE_ID.fullmatch(remote):
                    job["gateway_request_id"] = remote
                status, remote, download_url = decode_run(response)
                if remote:
                    job["remote_task_id"] = remote
                job["status"] = status
                if download_url:
                    # Needed for download-only recovery. Never returned by an MCP tool.
                    job["download_url"] = download_url
                    _write(path, job)
                    await _recover(path, job)
                elif status == "remote_pending":
                    job["recovery"] = "No polling endpoint is documented for this route. Check AI Gateway; do not resubmit."
        except (CloudflareError, ValidationError, OSError, TimeoutError, asyncio.CancelledError) as exc:
            if job.get("download_url"):
                job["status"] = "download_pending"
                job["recovery"] = "Use recover_video to retry only the download."
            elif isinstance(exc, CloudflareError) and exc.code in {
                "auth_or_access", "quota_or_billing", "rate_limited", "unavailable", "rejected",
            }:
                job["status"] = "rejected"
            else:
                job["status"] = "outcome_unknown"
                job["recovery"] = "Check AI Gateway using the correlation ID; do not resubmit automatically."
            if isinstance(exc, TimeoutError):
                job["error"] = "download_timeout" if job.get("download_url") else "ambiguous_timeout"
            elif isinstance(exc, asyncio.CancelledError):
                job["error"] = "local_process_cancelled"
            else:
                job["error"] = getattr(exc, "code", "local_error")
            _write(path, job)
            if isinstance(exc, asyncio.CancelledError):
                raise
        if job["status"] != "download_pending":
            job.pop("manifest", None)
        _write(path, job)
    return public_job(job)


async def start_job(
    model: Model, payload: dict[str, Any], credentials: tuple[str, str], path: Path,
    quote: dict[str, Any], metadata: dict[str, Any] | None, *,
    overwrite: bool, timeout: int, background: bool, job_id: str,
) -> dict[str, Any]:
    if len(ACTIVE) >= MAX_ACTIVE:
        raise ValidationError("Too many active video jobs in this server; check their status first")
    state = files.state_path(job_id)
    url = transport.inference_url(credentials[0])
    headers = gateway_headers(credentials[1], job_id)
    job = {"version": 1, "job_id": job_id, "model": model.id, "status": "queued",
           "created_at": artifacts.timestamp(), "cost_estimate": quote,
           "output_path": str(path), "overwrite": overwrite, "manifest": metadata,
           "require_silent": payload.get("generate_audio") is False}
    _write(state, job, new=True)
    task = asyncio.create_task(_run(state, job, payload, url, headers, timeout))
    ACTIVE[job_id] = task

    def cleanup(finished: asyncio.Task) -> None:
        if ACTIVE.get(job_id) is finished:
            del ACTIVE[job_id]
        if not finished.cancelled():
            finished.exception()  # never log arbitrary errors via asyncio's default handler

    task.add_done_callback(cleanup)
    return public_job(job) if background else await asyncio.shield(task)


def status(job_id: str) -> dict[str, Any]:
    path = files.state_path(job_id)
    job = _read(path)
    if job["status"] in {"queued", "submitting"} and job_id not in ACTIVE:
        with job_lock(path) as acquired:
            if acquired:
                job = _read(path)
                _mark_unconfirmed(job)
    return public_job(job)


def _mark_unconfirmed(job: dict[str, Any]) -> None:
    if job["status"] in {"queued", "submitting"}:
        job["status"] = "outcome_unknown"
        job["recovery"] = "Local process interrupted. Check AI Gateway; do not resubmit."


async def recover(job_id: str) -> dict[str, Any]:
    path = files.state_path(job_id)
    if job_id in ACTIVE:
        return status(job_id)
    with job_lock(path) as acquired:
        job = _read(path)
        if acquired:
            _mark_unconfirmed(job)
            if job["status"] == "download_pending" and job.get("download_url"):
                await _recover(path, job)
        return public_job(job)

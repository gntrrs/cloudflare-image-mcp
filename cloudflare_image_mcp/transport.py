"""Bounded, single-attempt HTTPS requests and sanitized error handling."""

import asyncio
import json
import os
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from .errors import CloudflareError, ValidationError

API_RUN = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run"
HOST_RE = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")


class BoundedResponse:
    def __init__(self, response: httpx.Response, content: bytes):
        self.status_code = response.status_code
        self.headers = response.headers
        self.content = content

    def json(self) -> Any:
        return json.loads(self.content)


def new_client(timeout: int | float) -> httpx.AsyncClient:
    # Do not send signed URLs or authorization via inherited HTTP_PROXY.
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)


def inference_url(account_id: str) -> str:
    if not SAFE_ID.fullmatch(account_id):
        raise ValidationError("Invalid Cloudflare account identifier in credential configuration")
    return API_RUN.format(account_id=account_id)


async def bounded_request(
    client: httpx.AsyncClient, method: str, url: str, limit: int, *,
    video_download: bool = False, **kwargs: Any,
) -> BoundedResponse:
    async with client.stream(method, url, follow_redirects=False, **kwargs) as response:
        if video_download:
            if response.status_code != 200:
                raise CloudflareError(f"Video download rejected (HTTP {response.status_code})",
                                      code="download_http")
            mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if mime not in {"video/mp4", "application/octet-stream"}:
                raise CloudflareError("Video response does not have an allowed MIME", code="invalid_video")
        encoding = response.headers.get("content-encoding", "identity").lower()
        if encoding != "identity":
            raise CloudflareError("Compressed HTTP transfer is not accepted", code="invalid_response")
        declared = response.headers.get("content-length")
        if declared is not None and (not declared.isascii() or not declared.isdecimal()
                                     or len(declared) > 12 or int(declared) > limit):
            raise CloudflareError("Response exceeds size limit or has an invalid length", code="response_size")
        buffer = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
            if len(buffer) + len(chunk) > limit:
                raise CloudflareError("Response exceeds size limit", code="response_size")
            buffer.extend(chunk)
        if declared is not None and int(declared) != len(buffer):
            raise CloudflareError("Response length does not match", code="invalid_response")
        return BoundedResponse(response, bytes(buffer))


def checked_json(response: BoundedResponse) -> dict[str, Any]:
    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    status = response.status_code
    if not 200 <= status < 300 or (isinstance(body, dict) and body.get("success") is False):
        errors = body.get("errors") if isinstance(body, dict) else None
        codes = set()
        for error in errors[:10] if isinstance(errors, list) else ():
            value = error.get("code") if isinstance(error, dict) else None
            if type(value) is int and 0 <= value <= 999999:
                codes.add(value)
        reason = body.get("extra") if isinstance(body, dict) else None
        if (status == 402 or codes.intersection({2021, 2052, 3036})
                or (isinstance(reason, dict) and reason.get("reason") == "insufficient_balance")):
            label, hint = "quota_or_billing", "quota, credits or payment unavailable"
        elif codes.intersection({2036, 2042, 2049, 3023, 3041, 5007, 5016, 5018, 5035}) or status in (404, 410, 451):
            label, hint = "unavailable", "model, account feature or billing route unavailable"
        elif status in (401, 403) or codes.intersection({10000, 2009, 2044}):
            label, hint = "auth_or_access", "authentication or model access denied"
        elif status == 429 or 2018 in codes:
            label, hint = "rate_limited", "rate limit reached"
        elif status >= 500 or status == 408:
            label, hint = "ambiguous_submission", "provider outcome unknown; do not resubmit automatically"
        else:
            label, hint = "rejected", "invalid request or unsupported response"
        suffix = ", codes " + "/".join(map(str, sorted(codes))) if codes else ""
        raise CloudflareError(f"Cloudflare HTTP {status}{suffix}: {hint}", code=label)
    if not isinstance(body, dict):
        raise CloudflareError("Cloudflare response is not a valid JSON object")
    return body


def hosts_from_env(variable: str) -> frozenset[str]:
    hosts = frozenset(host.strip().lower() for host in os.getenv(variable, "").split(",") if host.strip())
    if any(not _hostname_allowed(host) for host in hosts):
        raise ValidationError(f"{variable} requires exact public DNS hostnames (no wildcards)")
    return hosts


def _hostname_allowed(host: str) -> bool:
    return bool(HOST_RE.fullmatch(host)) and not host.endswith(
        (".localhost", ".local", ".internal", ".test", ".invalid", ".onion", ".home.arpa"),
    )


def validate_https_url(value: str, hosts: frozenset[str] | None) -> str:
    try:
        if not isinstance(value, str) or len(value) > 8192 or not value.isascii() or any(
            c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value
        ):
            raise ValueError
        url = urlsplit(value)
        host = url.hostname
        if (url.scheme != "https" or not host or not _hostname_allowed(host)
                or url.netloc.lower() not in (host, f"{host}:443")
                or url.fragment or not url.path.startswith("/") or url.path == "/"):
            raise ValueError
        if hosts is not None and host not in hosts:
            raise ValidationError("HTTPS hostname is not on the operator allowlist")
        return host
    except ValueError as exc:
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError("Expected a permitted HTTPS asset URL without credentials or fragment") from None


async def submit(
    client: httpx.AsyncClient, url: str, *, timeout: int | float, limit: int, **kwargs: Any,
) -> BoundedResponse:
    # Exactly one POST. A disconnect, cancellation or timeout is not proof of non-execution.
    try:
        async with asyncio.timeout(timeout):
            return await bounded_request(client, "POST", url, limit, **kwargs)
    except (TimeoutError, httpx.TimeoutException):
        raise CloudflareError("Generation timeout; charge/outcome unknown. Do not resubmit automatically.",
                              code="ambiguous_timeout") from None
    except httpx.InvalidURL:
        raise CloudflareError("Invalid inference endpoint", code="invalid_configuration") from None
    except httpx.HTTPError:
        raise CloudflareError("Generation connection failed; outcome unknown. Do not resubmit automatically.",
                              code="ambiguous_submission") from None

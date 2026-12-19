import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from PIL import Image, PngImagePlugin

from cloudflare_image_mcp import catalog, files, pricing, server, transport, video
from cloudflare_image_mcp.errors import CloudflareError, ValidationError

ACCOUNT = "acct_fixture"
TOKEN = "fixture-secret-token"
CDN = "downloads.example.com"
REFS = "refs.example.com"
CDN_URL = f"https://{CDN}/clip.mp4?sig=secret-download"
RUN_URL = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/ai/run"


def png(size=(400, 300), *, metadata=False):
    buffer = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    if metadata:
        info.add_text("private", "never-upload-this-field")
    Image.new("RGB", size, "green").save(buffer, format="PNG", pnginfo=info)
    return buffer.getvalue()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    inputs = tmp_path / "approved"
    output = tmp_path / "derived"
    inputs.mkdir()
    output.mkdir()
    credentials = tmp_path / "fixture.env"
    credentials.write_text(f"CLOUDFLARE_ACCOUNT_ID={ACCOUNT}\nCLOUDFLARE_API_TOKEN={TOKEN}\n")
    monkeypatch.setenv("CLOUDFLARE_CREDENTIALS_PATH", str(credentials))
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_INPUT_ROOT", str(inputs))
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_OUTPUT_ROOT", str(output))
    return inputs, output, credentials


def mock_http(monkeypatch, handler):
    monkeypatch.setattr(transport, "new_client", lambda timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), timeout=timeout, trust_env=False,
    ))


@pytest.mark.parametrize("model,count", [("flux-2-klein-4b", 1), ("flux-2-klein-9b", 3)])
async def test_references_multipart_and_manifest(workspace, monkeypatch, model, count):
    inputs, output, credentials = workspace
    original = png(metadata=True)
    paths = [f"client-{i}.png" for i in range(count)]
    for path in paths:
        (inputs / path).write_bytes(original)
    request_count = 0
    expected = png((512, 512))

    def handler(request):
        nonlocal request_count
        request_count += 1
        assert str(request.url) == f"{RUN_URL}/@cf/black-forest-labs/{model}"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.headers["Content-Type"].startswith("multipart/form-data; boundary=")
        for i in range(count):
            assert f'name="input_image_{i}"; filename="reference-{i}.png"'.encode() in request.content
            assert paths[i].encode() not in request.content
        assert b"Content-Type: image/png" in request.content
        assert b"never-upload-this-field" not in request.content
        assert b'name="input_image_%d"' % count not in request.content
        assert b'name="steps"' not in request.content
        assert b'name="guidance"' in request.content
        assert b'name="seed"' in request.content
        return httpx.Response(200, json={"success": True, "result": {
            "image": base64.b64encode(expected).decode(),
        }})

    mock_http(monkeypatch, handler)
    previous = credentials.read_bytes()
    result = await server.generate_image(
        "keep proportions", model=model, width=512, height=512, guidance=2.5, seed=9,
        reference_paths=paths, share_references=True, confirm_cost=True, max_cost_usd=0.05,
        output_path="edition.png", write_manifest=True,
    )
    assert request_count == 1
    assert (output / "edition.png").read_bytes() == expected
    metadata = server.get_manifest("edition.png")
    assert metadata["generation_id"] == result["generation_id"]
    assert metadata["parameters"]["seed"] == 9
    assert metadata["prompt"] is None
    assert metadata["references"][0]["sha256"] == files.sha256(original)
    assert metadata["references"][0]["transmitted_sha256"] != files.sha256(original)
    assert "name" not in metadata["references"][0]
    assert TOKEN not in json.dumps(metadata) and ACCOUNT not in json.dumps(metadata)
    assert credentials.read_bytes() == previous
    assert (inputs / paths[0]).read_bytes() == original
    assert (output / "edition.png").stat().st_mode & 0o777 == 0o600
    (output / "edition.png").write_bytes(png((512, 500)))
    with pytest.raises(ValidationError, match="does not match"):
        server.get_manifest("edition.png")


@pytest.mark.parametrize("kwargs", [
    {"model": "missing"}, {"model": "flux-2-dev"}, {"steps": 4}, {"guidance": float("nan")},
    {"model": "flux-1-schnell", "seed": 1}, {"reference_paths": ["a"] * 5},
    {"reference_paths": ["private.png"]}, {"timeout_seconds": 601},
])
async def test_incompatible_image_request_rejected_without_network(workspace, kwargs):
    with pytest.raises(ValidationError):
        await server.generate_image("test", confirm_cost=True, max_cost_usd=1, **kwargs)


def test_file_validation_and_atomic_no_overwrite(workspace, monkeypatch):
    inputs, output, _ = workspace
    (inputs / "not.png").write_bytes(b"not an image")
    (inputs / "wrong.jpg").write_bytes(png())
    (inputs / "big-dims.png").write_bytes(png((512, 300)))
    (inputs / "too-large.png").touch()
    (inputs / "too-large.png").write_bytes(b"x" * 2049)
    (inputs / "safe.png").write_bytes(png((100, 100)))
    (inputs / "link.png").symlink_to(inputs / "safe.png")
    os.link(inputs / "safe.png", inputs / "hard.png")
    os.mkfifo(inputs / "fifo.png")
    monkeypatch.setattr(files, "MAX_INPUT_BYTES", 2048)
    for raw in ("not.png", "wrong.jpg", "big-dims.png", "too-large.png", "link.png",
                "hard.png", "fifo.png", str(output / "outside.png"), "../sibling.png"):
        with pytest.raises(ValidationError):
            files.load_references([raw], klein=True)

    path = files.resolve_output_path("nested/asset.png")
    path.write_bytes(b"another writer")
    with pytest.raises(ValidationError):
        files.atomic_write(path, b"generated")
    assert path.read_bytes() == b"another writer"
    (output / "alias").symlink_to(inputs)
    for raw in ("out.jpg", "alias/cross.png", "../outside.png", f"{files.STATE_DIR}/temp.png"):
        with pytest.raises(ValidationError):
            files.resolve_output_path(raw)
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_OUTPUT_ROOT", str(Path.home()))
    with pytest.raises(ValidationError, match="HOME"):
        files.resolve_output_path("asset.png")


@pytest.mark.parametrize(("http_status", "provider_code", "expected"), [
    (401, 10000, "auth_or_access"), (429, 2018, "rate_limited"),
    (429, 3036, "quota_or_billing"), (402, 2052, "quota_or_billing"),
    (403, 5018, "unavailable"), (403, 2042, "unavailable"), (504, 2002, "ambiguous_submission"),
])
async def test_provider_errors_are_sanitized(workspace, monkeypatch, http_status, provider_code, expected):
    mock_http(monkeypatch, lambda request: httpx.Response(http_status, json={
        "success": False, "errors": [{"code": provider_code, "message": TOKEN + CDN_URL}],
    }))
    with pytest.raises(CloudflareError) as caught:
        await server.generate_image("test", confirm_cost=True, max_cost_usd=1)
    assert caught.value.code == expected
    assert TOKEN not in str(caught.value) and CDN_URL not in str(caught.value)


async def test_image_timeout_and_invalid_results(workspace, monkeypatch):
    calls = []

    def timed_out(request):
        calls.append(request.method)
        raise httpx.ReadTimeout("timeout " + TOKEN, request=request)

    mock_http(monkeypatch, timed_out)
    with pytest.raises(CloudflareError, match="Do not resubmit") as caught:
        await server.generate_image("test", confirm_cost=True, max_cost_usd=1)
    assert caught.value.code == "ambiguous_timeout" and calls == ["POST"]

    for image in ["not base64!", base64.b64encode(server.PNG_SIGNATURE + b"fake").decode()]:
        mock_http(monkeypatch, lambda request: httpx.Response(200, json={"result": {"image": image}}))
        with pytest.raises(CloudflareError):
            await server.generate_image("test", confirm_cost=True, max_cost_usd=1)
    assert not list(workspace[1].glob("*.png"))


async def test_cost_controls_and_read_only_tools(workspace, monkeypatch):
    inputs, _, _ = workspace
    (inputs / "input.png").write_bytes(png())
    quote = server.estimate_cost("flux-2-klein-4b", width=513, height=512, reference_paths=["input.png"])
    assert quote["units"] == {"output_tiles": 2, "input_tiles": 1}
    assert quote["estimated_neurons"] == 57.47
    assert quote["remaining_free_allowance"] == "unknown"
    assert server.estimate_cost("flux-2-klein-9b", reference_paths=["input.png"])["estimated_cost"] == pytest.approx(0.017, abs=1e-7)
    assert server.estimate_cost("kling-v4", duration=3)["approval_estimate"] == 0.49455
    assert server.estimate_cost("ltx-2-3-fast", resolution="4k", duration=6)["estimated_cost"] == 1.44
    assert server.estimate_cost("flux-2-dev")["estimated_cost"] is None
    catalog_response = server.list_models()
    assert all(entry["account_availability"] == "unknown_not_checked" for entry in catalog_response["models"])
    assert not server.list_models("kling-v4")["models"][0]["configured_locally"]
    assert not server.list_models("flux-2-dev")["models"][0]["implemented"]
    assert TOKEN not in json.dumps(catalog_response) and ACCOUNT not in json.dumps(catalog_response)

    with pytest.raises(ValidationError, match="requires confirm_cost"):
        await server.generate_image("test")
    with pytest.raises(ValidationError, match="exceeds max_cost_usd"):
        await server.generate_image("test", confirm_cost=True, max_cost_usd=0)
    with pytest.raises(ValidationError, match="video is disabled"):
        await server.generate_video("test", confirm_cost=True, max_cost_usd=10)
    with pytest.raises(ValidationError, match="Unknown cost"):
        pricing.authorize(catalog.MODELS["flux-2-dev"], {"approval_estimate": None}, confirm_cost=True,
                          max_cost_usd=10, has_references=False)
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_LEGACY_AUTO_APPROVE_USD", "1")
    with pytest.raises(ValidationError, match="requires confirm_cost"):
        await server.generate_image("test", confirm_cost=False)
    with pytest.raises(ValidationError, match="requires confirm_cost"):
        await server.generate_image("test", reference_paths=["input.png"], share_references=True)
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_MAX_COST_USD", "0")
    with pytest.raises(ValidationError, match="operator"):
        await server.generate_image("test", confirm_cost=True, max_cost_usd=1)
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_DISABLE_INFERENCE", "1")
    with pytest.raises(ValidationError, match="Inference disabled"):
        await server.generate_image("test", confirm_cost=True, max_cost_usd=1)


@pytest.fixture
def mp4(tmp_path):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg + ffprobe needed to build and inspect deterministic video fixtures")
    path = tmp_path / "synthetic.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=green:size=320x240:rate=24:duration=1", "-an", "-c:v", "mpeg4",
                    "-y", str(path)], check=True, capture_output=True, timeout=10)
    return path.read_bytes()


@pytest.fixture
def video_config(workspace, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_ENABLE_VIDEO", "1")
    monkeypatch.setenv(video.DOWNLOAD_HOSTS, CDN)
    monkeypatch.setenv(video.REFERENCE_HOSTS, REFS)
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MCP_GATEWAY_ID", "dedicated-fixture")

    async def public_ip(host):
        assert host == CDN
        return "1.1.1.1"

    monkeypatch.setattr(video, "_public_ip", public_ip)
    return workspace


async def test_kling_background_complete_git_safe_manifest(video_config, monkeypatch, mp4):
    inputs, output, _ = video_config
    names = ["closed.png", "half.png", "open.png"]
    for name in names:
        (inputs / name).write_bytes(png(metadata=True))
    release = asyncio.Event()
    calls = []

    async def handler(request):
        calls.append(request.method)
        if request.method == "POST":
            assert str(request.url) == RUN_URL
            assert request.headers["cf-aig-max-attempts"] == "1"
            assert request.headers["cf-aig-collect-log-payload"] == "false"
            assert request.headers["cf-aig-gateway-id"] == "dedicated-fixture"
            assert request.headers["authorization"] == f"Bearer {TOKEN}"
            body = json.loads(request.content)
            assert body["model"] == "klingai/kling-v4"
            params = body["input"]
            assert params["duration"] == 3 and params["resolution"] == "720p"
            assert "fps" not in params and "generate_audio" not in params
            for field in (params["first_frame"], params["middle_frames"][0], params["last_frame"]):
                prefix, contents = field.split(",", 1)
                assert prefix == "data:image/png;base64"
                assert b"never-upload-this-field" not in base64.b64decode(contents)
            await release.wait()
            return httpx.Response(200, headers={"cf-aig-request-id": "gateway-abcd"}, json={
                "state": "Completed", "id": "provider-abcd", "result": {"video": CDN_URL},
            })
        assert request.url.host == "1.1.1.1"
        assert request.headers["host"] == CDN and request.extensions["sni_hostname"] == CDN
        assert "authorization" not in request.headers
        return httpx.Response(200, headers={"Content-Type": "video/mp4"}, content=mp4)

    mock_http(monkeypatch, handler)
    queued = await server.generate_video(
        f"Open the package from @image_1 to @image_3. {TOKEN} {CDN_URL}", start_image=names[0],
        keyframes=[names[1]], end_image=names[2], duration=3, share_references=True,
        confirm_cost=True, max_cost_usd=0.50, output_path="pack.mp4",
        write_manifest=True, include_private_metadata=True,
    )
    assert queued["status"] == "queued"
    job_id = queued["job_id"]
    task = video.ACTIVE[job_id]
    release.set()
    updated = await task
    assert updated["status"] == "completed", updated
    assert server.get_video_status(job_id)["asset"]["has_audio"] is False
    assert (await server.recover_video(job_id))["status"] == "completed"
    assert calls == ["POST", "GET"]
    assert updated["remote_task_id"] == "provider-abcd"
    assert updated["gateway_request_id"] == "gateway-abcd"
    assert (output / "pack.mp4").read_bytes() == mp4
    metadata = server.get_manifest("pack.mp4")
    assert [ref["name"] for ref in metadata["references"]] == names
    assert metadata["result"]["width"] == 320
    saved = json.dumps(metadata) + files.state_path(job_id).read_text()
    assert TOKEN not in saved and CDN_URL not in saved and "secret-download" not in saved


@pytest.mark.parametrize("model", ["ltx-2-3-fast", "ltx-2-3-pro"])
async def test_ltx_silent_payload_and_download_recovery(video_config, monkeypatch, mp4, model):
    calls = []
    first_url, last_url = f"https://{REFS}/a.png?secret=one", f"https://{REFS}/b.png?secret=two"

    def handler(request):
        calls.append(request.method)
        if request.method == "POST":
            body = json.loads(request.content)
            assert body == {"model": f"lightricks/{model}", "input": {
                "prompt": "grow gradually", "image_uri": first_url, "last_frame_uri": last_url,
                "duration": 6, "resolution": "720x1280", "fps": 25, "generate_audio": False,
            }}
            return httpx.Response(200, json={"success": True, "result": {
                "state": "Completed", "result": {"video": CDN_URL},
            }})
        if calls.count("GET") == 1:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/other"})
        return httpx.Response(200, headers={"Content-Type": "video/mp4"}, content=mp4)

    mock_http(monkeypatch, handler)
    pending = await server.generate_video(
        "grow gradually", model, start_image=first_url, end_image=last_url, audio=False, fps=25,
        resolution="720p", aspect_ratio="9:16", background=False, share_references=True,
        confirm_cost=True, max_cost_usd=1, write_manifest=True, output_path="growth.mp4",
    )
    assert pending["status"] == "download_pending"
    assert "secret-download" not in json.dumps(pending)
    assert first_url not in files.state_path(pending["job_id"]).read_text()
    recovered = await server.recover_video(pending["job_id"])
    assert recovered["status"] == "completed", recovered
    assert calls == ["POST", "GET", "GET"]
    assert server.get_manifest("growth.mp4")["references"][0]["url_sha256"] == files.sha256(first_url.encode())


@pytest.mark.parametrize(("failure", "expected_status", "error"), [
    ("timeout", "outcome_unknown", "ambiguous_timeout"),
    ("remote_pending", "remote_pending", None),
    ("invalid_mp4", "download_pending", "invalid_video"),
    ("large", "download_pending", "response_size"),
    ("mime", "download_pending", "invalid_video"),
    ("untrusted", "download_pending", "download_validation_or_local"),
])
async def test_video_uncertainty_never_reposts(video_config, monkeypatch, failure, expected_status, error):
    calls = []
    monkeypatch.setattr(video, "require_probe", lambda: "unused-ffprobe")

    def handler(request):
        calls.append(request.method)
        if request.method == "POST":
            if failure == "timeout":
                raise httpx.ReadTimeout("ambiguous")
            if failure == "remote_pending":
                return httpx.Response(202, json={"state": "Pending", "id": "run_fixture"})
            url = CDN_URL if failure != "untrusted" else "https://unapproved.example.com/result"
            return httpx.Response(200, json={"state": "Completed", "result": {"video": url}})
        if failure == "large":
            return httpx.Response(200, headers={"Content-Type": "video/mp4",
                                              "Content-Length": str(files.MAX_VIDEO_BYTES + 1)})
        if failure == "mime":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>")
        return httpx.Response(200, headers={"Content-Type": "video/mp4"}, content=b"corrupt")

    mock_http(monkeypatch, handler)
    job = await server.generate_video("test", background=False, confirm_cost=True, max_cost_usd=1)
    assert job["status"] == expected_status
    assert job.get("error") == error
    again = await server.recover_video(job["job_id"])
    assert again["status"] == expected_status and calls.count("POST") == 1
    if failure == "remote_pending":
        assert again["remote_task_id"] == "run_fixture"
    if failure == "untrusted":
        assert calls == ["POST"]
    assert not list(video_config[1].glob("*.mp4"))


@pytest.mark.parametrize("url", [
    "http://downloads.example.com/file", "https://other.example.com/file",
    "https://downloads.example.com@localhost/file", "https://127.0.0.1/file",
    "https://downloads.example.com:444/file", "https://downloads.example.com/file#secret",
])
def test_url_allowlist(url):
    with pytest.raises(ValidationError):
        transport.validate_https_url(url, frozenset({CDN}))


@pytest.mark.parametrize("kwargs", [
    {"seed": 1}, {"model": "kling-v4", "audio": False}, {"model": "ltx-2-3-fast", "resolution": "4k", "duration": 12},
    {"model": "ltx-2-3-fast", "resolution": "720x1280", "aspect_ratio": "16:9"},
    {"model": "ltx-2-3-pro", "duration": 12}, {"start_image": "missing.png", "aspect_ratio": "16:9"},
])
async def test_incompatible_video_options(video_config, kwargs):
    if "seed" in kwargs:
        tools = await server.mcp.list_tools()
        schema = next(tool.input_schema for tool in tools if tool.name == "generate_video")
        assert "seed" not in schema["properties"] and schema["additionalProperties"] is False
        from mcp.server.mcpserver.exceptions import ToolError
        with pytest.raises(ToolError, match="Unknown tool argument"):
            await server.mcp.call_tool("generate_video", {"prompt": "ignored", **kwargs})
        return
    with pytest.raises(ValidationError):
        await server.generate_video("test", confirm_cost=True, max_cost_usd=10, **kwargs)


async def test_interrupted_job_without_result_is_not_resubmitted(workspace):
    job_id = "d" * 32
    files.save_json(files.state_path(job_id), {"job_id": job_id, "version": 1, "status": "submitting"})
    assert server.get_video_status(job_id)["status"] == "outcome_unknown"
    assert (await server.recover_video(job_id))["status"] == "outcome_unknown"


@pytest.mark.parametrize("overrides", [
    {"confirm_cost": CDN_URL}, {"max_cost_usd": True}, {"max_cost_usd": "1"},
])
async def test_mcp_rejects_coerced_consent_and_sanitizes_argument_errors(workspace, overrides):
    from mcp.server.mcpserver.exceptions import ToolError

    arguments = {"prompt": "test", "confirm_cost": True, "max_cost_usd": 1}
    arguments.update(overrides)
    with pytest.raises(ToolError, match="Invalid types") as caught:
        await server.mcp.call_tool("generate_image", arguments)
    assert CDN_URL not in str(caught.value)


def test_credentials_must_be_regular_unlinked_file(workspace, tmp_path):
    credentials = workspace[2]
    symlink = tmp_path / "redirect.env"
    symlink.symlink_to(credentials)
    with pytest.raises(ValidationError, match="Unable to read"):
        server.load_credentials(symlink)
    os.link(credentials, tmp_path / "linked.env")
    with pytest.raises(ValidationError, match="Unable to read"):
        server.load_credentials(credentials)

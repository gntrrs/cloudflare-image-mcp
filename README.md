# Cloudflare Image MCP

[![CI](https://github.com/gntrrs/cloudflare-image-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/gntrrs/cloudflare-image-mcp/actions/workflows/ci.yml)

A local Model Context Protocol (MCP) server over stdio. It generates and edits PNG images through Cloudflare Workers AI, and optionally generates MP4 clips through Cloudflare AI Gateway. It also provides offline cost estimates and optional JSON manifests.

**v0.2.0:** offline validation covers mocked provider responses and synthetic media. A controlled live check from the installed wheel also verified FLUX.2 Klein 4B image generation at 512×512, PNG integrity, manifest creation and `get_manifest`. Actual billing, other models, reference editing and video remain unverified live. See [CHANGELOG.md](CHANGELOG.md) for changes since 0.1.0.

## Demo

A prior recording of the `generate_image` workflow in OpenCode using FLUX.2 Klein 4B. It illustrates the workflow; follow the approval steps below for this version.

![OpenCode submits an image prompt and displays the resulting PNG](docs/demo.gif)

## Install

Use **Linux** with Python **3.11 or newer** and a filesystem that supports hard links. OpenCode V2 is an optional MCP client. Native macOS, Windows, and WSL are outside the tested support scope. Image tools do not need FFmpeg or local model weights.

From the repository directory:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
```

To run the stdio server, point your MCP client at `.venv/bin/python -m cloudflare_image_mcp.server` or the installed `.venv/bin/cloudflare-image-mcp` command. The source checkout also retains `server.py` as a launcher. Keep stdout reserved for MCP traffic.

### Configure credentials and OpenCode

For generation, create `~/.config/opencode/secrets/cloudflare.env` outside the repository with owner-only permissions (`chmod 600`). Add these entries with your own values:

```dotenv
CLOUDFLARE_ACCOUNT_ID=YOUR_ACCOUNT_ID
CLOUDFLARE_API_TOKEN=YOUR_API_TOKEN
```

Use an account-scoped token with **Workers AI → Read**, and confirm the permissions and billing route for your account. To use a different file, set `CLOUDFLARE_CREDENTIALS_PATH` in the server process; `CLOUDFLARE_ENV_FILE` remains a supported alias. Use a regular file and a path without symlinks. Configure the file path only; keep credential values out of OpenCode configuration, prompts, logs and the repository.

In the workspace's `opencode.jsonc`, add the server under `mcp.servers`. Replace the placeholder paths with absolute paths and create a dedicated output directory that you control:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "cloudflare-image": {
        "type": "local",
        "command": ["/path/to/cloudflare-image-mcp/.venv/bin/python", "-m", "cloudflare_image_mcp.server"],
        "cwd": "/path/to/media-output",
        "environment": {
          "CLOUDFLARE_IMAGE_MCP_DISABLE_INFERENCE": "1"
        }
      }
    }
  }
}
```

Run `opencode mcp list` in the workspace or check `/mcps`. Connecting and listing tools do not contact Cloudflare. This example starts in inspection-only mode; remove `CLOUDFLARE_IMAGE_MCP_DISABLE_INFERENCE` from the server environment when you want to allow explicitly approved generation. See the [OpenCode MCP documentation](https://opencode.ai/docs/mcp-servers/) for configuration and timeouts. A workspace override replaces the whole server entry of the same name.

## Tools

| Tool | What it does |
| --- | --- |
| `list_models` | Lists documented capabilities, implemented adapters, rates and local readiness. Does not check account access or balance. |
| `estimate_cost` | Quotes list-price units and USD without a network request. Reads approved local image references to measure them if `reference_paths` is provided. |
| `generate_image` | Generates a PNG from a prompt or edits using approved local references. Returns the output path, model, bytes, dimensions and estimate. |
| `generate_video` | Starts an optional video job and returns a local job ID or the final job state. Background mode is the default. |
| `get_video_status` | Reads local job state without polling Cloudflare. |
| `recover_video` | Retries downloading an existing result. Never submits inference. |
| `get_manifest` | Reads the optional JSON sidecar and verifies it matches the current PNG or MP4. |

### Image models and arguments

| Model | Supported requests |
| --- | --- |
| `flux-1-schnell` | Text to image. `steps` 1–8 (default 4). No dimensions, guidance, seed or references. |
| `flux-2-klein-4b` (default), `flux-2-klein-9b` | Text to image or up to four local reference images, each under 512 px on both axes. `width` and `height`: 256–1920 (default 1024×768), optional finite `guidance` and integer `seed`. Omit `steps`: Klein uses four fixed steps. |

Image requests accept a nonblank `prompt` (up to 2,048 characters); aliases and full model IDs are accepted. Use `reference_paths` with `share_references: true` for edits. The `tools/list` schema is the reference for available arguments. `flux-2-dev`, `ltx-2-5-fast` and `kling-v4-flash` are catalog entries without generation adapters.

**Example:** Call `estimate_cost` first, with the same model and size; include the same `reference_paths` if editing.

```json
{"model": "flux-2-klein-4b", "width": 512, "height": 512}
```

After approving the estimate, pass these arguments to `generate_image`:

```json
{
  "prompt": "A paper boat on still water, studio lighting, no text",
  "model": "flux-2-klein-4b",
  "width": 512,
  "height": 512,
  "output_path": "examples/paper-boat.png",
  "confirm_cost": true,
  "max_cost_usd": 0.001,
  "write_manifest": true
}
```

### Optional video

Install `ffprobe` from FFmpeg and run on Linux with `/proc/self/fd` available. For video tests, install `ffmpeg` as well. Set `CLOUDFLARE_IMAGE_MCP_ENABLE_VIDEO=1` and configure `CLOUDFLARE_IMAGE_MCP_VIDEO_DOWNLOAD_HOSTS` with the exact trusted DNS hostnames from which your gateway returns video. LTX reference URLs additionally require `CLOUDFLARE_IMAGE_MCP_VIDEO_REFERENCE_HOSTS`. Both lists are comma-separated and disallow wildcards. Documentation example URLs are not a production host list.

- **Kling 4.0 (`kling-v4`):** 3–30 s, 720p or 1080p. Text-only requests accept `aspect_ratio` (`21:9`, `16:9`, `9:16`, `1:1`). With images, omit that argument and use `start_image`, optional ordered `keyframes`, and optional `end_image`. Up to ten local PNG/JPEG frames total, including up to nine middle frames. Each must be at least 300 px per side with an aspect ratio between 2:5 and 5:2. Frame order determines `@image_1`, `@image_2`, and so on. The adapter has no `fps`, audio or seed control for Kling.
- **LTX 2.3 Fast and Pro (`ltx-2-3-fast`, `ltx-2-3-pro`):** text or an approved HTTPS start frame and optional end frame; no middle frames. Fast supports 6–20 s in two-second increments; above 10 s it is limited to 720p/1080p at 24/25 fps. Pro supports 6, 8 and 10 s. Both offer up to 4K, portrait or landscape, and support `audio` (default `false`). The server checks that silent requests return a clip with no audio track.

For example, quote `{"model":"ltx-2-3-fast","duration":6,"resolution":"720p","audio":false}` via `estimate_cost`. After approval and video setup, use the same options in `generate_video`, plus a prompt, `confirm_cost: true` and your approved numeric `max_cost_usd`. Use `has_video_frames: true` when quoting a request with frames; each actual request with frames also needs `share_references: true`. `background` runs a synchronous provider request in a local background task; keep the MCP process running while it works. If `background` is false, allow a client execution timeout (milliseconds in OpenCode) for submission, download and validation.

Video uses the [AI Gateway REST API](https://developers.cloudflare.com/ai-gateway/usage/rest-api/). Set `CLOUDFLARE_IMAGE_MCP_GATEWAY_ID` to select a dedicated gateway; if omitted, Cloudflare uses the account's default. Use an authenticated gateway and confirm regional/model access, provider terms, retention and billing. Check available [Unified Billing](https://developers.cloudflare.com/ai-gateway/features/unified-billing/) credits, auto top-up and gateway [spend policies](https://developers.cloudflare.com/ai-gateway/features/policies/). An applicable stored default provider key may take priority over Unified Billing. The Workers AI daily allocation does not cover these third-party clips.

For a job in `download_pending`, fix the download or destination issue and call `recover_video` with the local `job_id`. For `remote_pending`, `outcome_unknown` or a timeout with an uncertain outcome, check the provider before taking further action; the server does not poll remote jobs or automatically resubmit generation. A local job ID is not a provider idempotency key.

## Costs, safeguards and local files

- **Approval:** Generation requires `confirm_cost: true` and a finite, non-negative numeric `max_cost_usd`. Set `CLOUDFLARE_IMAGE_MCP_MAX_COST_USD` for an additional operator limit per request. Unknown estimates are blocked. Video is disabled by default.
- **Estimates:** The bundled [rate table](cloudflare_image_mcp/rates.json) was checked against the public rate pages on December 18, 2026. It does not refresh automatically; check current prices before approving a request. [Workers AI](https://developers.cloudflare.com/workers-ai/platform/pricing/) publishes 10,000 Neurons/day of free allocation and USD 0.011 per 1,000 Neurons above it on Workers Paid. Estimates do not deduct that allocation or check balances. Schnell assumes a 1024×1024 output; Klein uses tile or megapixel rounding. Video estimates are based on seconds and resolution; `approval_estimate` includes the 5% Unified Billing credit purchase fee. Provider rounding, taxes, BYOK and pricing changes can affect actual charges. The local limit compares an estimate; it is neither a billable spending cap nor a cumulative budget.
- **Roots and references:** Output defaults to the server's working directory. `CLOUDFLARE_IMAGE_MCP_OUTPUT_ROOT` overrides `CLOUDFLARE_IMAGE_MCP_ROOT`, which overrides the working directory. Set `CLOUDFLARE_IMAGE_MCP_INPUT_ROOT` before reading local references. Use absolute, dedicated input and output directories under your control. The server rejects traversal, symlinks, multiply linked files and special files, and will not accept your home directory or the filesystem root as an authorized root. Local PNG/JPEG references are limited to 8 MiB each, 24 MiB combined after re-encoding and 20 megapixels per image. Re-encoding strips metadata without altering the originals. Send only material approved for the provider. An LTX URL can be fetched by that provider; the server validates the hostname against the configured list but does not fetch or host the reference itself.
- **Outputs:** `output_path` is optional; otherwise a unique name is chosen. Use `.png` for images and `.mp4` for video. `overwrite` defaults to false. New files are written atomically with mode `0600`; image and video outputs are limited to 32 MiB and 128 MiB respectively. `timeout_seconds` defaults to 180 for image (range 1–600) and 300 for video (range 1–900).
- **Manifests and jobs:** `write_manifest: true` saves `<file>.manifest.json` with model, parameters, measured output details, hashes and the estimate. Prompts and reference basenames are omitted by default; `include_private_metadata: true` can add them. Keep these sidecars private even without prompts. Replacing an output with an existing sidecar requires both `overwrite` and `write_manifest`. Each file is committed to disk separately; a sidecar write failure can leave a saved output with `manifest_warning`. The private `.cloudflare-media-jobs/` directory may hold a signed download URL until recovery succeeds.
- **Transport:** The client bounds response sizes, verifies HTTPS certificates, avoids redirects and inherited HTTP proxies, and sanitizes provider errors. Video downloads connect to a checked public DNS address for an allowed hostname, preserve its TLS identity and send no Cloudflare token to the media host. Gateway requests ask for one attempt and skip caching and payload logging; provider and billing retention may still apply. The file controls do not isolate other processes running as the same user. MCP clients may retain prompts and tool arguments in logs or transcripts.

## Upgrading from 0.1.0

The stdio entry points, default model (`flux-2-klein-4b`), `flux-1-schnell`, credential-file options and the `output_path`, `model` and `bytes_written` result fields remain available. Explicit PNG paths under the configured root still work.

- Update existing callers to quote and supply `confirm_cost` and `max_cost_usd`. An operator can set `CLOUDFLARE_IMAGE_MCP_LEGACY_AUTO_APPROVE_USD` to opt in to a per-request estimate limit for old text-only Schnell and Klein 4B calls that leave the cost arguments unset. An explicit `confirm_cost: false` blocks the call. The legacy option is unset by default and cannot authorize references, Klein 9B or video.
- Remove unknown and model-incompatible arguments that were previously ignored (for example `steps` for Klein, or `width` for Schnell). Use JSON booleans for consent and overwrite, and a JSON number for the cost limit. Blank prompts and non-finite guidance are rejected.
- Use a dedicated absolute output directory rather than a relative root or the home directory. Non-PNG output names, traversal and symlinked directories are rejected; scripts that relied on the old auto-generated filename pattern should use the returned path. Replace any credential-file links with a regular file on a non-symlinked path. New files are private to the server user by default.

## Offline tests

```sh
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
```

Tests use mock responses, block live HTTP and DNS, and do not consume Cloudflare quota. Video cases that create synthetic MP4 fixtures require `ffmpeg` and `ffprobe`.

The GitHub Actions CI workflow is configured to run these offline checks on Linux with Python 3.11 and 3.14, with FFmpeg and FFprobe installed so video tests are not skipped. It also builds and validates the sdist and wheel, and checks an isolated wheel installation and offline MCP startup without Cloudflare credentials.

## License

The project's own code is licensed under [MIT](LICENSE). Cloudflare services and third-party models have separate terms.

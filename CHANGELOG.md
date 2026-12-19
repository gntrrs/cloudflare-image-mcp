# Changelog

All notable changes to this project are documented here.

## [0.2.0] - 2026-12-19

### Added

- Modular MCP package with `generate_image`, `list_models`, `estimate_cost`, `generate_video`, `get_video_status`, `recover_video` and `get_manifest`.
- `flux-2-klein-9b` image generation and image editing with up to four approved local PNG/JPEG references for Klein 4B and 9B.
- Offline cost estimates from a dated rate table, including Workers AI Neurons and AI Gateway video pricing.
- Explicit per-request cost approval with `confirm_cost` and `max_cost_usd`, plus operator limits, an inference-disable switch and opt-in legacy approval for 0.1.0 image calls.
- Optional JSON manifests with model, parameters, output measurements, hashes and estimates, verifiable with `get_manifest`.
- Optional Kling 4.0 and LTX 2.3 Fast/Pro video through AI Gateway, disabled by default, with background job state and download-only recovery.
- File, transport and credential safeguards, including descriptor-based path handling, bounded responses, sanitized provider errors and video download allowlists.
- Expanded offline tests covering image references, cost controls, manifests, file safety, error sanitization and synthetic video jobs.
- GitHub Actions CI on Linux with Python 3.11 and 3.14, FFmpeg/FFprobe installed, distribution checks and isolated wheel validation.
- Controlled live validation from the installed wheel for FLUX.2 Klein 4B at 512×512, confirming a valid PNG, manifest integrity and `get_manifest` retrieval.
- Public README in English, a demo GIF and this changelog.
- Installable console entry point `cloudflare-image-mcp` and explicit package data for `rates.json`.

### Changed

- Bumped the package version to 0.2.0 and added explicit dependencies on Pydantic 2, with bounded major versions for MCP, HTTPX and Pydantic.
- Tailored packaging metadata with MIT license metadata, README inclusion and Linux classifier.
- Hardened `.gitignore` rules for generated media, private job state and manifests while retaining the public demo GIF exception.
- Default image output names and file metadata handling are more restrictive; generated files are created with mode `0600`.
- Error responses omit provider bodies and signed URLs; HTTP requests avoid redirects and inherited proxies.
- The video path requires Linux `/proc/self/fd` and `ffprobe`; video tests also use `ffmpeg` for synthetic fixtures.

### Breaking changes

- Generation now requires `confirm_cost: true` and a finite, non-negative numeric `max_cost_usd`. Leaving them unset can only use the opt-in `CLOUDFLARE_IMAGE_MCP_LEGACY_AUTO_APPROVE_USD` fallback for text-only Schnell and Klein 4B requests; explicit `confirm_cost: false` is rejected.
- Unknown tool arguments and model-incompatible arguments are rejected instead of ignored. Use JSON booleans for consent and overwrite, a JSON number for `max_cost_usd`, and omit `steps` for Klein.
- Blank prompts and non-finite `guidance` are rejected. Credential files must be regular, non-symlinked, non-hardlinked files; symlinks and private paths are rejected.
- Output roots must be dedicated absolute directories; home and filesystem-root paths, traversal and symlinked output directories are rejected. Output names must have the correct extension.
- Auto-generated output filenames changed; callers should use the returned `output_path` instead of predicting the filename.

### Known limitations

- Offline validation uses mocked provider responses and synthetic media. One controlled live check from the installed wheel verified FLUX.2 Klein 4B image generation at 512×512, including PNG integrity and manifest retrieval. Actual account charges, remaining quota, other models, reference editing and video have not been verified live.
- Supported and tested platform is Linux with Python 3.11+; native macOS, Windows and WSL are not in the tested scope.
- The bundled rates are a snapshot checked on 2026-12-18 and do not refresh automatically.
- `flux-2-dev`, `ltx-2-5-fast` and `kling-v4-flash` are catalog entries without generation adapters.
- Remote video jobs are not polled automatically, and ambiguous submissions are not automatically retried.
- Cloudflare credentials and an authenticated gateway with approved billing are required for real generation; CI never uses them or makes inference calls.

## [0.1.0] - 2026-10-30

### Added

- Initial public release of the local stdio MCP server for Workers AI image generation.
- `generate_image` with `flux-1-schnell` and `flux-2-klein-4b`, PNG normalization, output-root path checks and overwrite protection.
- Credential-file loading from `~/.config/opencode/secrets/cloudflare.env`, OpenCode configuration guidance, MIT license and offline server tests.

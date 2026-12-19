"""Supported request options and evaluated (but not shipped) models."""

from dataclasses import dataclass
from typing import Any

from .errors import ValidationError

DOCS = "https://developers.cloudflare.com"
WORKERS_PRICING = f"{DOCS}/workers-ai/platform/pricing/"
GATEWAY_REST = f"{DOCS}/ai-gateway/usage/rest-api/"
PERMISSION = "Cloudflare API token: Account > Workers AI > Read"


@dataclass(frozen=True)
class Model:
    id: str
    provider: str
    transport: str
    parameters: tuple[str, ...]
    reference_limit: int = 0
    reference_transport: str | None = None
    durations: tuple[int, ...] = ()
    resolutions: tuple[str, ...] = ()
    aspects: tuple[str, ...] = ()
    fps_values: tuple[int, ...] = ()
    default_duration: int = 0
    default_resolution: str = ""
    middle_limit: int = 0
    note: str = ""
    implemented: bool = True

    @property
    def name(self) -> str:
        return self.id.rsplit("/", 1)[-1]

    @property
    def video(self) -> bool:
        return self.transport == "gateway_rest"

    @property
    def documentation(self) -> str:
        path = f"ai/models/{self.id}" if self.video else f"workers-ai/models/{self.name}"
        return f"{DOCS}/{path}/"

    @property
    def pricing_source(self) -> str:
        return self.documentation if self.video else WORKERS_PRICING


def flux(name: str, transport: str, **kwargs: Any) -> Model:
    params = ("prompt", "steps") if transport == "workers_json" else (
        "prompt", "width", "height", "guidance", "seed", "reference_paths",
    )
    if name == "flux-2-dev":
        params += ("steps",)
    return Model(f"@cf/black-forest-labs/{name}", "Black Forest Labs", transport,
                 params, **kwargs)


LTX_RESOLUTIONS = ("1280x720", "720x1280", "1920x1080", "1080x1920",
                   "2560x1440", "1440x2560", "3840x2160", "2160x3840")
LTX_LONG = (6, 8, 10, 12, 14, 16, 18, 20)
KLING_ASPECTS = ("21:9", "16:9", "9:16", "1:1")


def ltx(name: str, durations: tuple[int, ...], **kwargs: Any) -> Model:
    return Model(
        f"lightricks/{name}", "Lightricks", "gateway_rest",
        ("prompt", "start_image", "end_image", "duration", "resolution", "aspect_ratio", "fps", "audio"),
        reference_limit=2, reference_transport="https_uri",
        durations=durations, resolutions=LTX_RESOLUTIONS, aspects=("16:9", "9:16"),
        fps_values=(24, 25, 48, 50), default_duration=6, default_resolution="1280x720",
        **kwargs,
    )


MODELS = {model.name: model for model in (
    flux("flux-1-schnell", "workers_json"),
    flux("flux-2-klein-4b", "workers_multipart", reference_limit=4, reference_transport="multipart"),
    flux("flux-2-klein-9b", "workers_multipart", reference_limit=4, reference_transport="multipart"),
    flux("flux-2-dev", "workers_multipart", reference_limit=4, reference_transport="multipart",
         implemented=False, note="Documented adjustable steps; deferred until account access and terms are verified."),
    ltx("ltx-2-3-fast", LTX_LONG, note="Over 10s requires 720p/1080p and 24/25 fps."),
    ltx("ltx-2-3-pro", (6, 8, 10), note="Higher-fidelity alternative; HTTPS references only."),
    ltx("ltx-2-5-fast", (2, 3, 4, 5, *LTX_LONG), implemented=False,
        note="Deferred: same HTTPS reference requirement, more expensive than 2.3 Fast."),
    Model("klingai/kling-v4", "Kling AI", "gateway_rest",
          ("prompt", "start_image", "end_image", "keyframes", "duration", "resolution", "aspect_ratio"),
          reference_limit=10, reference_transport="local_base64", durations=tuple(range(3, 31)),
          resolutions=("720p", "1080p"), aspects=KLING_ASPECTS, default_duration=5,
          default_resolution="720p", middle_limit=9,
          note="Aspect follows keyframes; no documented audio or seed controls."),
    Model("klingai/kling-v4-flash", "Kling AI", "gateway_rest",
          ("prompt", "duration", "resolution", "aspect_ratio"),
          durations=tuple(range(3, 21)), resolutions=("720p",), aspects=KLING_ASPECTS,
          default_duration=5, default_resolution="720p", implemented=False,
          note="Deferred: documented schema is text-to-video only."),
)}

ALIASES = {alias.lower(): model for model in MODELS.values() for alias in (model.name, model.id)}


def get_model(name: str, *, video: bool | None = None, require_adapter: bool = True) -> Model:
    model = ALIASES.get(name.strip().lower()) if isinstance(name, str) else None
    if model is None:
        raise ValidationError("Unsupported model; consult list_models")
    if require_adapter and not model.implemented:
        raise ValidationError(f"{model.id} is documented but not implemented: {model.note}")
    if video is not None and model.video != video:
        raise ValidationError("Model does not support this modality")
    return model


def video_options(
    model: Model, duration: int | None, resolution: str | None, aspect_ratio: str | None,
    fps: int | None, audio: bool | None, *, has_frames: bool = False,
) -> tuple[dict[str, Any], str]:
    duration = model.default_duration if duration is None else duration
    if type(duration) is not int or duration not in model.durations:
        raise ValidationError(f"duration not supported; allowed seconds: {', '.join(map(str, model.durations))}")
    if aspect_ratio is not None and aspect_ratio not in model.aspects:
        raise ValidationError("aspect_ratio not supported by this model")
    if resolution is None:
        resolution = model.resolutions[1] if model.fps_values and aspect_ratio == "9:16" else model.default_resolution
    if model.fps_values:  # LTX: aspect is derived locally, not a wire field.
        if resolution in ("720p", "1080p", "2k", "4k"):
            i = ("720p", "1080p", "2k", "4k").index(resolution) * 2
            resolution = model.resolutions[i + (aspect_ratio == "9:16")]
        if resolution not in model.resolutions:
            raise ValidationError("resolution not supported by this model")
        w, h = map(int, resolution.split("x"))
        tier = {720: "720p", 1080: "1080p", 1440: "2k", 2160: "4k"}[min(w, h)]
        if aspect_ratio and aspect_ratio != ("16:9" if w > h else "9:16"):
            raise ValidationError("aspect_ratio conflicts with the explicit resolution")
        fps = 24 if fps is None else fps
        if type(fps) is not int or fps not in model.fps_values:
            raise ValidationError("fps must be 24, 25, 48 or 50")
        if model.name == "ltx-2-3-fast" and duration > 10 and (min(w, h) > 1080 or fps > 25):
            raise ValidationError("LTX Fast above 10s requires 720p/1080p at 24/25 fps")
        if audio is not None and type(audio) is not bool:
            raise ValidationError("audio must be a boolean")
        return {"duration": duration, "resolution": resolution, "fps": fps,
                "generate_audio": False if audio is None else audio}, tier
    if fps is not None or audio is not None:
        raise ValidationError("fps and audio are not documented for this model")
    if resolution not in model.resolutions:
        raise ValidationError("resolution not supported by this model")
    if has_frames and aspect_ratio is not None:
        raise ValidationError("Kling ignores aspect_ratio with keyframes; omit it and prepare matching frames")
    return {"duration": duration, "resolution": resolution, "aspect_ratio": aspect_ratio or "16:9"}, resolution

"""Offline estimates and fail-closed per-request spending policy."""

import json
import math
import os
from decimal import Decimal, InvalidOperation
from importlib.resources import files
from typing import Any

from .catalog import Model
from .errors import ValidationError

RATES = json.loads(files(__package__).joinpath("rates.json").read_text(encoding="utf-8"))
LEGACY = {"flux-1-schnell", "flux-2-klein-4b"}


def estimate(
    model: Model, parameters: dict[str, Any],
    reference_sizes: list[tuple[int, int]] | None = None, *, tier: str | None = None,
) -> dict[str, Any]:
    rate = RATES["models"].get(model.name, {})
    units: dict[str, Any] = {}
    neurons = usd = approval = None
    uncertainties = ["List-price estimate, not a bill or a provider-enforced cap. Taxes and discounts excluded."]
    sizes = reference_sizes or []
    if tier is not None:
        units = {"seconds": parameters["duration"], "resolution_tier": tier}
        if tier in rate:
            usd = Decimal(rate[tier]) * units["seconds"]
            approval = usd * (1 + Decimal(RATES["gateway"]["unified_credit_purchase_fee"]))
        uncertainties += ["Approval comparison includes the 5% Unified Billing credit purchase fee.",
                          "If a gateway uses stored provider credentials, actual vendor prices can differ."]
    else:
        def tiles(w: int, h: int) -> int:
            return math.ceil(w / 512) * math.ceil(h / 512)

        if rate and model.name == "flux-1-schnell":
            units = {"output_tiles": 4, "steps": parameters["steps"]}
            neurons = Decimal(rate["tile"]) * 4 + Decimal(rate["step"]) * units["steps"]
            uncertainties.append("Schnell exposes no dimensions; assumes a 1024×1024 output.")
        elif rate and model.name == "flux-2-klein-4b":
            units = {"output_tiles": tiles(parameters["width"], parameters["height"]),
                     "input_tiles": sum(tiles(w, h) for w, h in sizes)}
            neurons = (Decimal(rate["output_tile"]) * units["output_tiles"]
                       + Decimal(rate["input_tile"]) * units["input_tiles"])
            uncertainties.append("Rounds each image axis to full 512 px tiles; backend rounding can differ.")
        elif rate and model.name == "flux-2-klein-9b":
            output_mp = math.ceil(parameters["width"] * parameters["height"] / 1024**2)
            units = {"first_output_mp": 1, "extra_output_mp": output_mp - 1,
                     "input_mp": sum(math.ceil(w * h / 1024**2) for w, h in sizes)}
            neurons = (Decimal(rate["output_first_mp"])
                       + Decimal(rate["output_extra_mp"]) * units["extra_output_mp"]
                       + Decimal(rate["input_mp"]) * units["input_mp"])
            uncertainties.append("Conservatively rounds each image up to full 1024×1024 MP units.")
        if neurons is not None:
            approval = usd = neurons * Decimal(RATES["workers"]["usd_per_neuron"])
        uncertainties.append("No remaining free Neurons or account plan are verified; no free allocation deducted.")
    if usd is None:
        uncertainties.append("No supported estimate for these options; inference is blocked.")
    return {
        "model": model.id, "parameters": parameters, "units": units, "currency": RATES["currency"],
        "estimated_neurons": float(neurons) if neurons is not None else None,
        "estimated_cost": float(usd) if usd is not None else None,
        "approval_estimate": float(approval) if approval is not None else None,
        "rate_source": model.pricing_source, "rate_as_of": RATES["as_of"],
        "free_allowance_daily_neurons": None if model.video else RATES["workers"]["free_neurons_per_day"],
        "remaining_free_allowance": "not_applicable" if model.video else "unknown",
        "uncertainties": uncertainties,
    }


def _money(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError
        return amount
    except (InvalidOperation, ValueError):
        raise ValidationError("Cost limits must be finite non-negative USD amounts") from None


def authorize(
    model: Model, quote: dict[str, Any], *, confirm_cost: bool | None, max_cost_usd: float | None,
    has_references: bool,
) -> None:
    if os.getenv("CLOUDFLARE_IMAGE_MCP_DISABLE_INFERENCE") == "1":
        raise ValidationError("Inference disabled by the server operator")
    amount = quote["approval_estimate"]
    if amount is None:
        raise ValidationError("Unknown cost: inference blocked")
    required = _money(amount)
    ceiling = os.getenv("CLOUDFLARE_IMAGE_MCP_MAX_COST_USD")
    if ceiling is not None and required > _money(ceiling):
        raise ValidationError("Estimate exceeds the operator's per-request limit")
    if model.video and os.getenv("CLOUDFLARE_IMAGE_MCP_ENABLE_VIDEO") != "1":
        raise ValidationError("Third-party video is disabled; operator approval is required")
    if confirm_cost is True and max_cost_usd is not None:
        if required > _money(max_cost_usd):
            raise ValidationError("Estimate exceeds max_cost_usd; no request was sent")
        return
    auto = os.getenv("CLOUDFLARE_IMAGE_MCP_LEGACY_AUTO_APPROVE_USD")
    if (confirm_cost is None and max_cost_usd is None and auto is not None
            and model.name in LEGACY and not has_references and required <= _money(auto)):
        return
    raise ValidationError("Run estimate_cost first; generation requires confirm_cost=true and max_cost_usd")

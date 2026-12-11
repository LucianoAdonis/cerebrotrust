"""Token prices, used to turn token counts into cost.

Prices change. The table below is a starting point with a date on it; override
it per project in ``cerebrotrust.toml`` ([pricing] section) or with
``set_price()``. A model that is not in the table gets ``cost = None``, never a
guessed number: an unknown cost is reported as unknown.
"""

from __future__ import annotations

# USD per million tokens: (input, output). Anthropic first-party API list prices
# as published in early November 2026. Check https://www.anthropic.com/pricing
# before quoting these to a customer.
PRICES_AS_OF = "2026-11-03"
_PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.00, 40.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
    # Mock models are simulations and cost nothing. Local models (``local:``,
    # ``ollama:``) are deliberately NOT priced at $0: they run on hardware
    # someone pays for, and an app behind a localhost gateway may be calling a
    # paid API. Their cost is unknown until a price is set, e.g. in
    # cerebrotrust.toml:  [pricing."local:my-model"] input = 0.0  output = 0.0
    "mock:*": (0.0, 0.0),
}


def set_price(model: str, input_per_mtok: float, output_per_mtok: float) -> None:
    _PRICES[model] = (float(input_per_mtok), float(output_per_mtok))


def load_prices(table: dict) -> None:
    """Load a {model: {input: x, output: y}} mapping (the toml [pricing] section)."""
    for model, p in (table or {}).items():
        set_price(model, p["input"], p["output"])


def price_for(model: str | None) -> tuple[float, float] | None:
    if not model:
        return None
    if model in _PRICES:
        return _PRICES[model]
    bare = model.split(":", 1)[-1]
    if bare in _PRICES:
        return _PRICES[bare]
    prefix = model.split(":", 1)[0] + ":*" if ":" in model else None
    if prefix and prefix in _PRICES:
        return _PRICES[prefix]
    return None


def cost_usd(model: str | None, prompt_tokens: int | None, completion_tokens: int | None) -> float | None:
    price = price_for(model)
    if price is None or prompt_tokens is None or completion_tokens is None:
        return None
    return round(prompt_tokens * price[0] / 1e6 + completion_tokens * price[1] / 1e6, 8)

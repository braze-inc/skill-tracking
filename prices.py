"""USD per million tokens, from the claude-api skill (cached 2026-11-03).
Cache reads: 0.1x input unless the skill states otherwise; writes: 1.25x (5m) / 2x (1h) input.
Haiku 5.5 is tiered by prompt size per message ($0.10/$0.50 up to 100K prompt tokens, $0.50/$2.50 above, per the skill);
its cache prices are not stated, so the generic multipliers are applied to each tier's input price.
Mythos models are omitted (not seen in transcripts)."""

PRICES = {
    "claude-fable-5-2": {"input": 8.0, "output": 40.0, "cache_read": 0.20, "cache_write": 10.0, "cache_write_1h": 16.0},
    "claude-fable-5-1": {"input": 10.0, "output": 50.0, "cache_read": 0.25, "cache_write": 12.5, "cache_write_1h": 20.0},
    "claude-fable-5": {"input": 10.0, "output": 50.0, "cache_read": 1.0, "cache_write": 12.5, "cache_write_1h": 20.0},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_read": 0.20, "cache_write": 5.0, "cache_write_1h": 8.0},
    "claude-opus-5": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25, "cache_write_1h": 10.0},
    "claude-opus-4-8": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25, "cache_write_1h": 10.0},
    "claude-opus-4-7": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25, "cache_write_1h": 10.0},
    "claude-opus-4-6": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25, "cache_write_1h": 10.0},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.10, "cache_write": 2.5, "cache_write_1h": 4.0},
    "claude-sonnet-5": {"input": 2.0, "output": 10.0, "cache_read": 0.20, "cache_write": 2.5, "cache_write_1h": 4.0},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0, "cache_read": 0.30, "cache_write": 3.75, "cache_write_1h": 6.0},
    "claude-haiku-5-5": {"tiers": [
        (100_000, {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125, "cache_write_1h": 0.20}),
        (None, {"input": 0.50, "output": 2.50, "cache_read": 0.05, "cache_write": 0.625, "cache_write_1h": 1.00}),
    ]},
    "claude-haiku-4-5": {"input": 1.0, "output": 5.0, "cache_read": 0.10, "cache_write": 1.25, "cache_write_1h": 2.0},
}


def price_for(model, prompt_tokens):
    entry = PRICES.get(model)
    if entry is None or "tiers" not in entry:
        return entry
    return next(price for limit, price in entry["tiers"] if limit is None or prompt_tokens <= limit)


def message_cost(model, tokens, cache_write_1h_tokens=0):
    """tokens: {input, output, cache_read, cache_write} of ONE message (cache_write includes the 1h part);
    the prompt size that selects a tier is input + cache_read + cache_write."""
    price = price_for(model, tokens["input"] + tokens["cache_read"] + tokens["cache_write"])
    if price is None:
        return None
    total = (
        tokens["input"] * price["input"]
        + tokens["output"] * price["output"]
        + tokens["cache_read"] * price["cache_read"]
        + (tokens["cache_write"] - cache_write_1h_tokens) * price["cache_write"]
        + cache_write_1h_tokens * price["cache_write_1h"]
    ) / 1_000_000
    return total


def cost_usd(model, tokens, cache_write_1h_tokens=0):
    cost = message_cost(model, tokens, cache_write_1h_tokens)
    return None if cost is None else round(cost, 6)

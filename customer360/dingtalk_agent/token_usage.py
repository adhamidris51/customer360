"""Per-request usage across model iterations, without recounting notifications."""
from collections.abc import Mapping

FIELDS = {
    "input_tokens": "inputTokens", "cached_input_tokens": "cachedInputTokens",
    "output_tokens": "outputTokens", "reasoning_output_tokens": "reasoningOutputTokens",
    "total_tokens": "totalTokens",
}


class TokenUsage:
    def __init__(self):
        self.previous = {}

    def increment(self, thread_id: str, usage: Mapping) -> dict[str, int]:
        last = usage.get("last")
        if not isinstance(last, Mapping):
            return {}
        total = usage.get("total")
        if not isinstance(total, Mapping):
            return {}  # Cannot reliably deduplicate without cumulative counters.
        current = {key: int(total.get(field) or 0) for key, field in FIELDS.items()}
        previous = self.previous.get(thread_id)
        self.previous[thread_id] = current
        if previous is None or current["total_tokens"] < previous["total_tokens"]:
            # First notification after resume, or a runtime counter reset: exclude
            # historical usage, retaining this response only.
            return {key: int(last.get(field) or 0) for key, field in FIELDS.items()}
        return {key: max(0, current[key] - previous[key]) for key in FIELDS}

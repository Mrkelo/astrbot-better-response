"""<NOREPLY> detection helpers for direct wake-word / @Bot suppression."""

from __future__ import annotations

import re
from typing import Iterable

_DEFAULT_TOKEN = "<NOREPLY>"
_WRAPPER_CHARS = " \t\r\n`'\"。.,，!！?？:：;；()（）"
_STANDARD_NOREPLY_CORES = ("NOREPLY", "NO_REPLY", "NO-REPLY")


def _build_token_variants(token: str) -> list[str]:
    base = (token or _DEFAULT_TOKEN).strip() or _DEFAULT_TOKEN
    upper_base = base.upper()
    variants = {upper_base}
    # Handle common LLM bracket/separator drift (e.g. qwen4 outputting [NOREPLY] for <NOREPLY>)
    unwrapped = upper_base.strip("<>[]【】()（） \t\r\n")
    if unwrapped in _STANDARD_NOREPLY_CORES:
        for core in _STANDARD_NOREPLY_CORES:
            variants.add(f"<{core}>")
            variants.add(f"[{core}]")
            variants.add(f"【{core}】")
    return sorted(variants, key=len, reverse=True)


def should_suppress_reply(
    text: str | None,
    *,
    token: str = _DEFAULT_TOKEN,
    mode: str = "contains",
) -> bool:
    """Return True when LLM output signals silence via <NOREPLY> / [NOREPLY] (or configured token)."""
    if not text:
        return False
    raw = text.strip()
    if not raw:
        return False

    variants = _build_token_variants(token)
    upper_raw = raw.upper()

    if mode == "strict":
        stripped = upper_raw.strip(_WRAPPER_CHARS)
        # Also allow code fence wrapping such as ```\n<NOREPLY>\n```
        fenced = re.sub(r"^```[A-Z0-9_-]*\s*|\s*```$", "", stripped).strip(_WRAPPER_CHARS)
        if stripped in variants or fenced in variants:
            return True
        # In strict mode, also accept bare token (e.g. "NOREPLY") if using standard token
        base_core = (token or _DEFAULT_TOKEN).strip().upper().strip("<>[]【】()（） ")
        if base_core in _STANDARD_NOREPLY_CORES:
            return stripped in _STANDARD_NOREPLY_CORES or fenced in _STANDARD_NOREPLY_CORES
        return False

    # Default "contains": match any bracketed variant anywhere in text (case-insensitive)
    return any(variant in upper_raw for variant in variants)


def extract_plain_text(chain: Iterable[object] | None) -> str:
    """Concatenate plain text segments from an AstrBot MessageChain / component list."""
    if not chain:
        return ""
    parts: list[str] = []
    for comp in chain:
        text = getattr(comp, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    return "".join(parts)

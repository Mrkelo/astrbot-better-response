"""<NOREPLY> detection helpers for direct wake-word / @Bot suppression."""

from __future__ import annotations

import re
from typing import Iterable

_DEFAULT_TOKEN = "<NOREPLY>"
_WRAPPER_CHARS = " \t\r\n`'\"。.,，!！?？:：;；()（）[]【】"


def _build_token_variants(token: str) -> list[str]:
    base = (token or _DEFAULT_TOKEN).strip() or _DEFAULT_TOKEN
    variants = {base.upper()}
    # Common LLM drift variants for <NOREPLY>
    if base.upper() in {"<NOREPLY>", "<NO_REPLY>", "<NO-REPLY>"}:
        variants.update({"<NOREPLY>", "<NO_REPLY>", "<NO-REPLY>"})
    return sorted(variants, key=len, reverse=True)


def should_suppress_reply(
    text: str | None,
    *,
    token: str = _DEFAULT_TOKEN,
    mode: str = "contains",
) -> bool:
    """Return True when LLM output signals silence via <NOREPLY> (or configured token)."""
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
        return stripped in variants or fenced in variants

    # Default "contains": match any variant anywhere in text (case-insensitive)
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

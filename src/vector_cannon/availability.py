"""Operator-controlled pause policy. Never infer clearance from a missing key."""
import os
import re

from .outcome.model import ControlError

_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_ALIASES = {"gemini": "google", "alphabet": "google", "claude": "anthropic",
            "codex": "openai", "chatgpt": "openai"}


class ProviderPaused(ControlError):
    """No request was authorized. This must never trigger an escalation."""


def pause_reason(provider: str, model: str | None = None) -> str | None:
    value = os.environ.get("RTS_PAUSED_PROVIDERS")
    if value is None:
        return None
    ids = value.split(",")
    if len(ids) != len(set(ids)) or not all(_ID.fullmatch(item) for item in ids):
        return "INVALID_PAUSE_POLICY"
    paused = {_ALIASES.get(item, item) for item in ids}
    if "microsoft" in paused:
        paused.add("github")
    dependencies = {provider}
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            return "UPSTREAM_UNKNOWN"
        for part in model.lower().strip().split("/"):
            dependencies.add(part)
            family = part.partition("-")[0]
            if family in {"claude", "gemini", "gpt", "codex"}:
                dependencies.add("openai" if family == "gpt" else family)
    if any(_ALIASES.get(dep, dep) in paused for dep in dependencies):
        return "DEPENDENCY_PAUSED"
    # A gateway model label cannot establish which upstream will handle the call.
    if provider not in {"openai", "gemini"} and paused & {"openai", "anthropic", "google"}:
        return "UPSTREAM_UNKNOWN"
    return None


def require_available(provider: str, model: str | None = None) -> None:
    reason = pause_reason(provider, model)
    if reason:
        raise ProviderPaused("PROVIDER_PAUSED:" + reason)

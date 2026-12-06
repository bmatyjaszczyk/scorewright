"""Typed LLM failures. `retryable` tells the caller whether trying again can help; `fatal`
tells a batch to stop instead of failing every remaining item the same way."""

from __future__ import annotations


class LLMError(RuntimeError):
    retryable = False
    fatal = False


class NotInstalledError(LLMError):
    fatal = True


class AuthError(LLMError):
    fatal = True


class ModelUnavailableError(LLMError):
    fatal = True


class UsageLimitError(LLMError):
    """The subscription or account quota is used up: nothing will work until it resets."""

    fatal = True


class RateLimitedError(LLMError):
    retryable = True


class OverloadedError(LLMError):
    retryable = True


class LLMTimeoutError(LLMError):
    retryable = True


class RequestRejectedError(LLMError):
    """The request itself is wrong (too long, bad schema). Retrying sends the same request."""


class BadOutputError(LLMError):
    """The model answered, but not in the agreed shape."""

    retryable = True


class BudgetExceededError(LLMError):
    """This run spent what it was allowed to spend."""

    fatal = True


def classify_failure(message: str, status: int | None) -> LLMError:
    """Map a failed call (error text and HTTP status, if any) to a typed error. Order
    matters: a quota message can arrive wrapped in a rate-limit error, and must win."""
    msg = (message or "").strip()[:500]
    low = msg.lower()
    if status in (401, 403) or any(
        s in low for s in ("not logged in", "authentication", "invalid api key", "oauth")
    ):
        return AuthError(msg or "authentication failed")
    if status == 404 or "issue with the selected model" in low:
        return ModelUnavailableError(msg or "model unavailable")
    if "usage limit" in low or "limit reached" in low:
        return UsageLimitError(msg)
    if status == 429 or "rate limit" in low:
        return RateLimitedError(msg or "rate limited")
    if status == 413 or "prompt is too long" in low:
        return RequestRejectedError(msg or "request too large")
    if status in (500, 502, 503, 504, 529) or "overloaded" in low:
        return OverloadedError(msg or f"API error {status}")
    if "timed out" in low or "timeout" in low:
        return LLMTimeoutError(msg)
    if status == 400:
        return RequestRejectedError(msg or "request rejected")
    return BadOutputError(msg or f"unrecognised failure (status {status})")

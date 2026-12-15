from __future__ import annotations

import math

from dataclasses import dataclass
from typing import Any, cast

from server.configurations.settings import AgentExecutionSettings


###############################################################################
@dataclass(frozen=True)
class LLMTransportPolicy:
    """Canonical transport and retry policy shared by every LLM adapter."""

    request_timeout_seconds: float = 30.0
    catalog_timeout_seconds: float = 5.0
    structured_timeout_seconds: float = 90.0
    max_attempts: int = 2
    retry_backoff_base_seconds: float = 0.25
    retry_backoff_max_seconds: float = 2.0
    retry_after_max_seconds: float = 20.0
    # A rate-limited provider usually throttles for longer than its Retry-After
    # hint; its retries back off 2, 4, 8, 16, 16 s (about 46 s) before giving up.
    rate_limit_max_attempts: int = 6
    rate_limit_backoff_base_seconds: float = 2.0
    rate_limit_backoff_max_seconds: float = 16.0
    proxy: str | None = None
    trust_env: bool = False

    # -------------------------------------------------------------------------
    def __post_init__(self) -> None:
        for name in (
            "request_timeout_seconds",
            "catalog_timeout_seconds",
            "structured_timeout_seconds",
        ):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if self.max_attempts < 1 or self.rate_limit_max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        proxy = cast(object, self.proxy)
        if proxy is not None and not isinstance(proxy, str):
            raise ValueError("proxy must be a string when configured")
        if isinstance(proxy, str) and not proxy.strip():
            raise ValueError("proxy must be a non-empty string when configured")
        for name in (
            "retry_backoff_base_seconds",
            "retry_backoff_max_seconds",
            "retry_after_max_seconds",
            "rate_limit_backoff_base_seconds",
            "rate_limit_backoff_max_seconds",
        ):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")

    # -------------------------------------------------------------------------
    @classmethod
    def from_execution_settings(
        cls, settings: AgentExecutionSettings
    ) -> "LLMTransportPolicy":
        """Build one policy from the native execution settings."""

        return cls(
            request_timeout_seconds=settings.native_model_call_seconds,
            max_attempts=settings.model_max_attempts,
            retry_backoff_base_seconds=settings.retry_backoff_base_seconds,
            retry_backoff_max_seconds=settings.retry_backoff_max_seconds,
        )

    # -------------------------------------------------------------------------
    def httpx_options(self, stage: str) -> dict[str, Any]:
        options: dict[str, Any] = {
            "timeout": self.timeout_for(stage),
            "trust_env": self.trust_env,
        }
        if self.proxy:
            options["proxy"] = self.proxy
        return options

    # -------------------------------------------------------------------------
    def client_args(self) -> dict[str, Any]:
        options: dict[str, Any] = {"trust_env": self.trust_env}
        if self.proxy:
            options["proxy"] = self.proxy
        return options

    # -------------------------------------------------------------------------
    def timeout_for(self, stage: str) -> float:
        if stage == "catalog":
            return self.catalog_timeout_seconds
        if stage == "structured_output":
            return self.structured_timeout_seconds
        return self.request_timeout_seconds

    # -------------------------------------------------------------------------
    def attempts_for(self, *, rate_limited: bool) -> int:
        """Attempts allowed for a failing call; rate limits get the longer schedule."""

        if rate_limited:
            return max(self.max_attempts, self.rate_limit_max_attempts)
        return self.max_attempts

    # -------------------------------------------------------------------------
    def retry_delay(
        self,
        attempt: int,
        retry_after_seconds: float | None = None,
        *,
        rate_limited: bool = False,
    ) -> float:
        """Return the delay before the next attempt.

        Bounded exponential backoff (the slower rate-limit schedule for a
        rate-limited call), raised to the provider's Retry-After hint (itself
        capped by ``retry_after_max_seconds``) when one was supplied.
        """

        exponent = max(0, int(attempt) - 1)
        base, ceiling = (
            (self.rate_limit_backoff_base_seconds, self.rate_limit_backoff_max_seconds)
            if rate_limited
            else (self.retry_backoff_base_seconds, self.retry_backoff_max_seconds)
        )
        backoff = min(ceiling, base * (2**exponent))
        if retry_after_seconds is None:
            return backoff
        return max(backoff, min(retry_after_seconds, self.retry_after_max_seconds))


###############################################################################
def close_sync_client(client: object) -> None:
    close = getattr(client, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:
        return

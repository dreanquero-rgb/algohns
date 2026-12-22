"""Centralised configuration.

All runtime configuration is read from environment variables (optionally loaded
from a local ``.env`` file). Nothing secret is ever hard-coded. The settings
object is cached so every module shares the same instance.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

# ---------------------------------------------------------------------------
# Optional .env loading (python-dotenv is a light, optional dependency).
# ---------------------------------------------------------------------------
try:  # pragma: no cover - trivial import guard
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # noqa: BLE001
    pass


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "algohns" / "data"
CACHE_DIR = DATA_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)


#: Login code used when ALGO_APP_PASSCODE is not set. It is in a public repo, so
#: it protects nothing: set your own on any real deployment.
DEFAULT_PASSCODE = "0407"


def _env_bool(key: str, default: bool = False) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """Immutable settings snapshot for the whole platform."""

    # --- Alpaca (Module 2) ---------------------------------------------------
    alpaca_api_key: str = field(default_factory=lambda: os.getenv("ALPACA_API_KEY", ""))
    alpaca_secret_key: str = field(default_factory=lambda: os.getenv("ALPACA_SECRET_KEY", ""))
    # Portfolio Management uses a SEPARATE Alpaca account/keys when these are set,
    # so the macro portfolio and the HFT engine trade different paper accounts.
    # If unset, PM falls back to the main keys above (single-account behaviour).
    alpaca_pm_api_key: str = field(default_factory=lambda: os.getenv("ALPACA_PM_API_KEY", ""))
    alpaca_pm_secret_key: str = field(default_factory=lambda: os.getenv("ALPACA_PM_SECRET_KEY", ""))
    # HARD RULE inherited from Algohns V11: paper trading only.
    alpaca_paper: bool = field(default_factory=lambda: _env_bool("ALPACA_PAPER", True))
    alpaca_base_url: str = field(
        default_factory=lambda: os.getenv(
            "ALPACA_BASE_URL", "https://paper-api.alpaca.markets"
        )
    )

    # --- Interactive Brokers market data (read-only, optional) ---------------
    # Address of an IB Gateway / TWS the user runs. Empty = Yahoo Finance only.
    ibkr_host: str = field(default_factory=lambda: os.getenv("IBKR_HOST", "").strip())
    ibkr_port: int = field(
        default_factory=lambda: int(os.getenv("IBKR_PORT", "4002") or 4002)
    )
    ibkr_client_id: int = field(
        default_factory=lambda: int(os.getenv("IBKR_CLIENT_ID", "77") or 77)
    )

    # --- Access gate ----------------------------------------------------------
    app_passcode: str = field(
        default_factory=lambda: os.getenv("ALGO_APP_PASSCODE", "").strip()
    )

    # --- Async worker (Module 2) --------------------------------------------
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    celery_broker_url: str = field(
        default_factory=lambda: os.getenv("CELERY_BROKER_URL", "")
    )
    celery_result_backend: str = field(
        default_factory=lambda: os.getenv("CELERY_RESULT_BACKEND", "")
    )

    # --- Automated trading (Module 2 worker) --------------------------------
    # OFF by default: bringing the stack up must never place an order on its
    # own. Set ALGO_AUTO_REBALANCE=true to let the background worker trade the
    # paper account on the schedule below. Real-money execution stays locked
    # regardless (the engine refuses a non-paper client).
    auto_rebalance: bool = field(
        default_factory=lambda: _env_bool("ALGO_AUTO_REBALANCE", False)
    )
    # Cron for the scheduled rebalance (UTC). Default: 14:35 UTC on weekdays,
    # a few minutes after the US cash open (09:30 ET). The task also checks the
    # live market clock, so a wrong-time or holiday firing is a no-op.
    rebalance_cron: str = field(
        default_factory=lambda: os.getenv("ALGO_REBALANCE_CRON", "35 14 * * 1-5")
    )
    # How often the worker reads the account for the monitoring log (seconds).
    sync_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("ALGO_SYNC_INTERVAL", "300") or 300)
    )
    # The strategy the worker rebalances toward. Either a named preset
    # (ALGO_STRATEGY, see workers/strategy.py) or an explicit JSON allocation
    # in ALGO_TARGET_WEIGHTS, e.g. {"SPY": 0.6, "AGG": 0.4}. The JSON wins.
    strategy_preset: str = field(
        default_factory=lambda: os.getenv("ALGO_STRATEGY", "balanced")
    )
    target_weights_json: str = field(
        default_factory=lambda: os.getenv("ALGO_TARGET_WEIGHTS", "")
    )

    # --- Live code editor (Strategy Lab / Backtest) -------------------------
    # OFF by default. When off the in-app code cells are still editable but the
    # "Run" button is disabled — the safe posture for a PUBLIC deployment, where
    # executing visitor-supplied Python would be a remote-code-execution hole.
    # Set ALGO_ALLOW_CODE_EXEC=true when running the app locally / in Docker on
    # your own machine, where running your own edited strategy code is the point.
    allow_code_exec: bool = field(
        default_factory=lambda: _env_bool("ALGO_ALLOW_CODE_EXEC", False)
    )

    # --- SEC EDGAR (Modules 4 & 5) ------------------------------------------
    # The SEC requires a descriptive User-Agent with a contact email.
    sec_user_agent: str = field(
        default_factory=lambda: os.getenv(
            "SEC_USER_AGENT", "Algohns Research contact@example.com"
        )
    )

    # --- Tax defaults (Module 1) --------------------------------------------
    default_tax_residence: str = field(
        default_factory=lambda: os.getenv("DEFAULT_TAX_RESIDENCE", "IT")
    )

    # --- Paths ---------------------------------------------------------------
    data_dir: Path = DATA_DIR
    cache_dir: Path = CACHE_DIR

    # ------------------------------------------------------------------ helpers
    @property
    def uses_default_passcode(self) -> bool:
        """True when the login code is the one printed in the public repo."""
        return self.app_passcode in ("", DEFAULT_PASSCODE)

    @property
    def ibkr_configured(self) -> bool:
        """IBKR quotes are personal data licensed to the account holder, so they
        stay off while anyone could log in with the public default code."""
        return bool(self.ibkr_host) and not self.uses_default_passcode

    @property
    def ibkr_blocked_reason(self) -> str:
        """Why a configured gateway is not used ("" when nothing blocks it)."""
        if self.ibkr_host and self.uses_default_passcode:
            return "set your own ALGO_APP_PASSCODE first"
        return ""

    @property
    def alpaca_configured(self) -> bool:
        return bool(self.alpaca_api_key and self.alpaca_secret_key)

    def pm_alpaca_keys(self) -> tuple[str, str]:
        """(api_key, secret) for Portfolio Management: its own keys if set,
        else a fallback to the main account."""
        return (
            self.alpaca_pm_api_key or self.alpaca_api_key,
            self.alpaca_pm_secret_key or self.alpaca_secret_key,
        )

    @property
    def alpaca_pm_configured(self) -> bool:
        key, secret = self.pm_alpaca_keys()
        return bool(key and secret)

    @property
    def alpaca_pm_dedicated(self) -> bool:
        """True when Portfolio Management has its OWN keys (not the fallback)."""
        return bool(self.alpaca_pm_api_key and self.alpaca_pm_secret_key)

    @property
    def celery_broker(self) -> str:
        return self.celery_broker_url or self.redis_url

    @property
    def celery_backend(self) -> str:
        return self.celery_result_backend or self.redis_url

    def masked(self) -> dict[str, str]:
        """Return a safe-to-display view (secrets masked)."""

        def mask(v: str) -> str:
            if not v:
                return "—"
            return v[:4] + "…" + v[-2:] if len(v) > 6 else "•••"

        return {
            "ALPACA_API_KEY": mask(self.alpaca_api_key),
            "ALPACA_SECRET_KEY": mask(self.alpaca_secret_key),
            "ALPACA_PM_API_KEY": mask(self.alpaca_pm_api_key),
            "ALPACA_PM_SECRET_KEY": mask(self.alpaca_pm_secret_key),
            "ALPACA_PAPER": str(self.alpaca_paper),
            "ALPACA_BASE_URL": self.alpaca_base_url,
            "IBKR_HOST": self.ibkr_host or "—",
            "IBKR_PORT": str(self.ibkr_port),
            "ALGO_APP_PASSCODE": ("default (public!)" if self.uses_default_passcode
                                  else "•••"),
            "REDIS_URL": self.redis_url,
            "ALGO_AUTO_REBALANCE": str(self.auto_rebalance),
            "ALGO_STRATEGY": self.strategy_preset,
            "ALGO_REBALANCE_CRON": self.rebalance_cron,
            "ALGO_ALLOW_CODE_EXEC": str(self.allow_code_exec),
            "SEC_USER_AGENT": self.sec_user_agent,
            "DEFAULT_TAX_RESIDENCE": self.default_tax_residence,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the shared, cached settings instance."""
    return Settings()

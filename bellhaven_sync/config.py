"""Runtime settings. Secrets come from the environment (or a local .env file), never from code."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOST = "https://analyst-assessment-production.up.railway.app"
PROJECT_ROOT = Path(__file__).resolve().parents[1]

try:  # python-dotenv is optional at runtime; .env is just a convenience for local runs
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")  # explicit path: works from any working directory
except ImportError:  # pragma: no cover
    pass


@dataclass(frozen=True)
class Settings:
    api_token: str
    site_url: str
    api_base: str
    data_dir: Path
    parent_account_name: str
    # Safety valve: if more than this share of the parent's CRM accounts would be
    # flagged "not on website", the scrape is probably broken, so the run aborts.
    max_not_on_website_ratio: float = 0.30

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    def crm_browser_url(self, account_id: str = "") -> str:
        """Link to the read-only CRM browser (the sandbox puts the token in the path)."""
        base = f"{self.site_url}/crm/{self.api_token}/accounts"
        return f"{base}/{account_id}" if account_id else base


def load_settings(require_token: bool = True) -> Settings:
    token = os.getenv("CRM_API_TOKEN", "").strip()
    if require_token and not token:
        raise SystemExit(
            "CRM_API_TOKEN is not set. Copy .env.example to .env and paste your token there."
        )
    site = os.getenv("BELLHAVEN_SITE_URL", DEFAULT_HOST).rstrip("/")
    api = os.getenv("CRM_API_BASE", f"{DEFAULT_HOST}/api/v1").rstrip("/")
    # Anchored to the project root so the CLI and the app always share one state.db,
    # whatever directory they are started from.
    data_dir = Path(os.getenv("SYNC_DATA_DIR") or PROJECT_ROOT / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "logs").mkdir(parents=True, exist_ok=True)
    return Settings(
        api_token=token,
        site_url=site,
        api_base=api,
        data_dir=data_dir,
        parent_account_name=os.getenv("PARENT_ACCOUNT_NAME", "Bellhaven Senior Living"),
    )

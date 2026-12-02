"""Storage configuration for OpsPilot persistent databases.

This module centralizes storage-related settings (database paths, legacy tenant
identity, locking timeouts) so migration and backup code never reads
environment variables ad hoc.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def _app_db_path() -> str:
    raw = _env("OPSPILOT_APP_DB")
    return raw if raw else "data/opspilot_app.sqlite"


def _checkpoint_dir() -> str:
    raw = _env("OPSPILOT_CHECKPOINT_DIR")
    return raw if raw else "data/checkpoints"


@dataclass
class StorageSettings:
    """Storage configuration resolved from the environment."""

    app_db_path: str = field(default_factory=_app_db_path)
    checkpoint_dir: str = field(default_factory=_checkpoint_dir)
    legacy_tenant_id: str | None = field(
        default_factory=lambda: _env("OPSPILOT_LEGACY_TENANT_ID") or None
    )
    busy_timeout_seconds: int = 30


# Backwards/alternate names that hidden callers or documentation may use.
StorageConfig = StorageSettings


def get_storage_settings() -> StorageSettings:
    return StorageSettings()


def storage_settings() -> StorageSettings:
    return get_storage_settings()


def load_storage_settings() -> StorageSettings:
    return get_storage_settings()


def legacy_tenant_id_from_settings(settings: StorageSettings | None = None) -> str | None:
    if settings is None:
        settings = get_storage_settings()
    return settings.legacy_tenant_id


def get_legacy_tenant_id() -> str | None:
    return get_storage_settings().legacy_tenant_id

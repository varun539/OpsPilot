"""Shared constants for migration triggers and conflict detection.

This module is separated to avoid circular imports between migrations and
persistence modules.
"""

# Canonical trigger messages from the v1 tenant-ownership migration. They are
# matched exactly: SQLite reports every RAISE(ABORT, ...) from a trigger as the
# same extended constraint code, so the message is the only reliable
# discriminator. Trigger SQL itself must never be changed to support this.
CONFLICT_PRIMARY_KEY_MESSAGE = "conflict: primary key already exists"
CONFLICT_UNIQUE_MESSAGE = "conflict: unique value already exists"

# Migration metadata
MIGRATION_VERSION = 3
MIGRATION_NAME = "tenant_ownership_v1"
SENTRY_WEBHOOK_RECEIPTS_MIGRATION_NAME = "sentry_webhook_receipts_v3"
SENTRY_WEBHOOK_RECEIPTS_MIGRATION_VERSION = 3
SCHEMA_MIGRATIONS_TABLE = "schema_migrations"
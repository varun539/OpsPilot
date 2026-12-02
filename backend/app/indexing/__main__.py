"""Operator CLI: index the knowledge base into the persistent ChromaDB collection.

Indexing is tenant-owned, so the operator must name both the migrated
application database and the provisioned tenant explicitly. There is no default
database path and no default tenant: ownership is verified before anything is
written, and the same tenant is injected into every record.

Examples::

    python -m backend.app.indexing --db-path data/opspilot_app.sqlite --tenant-id acme
    python -m backend.app.indexing --db-path data/opspilot_app.sqlite --tenant-id acme --dry-run
    python -m backend.app.indexing --db-path /data/app.sqlite --tenant-id acme \
        --knowledge-base /knowledge --local-files-only
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .indexer import index_knowledge_base
from .tenant_preflight import verify_indexing_target


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.app.indexing",
        description=(
            "Index knowledge-base Markdown into the persistent ChromaDB "
            "collection for one explicitly selected, provisioned tenant. "
            "Idempotent: repeated runs upsert the same namespaced chunk IDs."
        ),
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        required=True,
        help="explicit path to the migrated application SQLite database",
    )
    parser.add_argument(
        "--tenant-id",
        required=True,
        help="provisioned tenant that owns every record written by this run",
    )
    parser.add_argument(
        "--knowledge-base",
        type=Path,
        default=None,
        help="knowledge-base directory (default: data/knowledge_base)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="parse, clean and chunk only; do not embed or write",
    )
    parser.add_argument(
        "--local-files-only",
        action="store_true",
        help="never download model or tokenizer files",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        tenant_id = verify_indexing_target(db_path=args.db_path, tenant_id=args.tenant_id)
        result = index_knowledge_base(
            tenant_id=tenant_id,
            directory=args.knowledge_base,
            dry_run=args.dry_run,
            local_files_only=args.local_files_only,
        )
    except Exception as exc:
        message = str(exc).strip() or type(exc).__name__
        print(f"indexing failed: {message[:500]}", file=sys.stderr)
        return 1
    print(json.dumps(result.summary(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

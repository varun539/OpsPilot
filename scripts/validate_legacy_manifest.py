#!/usr/bin/env python
"""Legacy Knowledge Ownership Manifest Validator.

Standalone validator for the ownership manifest. Can be called independently
or used as a library by Stage 4D indexing tooling.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.prepare_legacy_manifest import (  # noqa: E402
    get_reindex_eligibility,
    print_eligibility,
    print_validation_result,
    validate_manifest,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate Legacy Knowledge Ownership Manifest",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--manifest", type=Path, required=True, help="Manifest file path")
    parser.add_argument("--kb-root", type=Path, default=REPO_ROOT / "data" / "knowledge_base")
    parser.add_argument(
        "--db-path", type=Path, help="SQLite database path for tenant registry validation"
    )
    parser.add_argument(
        "--eligibility",
        action="store_true",
        help="Output reindex eligibility instead of full validation",
    )
    parser.add_argument("--output-json", type=Path, help="Write result as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.eligibility:
            eligibility = get_reindex_eligibility(args.manifest, args.kb_root, args.db_path)
            print_eligibility(eligibility)
            if args.output_json:
                with open(args.output_json, "w", encoding="utf-8") as f:
                    json.dump([asdict(e) for e in eligibility], f, indent=2, default=str)
            return 0 if any(e.eligible for e in eligibility) else 1
        else:
            result = validate_manifest(args.manifest, args.kb_root, args.db_path)
            print_validation_result(result)
            if args.output_json:
                with open(args.output_json, "w", encoding="utf-8") as f:
                    # Convert validation result to dict
                    from scripts.prepare_legacy_manifest import asdict

                    json.dump(asdict(result), f, indent=2, default=str)
            return 0 if result.valid else 1

    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

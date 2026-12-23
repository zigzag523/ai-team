"""Read-only CLI for the model catalog and quota state.

Examples:
    python -m ai_team.model_cli
    python -m ai_team.model_cli --state-home /path/to/state --json catalog.json
    python -m ai_team.model_cli --diagnostics

The command never invokes a model, never writes credentials and never changes
the catalog.  It is safe for Telegram/diagnostic use.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ai_team.model_catalog import ModelCatalog
from ai_team.model_report import render_catalog_summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai_team.model_cli",
        description="Show the AI TEAM model catalog / quota state (read-only).",
    )
    parser.add_argument(
        "--state-home",
        type=Path,
        default=None,
        help="State home (default: $XDG_STATE_HOME or ~/.local/state).",
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=None,
        help="Write the catalog export to this JSON path.",
    )
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help="Print the detailed diagnostic report instead of the summary.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=4096,
        help="Maximum text length for the summary/report.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    catalog = ModelCatalog(state_home=args.state_home)
    try:
        if args.json is not None:
            catalog.export_json(args.json)
        if args.diagnostics:
            text = catalog.render_diagnostics()
            if len(text) > args.limit:
                text = text[: max(0, args.limit - 20)] + "\n…"
            print(text)
        else:
            print(render_catalog_summary(catalog, limit=max(1, args.limit)))
        if args.json is not None:
            print(f"JSON export: {args.json}")
    finally:
        catalog.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
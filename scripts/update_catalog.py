#!/usr/bin/env python3
"""Update the Nipoppy pipeline catalog JSON files from pipeline-store-mirror.

Fetches ``index.json`` from ``nipoppy/pipeline-store-mirror``, selects records
in the curated Nipoppy Zenodo community (``in_nipoppy_community: true``), and
adds missing pipelines or versions to ``bidsification/bidsification.json`` and
``processing/processing.json`` while keeping all existing entries.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MIRROR_REPO = "nipoppy/pipeline-store-mirror"
MIRROR_BRANCH = "main"
DEFAULT_INDEX_URL = (
    f"https://raw.githubusercontent.com/{MIRROR_REPO}/{MIRROR_BRANCH}/index.json"
)
REQUEST_TIMEOUT_SECONDS = 30
MAX_RETRIES = 4
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
USER_AGENT = (
    "nipoppy-pipeline-catalog-updater/1.0 "
    "(+https://github.com/nipoppy/pipeline-catalog)"
)

CATALOG_FILES: dict[str, Path] = {
    "bidsification": Path("bidsification/bidsification.json"),
    "processing": Path("processing/processing.json"),
}

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MirroredPipeline:
    """Pipeline metadata extracted from a pipeline-store-mirror index entry."""

    pipeline_type: str
    name: str
    version: str
    concept_id: str
    record_id: str
    record_url: str
    mirror_url: str


@dataclass(frozen=True)
class CatalogAddition:
    """Record of a pipeline or version added to a catalog file."""

    pipeline_type: str
    catalog_path: Path
    name: str
    version: str
    is_new_pipeline: bool
    record_id: str
    record_url: str
    mirror_url: str


def version_sort_key(version: str) -> tuple[tuple[tuple[int, Any], ...], str]:
    """Return a deterministic natural sort key for a version string."""
    tokens = re.findall(r"\d+|[^\d]+", version)
    parsed: list[tuple[int, Any]] = []
    for token in tokens:
        if token.isdigit():
            parsed.append((0, int(token)))
        else:
            parsed.append((1, token.lower()))
    return (tuple(parsed), version)


def _compute_retry_delay(attempt: int, retry_after: str | None) -> float:
    """Compute retry delay in seconds from Retry-After or exponential backoff."""
    if retry_after is not None:
        try:
            parsed = float(retry_after)
            if parsed > 0:
                return min(parsed, 60.0)
        except ValueError:
            pass
    return float(min(2**attempt, 30))


def fetch_index(
    index_url: str = DEFAULT_INDEX_URL,
    *,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
    max_retries: int = MAX_RETRIES,
) -> dict[str, Any]:
    """Fetch pipeline-store-mirror index.json with retry on transient errors."""
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }

    for attempt in range(1, max_retries + 1):
        request = urllib.request.Request(index_url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise RuntimeError("Unexpected index.json format: root is not an object")
            return payload
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRYABLE_STATUS_CODES or attempt == max_retries:
                raise RuntimeError(
                    f"Failed to fetch index.json with HTTP {exc.code} from {index_url}"
                ) from exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            delay = _compute_retry_delay(attempt, retry_after)
            logger.warning(
                "HTTP %s fetching %s (attempt %d/%d); retrying in %.1fs.",
                exc.code,
                index_url,
                attempt,
                max_retries,
                delay,
            )
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == max_retries:
                raise RuntimeError(
                    f"Network error fetching {index_url}: {exc}"
                ) from exc
            delay = _compute_retry_delay(attempt, None)
            logger.warning(
                "Network error fetching %s (attempt %d/%d): %s; retrying in %.1fs.",
                index_url,
                attempt,
                max_retries,
                exc,
                delay,
            )
            time.sleep(delay)

    raise RuntimeError(f"Exhausted retries fetching {index_url}")


def load_index(
    *,
    index_url: str = DEFAULT_INDEX_URL,
    index_file: Path | None = None,
) -> dict[str, Any]:
    """Load mirror index.json from a local file or remote URL."""
    if index_file is not None:
        payload = json.loads(index_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise RuntimeError(f"Unexpected index.json format in {index_file}")
        return payload
    return fetch_index(index_url)


def parse_index_entry(
    entry: dict[str, Any],
    *,
    allowed_types: set[str] | None = None,
    mirror_repo: str = MIRROR_REPO,
    mirror_branch: str = MIRROR_BRANCH,
) -> MirroredPipeline | None:
    """Parse one concept entry from pipeline-store-mirror index.json."""
    if allowed_types is None:
        allowed_types = set(CATALOG_FILES)

    concept_id = str(entry.get("concept_id") or "").strip()
    record_id = str(entry.get("latest_record_id") or "").strip()

    if entry.get("in_nipoppy_community") is not True:
        return None

    # Skip concepts whose mirrored records were all removed from Zenodo
    if "record_ids" in entry and not entry["record_ids"]:
        logger.info(
            "Skipping concept %s (%s): no live Zenodo records remain.",
            concept_id or "<unknown>",
            record_id or "<unknown>",
        )
        return None

    raw_type = entry.get("pipeline_type")
    raw_name = entry.get("pipeline_name")
    raw_version = entry.get("pipeline_version")

    pipeline_type = str(raw_type).strip().lower() if raw_type else ""
    pipeline_name = str(raw_name).strip() if raw_name else ""
    pipeline_version = str(raw_version).strip() if raw_version else ""

    if not pipeline_type or not pipeline_name or not pipeline_version:
        logger.warning(
            "Skipping concept %s (record %s): missing pipeline metadata fields.",
            concept_id or "<unknown>",
            record_id or "<unknown>",
        )
        return None

    if pipeline_type not in allowed_types:
        logger.info(
            "Skipping concept %s (%s %s): pipeline_type '%s' is not tracked.",
            concept_id or "<unknown>",
            pipeline_name,
            pipeline_version,
            pipeline_type,
        )
        return None

    record_url = f"https://zenodo.org/records/{record_id}" if record_id else ""
    mirror_path = str(entry.get("path") or "").strip().lstrip("/")
    mirror_url = (
        f"https://github.com/{mirror_repo}/tree/{mirror_branch}/{mirror_path}"
        if mirror_path
        else ""
    )

    return MirroredPipeline(
        pipeline_type=pipeline_type,
        name=pipeline_name,
        version=pipeline_version,
        concept_id=concept_id,
        record_id=record_id,
        record_url=record_url,
        mirror_url=mirror_url,
    )


def extract_pipelines(
    index_payload: dict[str, Any],
    *,
    allowed_types: set[str] | None = None,
) -> list[MirroredPipeline]:
    """Extract tracked Nipoppy-community pipelines from an index.json payload."""
    concepts = index_payload.get("concepts")
    if not isinstance(concepts, list):
        raise RuntimeError("Unexpected index.json format: 'concepts' is not a list")

    logger.info(
        "Loaded %d concept(s) from pipeline-store-mirror index (schema %s, generated %s).",
        len(concepts),
        index_payload.get("schema_version", "unknown"),
        index_payload.get("generated_at", "unknown"),
    )

    pipelines: list[MirroredPipeline] = []
    for entry in concepts:
        if not isinstance(entry, dict):
            continue
        parsed = parse_index_entry(entry, allowed_types=allowed_types)
        if parsed is not None:
            pipelines.append(parsed)
    return pipelines


def merge_catalog(
    existing_entries: list[dict[str, Any]],
    mirrored_pipelines: list[MirroredPipeline],
    *,
    pipeline_type: str,
    catalog_path: Path,
) -> tuple[list[dict[str, Any]], list[CatalogAddition]]:
    """Add missing pipelines and versions to existing catalog entries."""
    by_lower_name: dict[str, dict[str, Any]] = {}
    for entry in existing_entries:
        name = str(entry["name"])
        versions = [str(v) for v in entry.get("versions", [])]
        key = name.lower()
        if key in by_lower_name:
            existing_versions = set(by_lower_name[key]["versions"])
            for version in versions:
                if version not in existing_versions:
                    by_lower_name[key]["versions"].append(version)
                    existing_versions.add(version)
        else:
            by_lower_name[key] = {
                "name": name,
                "versions": list(dict.fromkeys(versions)),
            }

    initially_existing = set(by_lower_name)
    additions: list[CatalogAddition] = []
    seen_incoming: set[tuple[str, str]] = set()
    sorted_incoming = sorted(
        mirrored_pipelines,
        key=lambda item: (item.name.lower(), version_sort_key(item.version), item.record_id),
    )

    for pipeline in sorted_incoming:
        if pipeline.pipeline_type != pipeline_type:
            continue
        key = pipeline.name.lower()
        incoming_key = (key, pipeline.version)
        if incoming_key in seen_incoming:
            continue
        seen_incoming.add(incoming_key)

        if key not in by_lower_name:
            by_lower_name[key] = {
                "name": pipeline.name,
                "versions": [pipeline.version],
            }
            additions.append(
                CatalogAddition(
                    pipeline_type=pipeline_type,
                    catalog_path=catalog_path,
                    name=pipeline.name,
                    version=pipeline.version,
                    is_new_pipeline=True,
                    record_id=pipeline.record_id,
                    record_url=pipeline.record_url,
                    mirror_url=pipeline.mirror_url,
                )
            )
        elif pipeline.version not in by_lower_name[key]["versions"]:
            canonical_name = by_lower_name[key]["name"]
            by_lower_name[key]["versions"].append(pipeline.version)
            additions.append(
                CatalogAddition(
                    pipeline_type=pipeline_type,
                    catalog_path=catalog_path,
                    name=canonical_name,
                    version=pipeline.version,
                    is_new_pipeline=key not in initially_existing,
                    record_id=pipeline.record_id,
                    record_url=pipeline.record_url,
                    mirror_url=pipeline.mirror_url,
                )
            )

    merged: list[dict[str, Any]] = []
    for key in sorted(by_lower_name, key=lambda k: (k, by_lower_name[k]["name"])):
        entry = by_lower_name[key]
        merged.append(
            {
                "name": entry["name"],
                "versions": sorted(entry["versions"], key=version_sort_key),
            }
        )

    return merged, additions


def format_catalog_json(entries: list[dict[str, Any]]) -> str:
    """Format catalog JSON to match pre-commit pretty-format-json (--indent 4)."""
    return json.dumps(entries, indent=4, sort_keys=True) + "\n"


def format_summary_markdown(
    additions: list[CatalogAddition],
    *,
    generated_at: str | None = None,
) -> str:
    """Render a Markdown summary suitable for a Pull Request description."""
    index_blob_url = f"https://github.com/{MIRROR_REPO}/blob/{MIRROR_BRANCH}/index.json"
    if not additions:
        return (
            "No new Nipoppy-community pipelines or versions found in "
            f"[`{MIRROR_REPO}/index.json`]({index_blob_url}).\n"
        )

    header = (
        "Automated catalog update from "
        f"[`{MIRROR_REPO}/index.json`]({index_blob_url})"
    )
    if generated_at:
        header += f" (generated `{generated_at}`)"
    header += "."

    lines = [
        header,
        "",
        "### Added entries",
        "",
    ]

    grouped: dict[Path, list[CatalogAddition]] = {}
    for addition in additions:
        grouped.setdefault(addition.catalog_path, []).append(addition)

    for catalog_path in sorted(grouped):
        lines.append(f"#### `{catalog_path.as_posix()}`")
        lines.append("")
        lines.append("| Pipeline | Version | Change | Zenodo Record | Mirror |")
        lines.append("| --- | --- | --- | --- | --- |")
        for item in sorted(
            grouped[catalog_path],
            key=lambda a: (a.name.lower(), version_sort_key(a.version)),
        ):
            change = "New pipeline" if item.is_new_pipeline else "New version"
            if item.record_url and item.record_id:
                record_link = f"[zenodo.{item.record_id}]({item.record_url})"
            elif item.record_url:
                record_link = item.record_url
            else:
                record_link = "-"
            mirror_link = f"[files]({item.mirror_url})" if item.mirror_url else "-"
            lines.append(
                f"| `{item.name}` | `{item.version}` | {change} | {record_link} | {mirror_link} |"
            )
        lines.append("")

    return "\n".join(lines)


def update_catalogs(
    catalog_root: Path,
    *,
    index_url: str = DEFAULT_INDEX_URL,
    index_file: Path | None = None,
    dry_run: bool = False,
) -> tuple[list[CatalogAddition], str | None]:
    """Load mirror index.json and update catalog JSON files."""
    index_payload = load_index(index_url=index_url, index_file=index_file)
    generated_at = (
        str(index_payload["generated_at"])
        if index_payload.get("generated_at")
        else None
    )
    pipelines = extract_pipelines(index_payload, allowed_types=set(CATALOG_FILES))

    all_additions: list[CatalogAddition] = []

    for pipeline_type, rel_path in CATALOG_FILES.items():
        full_path = catalog_root / rel_path
        existing_raw = full_path.read_text(encoding="utf-8")
        existing_entries = json.loads(existing_raw)

        merged_entries, additions = merge_catalog(
            existing_entries,
            pipelines,
            pipeline_type=pipeline_type,
            catalog_path=rel_path,
        )
        all_additions.extend(additions)

        if not additions:
            logger.info("No changes for %s.", rel_path.as_posix())
            continue

        formatted = format_catalog_json(merged_entries)
        if dry_run:
            logger.info(
                "[dry-run] Would add %d entry/entries to %s.",
                len(additions),
                rel_path.as_posix(),
            )
        else:
            full_path.write_text(formatted, encoding="utf-8")
            logger.info(
                "Updated %s with %d new entry/entries.",
                rel_path.as_posix(),
                len(additions),
            )

    return all_additions, generated_at


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the command-line argument parser."""
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description=(
            "Update Nipoppy pipeline catalog JSON files from "
            "nipoppy/pipeline-store-mirror index.json."
        )
    )
    parser.add_argument(
        "--index-url",
        default=DEFAULT_INDEX_URL,
        help=f"URL of pipeline-store-mirror index.json (default: {DEFAULT_INDEX_URL}).",
    )
    parser.add_argument(
        "--index-file",
        type=Path,
        default=None,
        help="Optional local path to an index.json file (overrides --index-url).",
    )
    parser.add_argument(
        "--catalog-root",
        type=Path,
        default=default_root,
        help="Path to the repository root containing catalog directories.",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="Optional path to write a Markdown summary of changes.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report planned updates without modifying catalog files.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    additions, generated_at = update_catalogs(
        catalog_root=args.catalog_root,
        index_url=args.index_url,
        index_file=args.index_file,
        dry_run=args.dry_run,
    )

    summary = format_summary_markdown(additions, generated_at=generated_at)
    if args.summary_file is not None:
        args.summary_file.parent.mkdir(parents=True, exist_ok=True)
        args.summary_file.write_text(summary, encoding="utf-8")
        logger.info("Wrote summary to %s.", args.summary_file)

    if args.dry_run:
        print(summary, end="")

    return 0


if __name__ == "__main__":
    sys.exit(main())

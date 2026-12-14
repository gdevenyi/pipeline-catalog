#!/usr/bin/env python3
"""Update the Nipoppy pipeline catalog JSON files from a Zenodo community.

Queries the curated Nipoppy Zenodo community for published pipeline records,
reads pipeline metadata from Zenodo keywords, and adds missing pipelines or
versions to ``bidsification/bidsification.json`` and
``processing/processing.json`` while keeping all existing entries.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ZENODO_API_BASE = "https://zenodo.org/api"
DEFAULT_COMMUNITY = "nipoppy"
DEFAULT_PAGE_SIZE = 25
MAX_PAGES = 500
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
class ZenodoPipeline:
    """Pipeline metadata extracted from a Zenodo record."""

    pipeline_type: str
    name: str
    version: str
    record_id: str
    record_url: str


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


def _fetch_json(
    url: str,
    *,
    token: str | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
    max_retries: int = MAX_RETRIES,
) -> dict[str, Any]:
    """Fetch JSON from a URL with retry and backoff on transient errors."""
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for attempt in range(1, max_retries + 1):
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRYABLE_STATUS_CODES or attempt == max_retries:
                raise RuntimeError(
                    f"Zenodo API request failed with HTTP {exc.code} for {url}"
                ) from exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            delay = _compute_retry_delay(attempt, retry_after)
            logger.warning(
                "Zenodo API returned HTTP %s for %s (attempt %d/%d); "
                "retrying in %.1fs.",
                exc.code,
                url,
                attempt,
                max_retries,
                delay,
            )
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == max_retries:
                raise RuntimeError(
                    f"Zenodo API request failed for {url}: {exc}"
                ) from exc
            delay = _compute_retry_delay(attempt, None)
            logger.warning(
                "Zenodo API network error for %s (attempt %d/%d): %s; "
                "retrying in %.1fs.",
                url,
                attempt,
                max_retries,
                exc,
                delay,
            )
            time.sleep(delay)

    raise RuntimeError(f"Zenodo API request exhausted retries for {url}")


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


def fetch_community_records(
    community: str = DEFAULT_COMMUNITY,
    *,
    api_base: str = ZENODO_API_BASE,
    page_size: int = DEFAULT_PAGE_SIZE,
    token: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch all published records in a Zenodo community across all pages."""
    encoded_community = urllib.parse.quote(community, safe="")
    params = urllib.parse.urlencode({"size": page_size, "page": 1, "sort": "newest"})
    next_url: str | None = (
        f"{api_base.rstrip('/')}/communities/{encoded_community}/records?{params}"
    )

    records: list[dict[str, Any]] = []
    visited_urls: set[str] = set()
    page_count = 0

    while next_url:
        if next_url in visited_urls:
            raise RuntimeError(f"Pagination loop detected at {next_url}")
        page_count += 1
        if page_count > MAX_PAGES:
            raise RuntimeError(f"Exceeded maximum page limit ({MAX_PAGES})")
        visited_urls.add(next_url)

        payload = _fetch_json(next_url, token=token)
        hits = payload.get("hits", {}).get("hits", [])
        if not isinstance(hits, list):
            raise RuntimeError("Unexpected Zenodo API response: 'hits.hits' is not a list")
        records.extend(hits)

        next_link = payload.get("links", {}).get("next")
        next_url = str(next_link) if next_link else None

    logger.info("Fetched %d records from Zenodo community '%s'.", len(records), community)
    return records


def _extract_raw_keywords(metadata: dict[str, Any]) -> list[str]:
    """Extract keyword strings from Zenodo record metadata."""
    keywords: list[str] = []
    raw_keywords = metadata.get("keywords")
    if isinstance(raw_keywords, list):
        keywords.extend(item for item in raw_keywords if isinstance(item, str))

    raw_subjects = metadata.get("subjects")
    if isinstance(raw_subjects, list):
        for item in raw_subjects:
            if isinstance(item, dict) and isinstance(item.get("subject"), str):
                keywords.append(item["subject"])
            elif isinstance(item, str):
                keywords.append(item)
    return keywords


def parse_pipeline_record(
    record: dict[str, Any],
    *,
    allowed_types: set[str] | None = None,
) -> ZenodoPipeline | None:
    """Parse a Zenodo record into a ZenodoPipeline, or return None if skipped."""
    if allowed_types is None:
        allowed_types = set(CATALOG_FILES)

    record_id = str(record.get("id", "")).strip()
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        logger.warning("Skipping record %s: missing metadata object.", record_id or "<unknown>")
        return None

    parsed_kv: dict[str, str] = {}
    for keyword in _extract_raw_keywords(metadata):
        if ":" not in keyword:
            continue
        key, value = keyword.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key and value and key not in parsed_kv:
            parsed_kv[key] = value

    pipeline_type = parsed_kv.get("pipeline_type", "").lower()
    pipeline_name = parsed_kv.get("pipeline_name", "")
    pipeline_version = parsed_kv.get("pipeline_version", "")

    if not pipeline_type or not pipeline_name or not pipeline_version:
        logger.warning(
            "Skipping record %s (%s): missing required pipeline keywords.",
            record_id or "<unknown>",
            metadata.get("title", "untitled"),
        )
        return None

    if pipeline_type not in allowed_types:
        logger.info(
            "Skipping record %s (%s %s): pipeline_type '%s' is not tracked.",
            record_id,
            pipeline_name,
            pipeline_version,
            pipeline_type,
        )
        return None

    links = record.get("links")
    record_url = ""
    if isinstance(links, dict) and isinstance(links.get("self_html"), str):
        record_url = links["self_html"]
    elif record_id:
        record_url = f"https://zenodo.org/records/{record_id}"

    return ZenodoPipeline(
        pipeline_type=pipeline_type,
        name=pipeline_name,
        version=pipeline_version,
        record_id=record_id,
        record_url=record_url,
    )


def merge_catalog(
    existing_entries: list[dict[str, Any]],
    zenodo_pipelines: list[ZenodoPipeline],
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
    # Deduplicate incoming Zenodo records by (lower_name, version)
    seen_incoming: set[tuple[str, str]] = set()
    sorted_incoming = sorted(
        zenodo_pipelines,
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
    community: str = DEFAULT_COMMUNITY,
) -> str:
    """Render a Markdown summary suitable for a Pull Request description."""
    community_url = f"https://zenodo.org/communities/{community}"
    if not additions:
        return (
            f"No new pipelines or versions found in the "
            f"[{community} Zenodo community]({community_url}).\n"
        )

    lines = [
        "Automated catalog update from the "
        f"[{community} Zenodo community]({community_url}).",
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
        lines.append("| Pipeline | Version | Change | Zenodo Record |")
        lines.append("| --- | --- | --- | --- |")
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
            lines.append(f"| `{item.name}` | `{item.version}` | {change} | {record_link} |")
        lines.append("")

    return "\n".join(lines)


def update_catalogs(
    catalog_root: Path,
    *,
    community: str = DEFAULT_COMMUNITY,
    token: str | None = None,
    dry_run: bool = False,
) -> list[CatalogAddition]:
    """Fetch Zenodo community records and update catalog JSON files."""
    records = fetch_community_records(community=community, token=token)
    pipelines: list[ZenodoPipeline] = []
    for record in records:
        parsed = parse_pipeline_record(record, allowed_types=set(CATALOG_FILES))
        if parsed is not None:
            pipelines.append(parsed)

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

    return all_additions


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the command-line argument parser."""
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Update Nipoppy pipeline catalog JSON files from Zenodo."
    )
    parser.add_argument(
        "--community",
        default=DEFAULT_COMMUNITY,
        help=f"Zenodo community slug or UUID (default: {DEFAULT_COMMUNITY}).",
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

    token = os.environ.get("ZENODO_API_TOKEN", "").strip() or None
    additions = update_catalogs(
        catalog_root=args.catalog_root,
        community=args.community,
        token=token,
        dry_run=args.dry_run,
    )

    summary = format_summary_markdown(additions, community=args.community)
    if args.summary_file is not None:
        args.summary_file.parent.mkdir(parents=True, exist_ok=True)
        args.summary_file.write_text(summary, encoding="utf-8")
        logger.info("Wrote summary to %s.", args.summary_file)

    if args.dry_run:
        print(summary, end="")

    return 0


if __name__ == "__main__":
    sys.exit(main())

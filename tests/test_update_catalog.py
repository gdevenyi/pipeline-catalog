"""Unit tests for scripts/update_catalog.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import update_catalog  # noqa: E402


class TestVersionSortKey(unittest.TestCase):
    def test_numeric_version_ordering(self) -> None:
        versions = ["2.10.0", "2.2.0", "0.10.0", "0.9.0", "25.2.8", "25.2.3"]
        self.assertEqual(
            sorted(versions, key=update_catalog.version_sort_key),
            ["0.9.0", "0.10.0", "2.2.0", "2.10.0", "25.2.3", "25.2.8"],
        )

    def test_mixed_suffix_versions(self) -> None:
        versions = ["1.0.0rc2", "1.0.0rc10", "1.0.0", "v0.11.3"]
        # Must sort deterministically without TypeError
        result = sorted(versions, key=update_catalog.version_sort_key)
        self.assertEqual(len(result), 4)
        self.assertLess(result.index("1.0.0rc2"), result.index("1.0.0rc10"))


class TestParsePipelineRecord(unittest.TestCase):
    def test_parses_standard_keywords(self) -> None:
        record = {
            "id": 25167453,
            "links": {"self_html": "https://zenodo.org/records/25167453"},
            "metadata": {
                "title": "fmriprep-25.2.8",
                "keywords": [
                    "Nipoppy",
                    "pipeline_type:processing",
                    "pipeline_name:fmriprep",
                    "pipeline_version:25.2.8",
                    "schema_version:1.0",
                ],
            },
        }
        parsed = update_catalog.parse_pipeline_record(record)
        self.assertEqual(
            parsed,
            update_catalog.ZenodoPipeline(
                pipeline_type="processing",
                name="fmriprep",
                version="25.2.8",
                record_id="25167453",
                record_url="https://zenodo.org/records/25167453",
            ),
        )

    def test_falls_back_to_subjects(self) -> None:
        record = {
            "id": 12345,
            "metadata": {
                "title": "dcm2bids-3.2.0",
                "subjects": [
                    {"subject": "Nipoppy"},
                    {"subject": "pipeline_type:bidsification"},
                    {"subject": "pipeline_name:dcm2bids"},
                    {"subject": "pipeline_version:3.2.0"},
                ],
            },
        }
        parsed = update_catalog.parse_pipeline_record(record)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.pipeline_type, "bidsification")
        self.assertEqual(parsed.name, "dcm2bids")
        self.assertEqual(parsed.version, "3.2.0")
        self.assertEqual(parsed.record_url, "https://zenodo.org/records/12345")

    def test_skips_untracked_pipeline_type(self) -> None:
        record = {
            "id": 24184533,
            "metadata": {
                "title": "giga_connectome-0.6.0",
                "keywords": [
                    "Nipoppy",
                    "pipeline_type:extraction",
                    "pipeline_name:giga_connectome",
                    "pipeline_version:0.6.0",
                ],
            },
        }
        self.assertIsNone(update_catalog.parse_pipeline_record(record))

    def test_skips_record_missing_keywords(self) -> None:
        record = {
            "id": 99999,
            "metadata": {
                "title": "Nipoppy poster",
                "keywords": ["Nipoppy", "neuroimaging"],
            },
        }
        self.assertIsNone(update_catalog.parse_pipeline_record(record))


class TestMergeCatalog(unittest.TestCase):
    def test_additive_merge_preserves_existing_and_adds_new(self) -> None:
        existing = [
            {"name": "fmriprep", "versions": ["20.2.0", "25.2.3"]},
            {"name": "tractoflow", "versions": ["2.4.2"]},
        ]
        incoming = [
            update_catalog.ZenodoPipeline(
                pipeline_type="processing",
                name="fmriprep",
                version="25.2.3",
                record_id="1",
                record_url="https://zenodo.org/records/1",
            ),
            update_catalog.ZenodoPipeline(
                pipeline_type="processing",
                name="FMRIPREP",
                version="25.2.8",
                record_id="2",
                record_url="https://zenodo.org/records/2",
            ),
            update_catalog.ZenodoPipeline(
                pipeline_type="processing",
                name="bids-validator",
                version="2.0.3",
                record_id="3",
                record_url="https://zenodo.org/records/3",
            ),
            update_catalog.ZenodoPipeline(
                pipeline_type="bidsification",
                name="dcm2bids",
                version="3.2.0",
                record_id="4",
                record_url="https://zenodo.org/records/4",
            ),
        ]

        merged, additions = update_catalog.merge_catalog(
            existing,
            incoming,
            pipeline_type="processing",
            catalog_path=Path("processing/processing.json"),
        )

        self.assertEqual(
            merged,
            [
                {"name": "bids-validator", "versions": ["2.0.3"]},
                {"name": "fmriprep", "versions": ["20.2.0", "25.2.3", "25.2.8"]},
                {"name": "tractoflow", "versions": ["2.4.2"]},
            ],
        )
        self.assertEqual(len(additions), 2)
        self.assertTrue(additions[0].is_new_pipeline)
        self.assertEqual(additions[0].name, "bids-validator")
        self.assertFalse(additions[1].is_new_pipeline)
        self.assertEqual(additions[1].name, "fmriprep")
        self.assertEqual(additions[1].version, "25.2.8")

    def test_multiple_versions_of_new_pipeline_marked_new(self) -> None:
        incoming = [
            update_catalog.ZenodoPipeline(
                pipeline_type="processing",
                name="newpipe",
                version="1.0.0",
                record_id="10",
                record_url="https://zenodo.org/records/10",
            ),
            update_catalog.ZenodoPipeline(
                pipeline_type="processing",
                name="newpipe",
                version="2.0.0",
                record_id="11",
                record_url="https://zenodo.org/records/11",
            ),
        ]
        merged, additions = update_catalog.merge_catalog(
            [],
            incoming,
            pipeline_type="processing",
            catalog_path=Path("processing/processing.json"),
        )
        self.assertEqual(merged, [{"name": "newpipe", "versions": ["1.0.0", "2.0.0"]}])
        self.assertTrue(all(item.is_new_pipeline for item in additions))


class TestFetchAndEndToEnd(unittest.TestCase):
    def test_fetch_community_records_follows_pagination(self) -> None:
        page_1 = {
            "hits": {"total": 2, "hits": [{"id": 1}]},
            "links": {"next": "https://zenodo.org/api/communities/nipoppy/records?page=2"},
        }
        page_2 = {
            "hits": {"total": 2, "hits": [{"id": 2}]},
            "links": {},
        }
        with mock.patch.object(
            update_catalog, "_fetch_json", side_effect=[page_1, page_2]
        ) as mocked:
            records = update_catalog.fetch_community_records(community="nipoppy")
        self.assertEqual(records, [{"id": 1}, {"id": 2}])
        self.assertEqual(mocked.call_count, 2)

    def test_update_catalogs_writes_formatted_json_and_summary(self) -> None:
        fake_records = [
            {
                "id": 100,
                "links": {"self_html": "https://zenodo.org/records/100"},
                "metadata": {
                    "title": "dcm2bids-3.2.0",
                    "keywords": [
                        "Nipoppy",
                        "pipeline_type:bidsification",
                        "pipeline_name:dcm2bids",
                        "pipeline_version:3.2.0",
                    ],
                },
            },
            {
                "id": 200,
                "links": {"self_html": "https://zenodo.org/records/200"},
                "metadata": {
                    "title": "samseg_long-1.0.0",
                    "keywords": [
                        "Nipoppy",
                        "pipeline_type:processing",
                        "pipeline_name:samseg_long",
                        "pipeline_version:1.0.0",
                    ],
                },
            },
        ]

        tmp_base = "/var/tmp" if Path("/var/tmp").is_dir() else None
        with tempfile.TemporaryDirectory(dir=tmp_base) as tmpdir:
            root = Path(tmpdir)
            (root / "bidsification").mkdir()
            (root / "processing").mkdir()
            (root / "bidsification/bidsification.json").write_text(
                update_catalog.format_catalog_json(
                    [{"name": "dcm2bids", "versions": ["3.1.0"]}]
                ),
                encoding="utf-8",
            )
            (root / "processing/processing.json").write_text(
                update_catalog.format_catalog_json(
                    [{"name": "fmriprep", "versions": ["24.1.1"]}]
                ),
                encoding="utf-8",
            )

            with mock.patch.object(
                update_catalog, "fetch_community_records", return_value=fake_records
            ):
                additions = update_catalog.update_catalogs(root)

            self.assertEqual(len(additions), 2)

            bids_text = (root / "bidsification/bidsification.json").read_text(encoding="utf-8")
            proc_text = (root / "processing/processing.json").read_text(encoding="utf-8")
            self.assertTrue(bids_text.endswith("\n"))
            self.assertTrue(proc_text.endswith("\n"))
            self.assertEqual(
                json.loads(bids_text),
                [{"name": "dcm2bids", "versions": ["3.1.0", "3.2.0"]}],
            )
            self.assertEqual(
                json.loads(proc_text),
                [
                    {"name": "fmriprep", "versions": ["24.1.1"]},
                    {"name": "samseg_long", "versions": ["1.0.0"]},
                ],
            )

            summary = update_catalog.format_summary_markdown(additions)
            self.assertIn("bidsification/bidsification.json", summary)
            self.assertIn("processing/processing.json", summary)
            self.assertIn("[zenodo.100](https://zenodo.org/records/100)", summary)
            self.assertIn("[zenodo.200](https://zenodo.org/records/200)", summary)


if __name__ == "__main__":
    unittest.main()

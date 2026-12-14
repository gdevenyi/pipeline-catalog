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
        result = sorted(versions, key=update_catalog.version_sort_key)
        self.assertEqual(len(result), 4)
        self.assertLess(result.index("1.0.0rc2"), result.index("1.0.0rc10"))


class TestParseIndexEntry(unittest.TestCase):
    def test_parses_community_entry(self) -> None:
        entry = {
            "concept_id": "25167452",
            "latest_record_id": "25167453",
            "pipeline_type": "processing",
            "pipeline_name": "fmriprep",
            "pipeline_version": "25.2.8",
            "config_schema_version": "1.0",
            "in_nipoppy_community": True,
            "path": "records/25167452/25167453/files",
            "record_ids": ["25167453"],
            "removed_record_ids": [],
        }
        parsed = update_catalog.parse_index_entry(entry)
        self.assertEqual(
            parsed,
            update_catalog.MirroredPipeline(
                pipeline_type="processing",
                name="fmriprep",
                version="25.2.8",
                concept_id="25167452",
                record_id="25167453",
                record_url="https://zenodo.org/records/25167453",
                mirror_url=(
                    "https://github.com/nipoppy/pipeline-store-mirror/tree/main/"
                    "records/25167452/25167453/files"
                ),
            ),
        )

    def test_skips_non_community_entry(self) -> None:
        entry = {
            "concept_id": "15271391",
            "latest_record_id": "15271392",
            "pipeline_type": "processing",
            "pipeline_name": "fmriprep_ciftify",
            "pipeline_version": "2.3.3",
            "in_nipoppy_community": False,
            "record_ids": ["15271392"],
        }
        self.assertIsNone(update_catalog.parse_index_entry(entry))

    def test_skips_removed_concept_with_no_live_records(self) -> None:
        entry = {
            "concept_id": "12345678",
            "latest_record_id": "12345679",
            "pipeline_type": "processing",
            "pipeline_name": "oldpipe",
            "pipeline_version": "1.0.0",
            "in_nipoppy_community": True,
            "record_ids": [],
            "removed_record_ids": ["12345679"],
        }
        self.assertIsNone(update_catalog.parse_index_entry(entry))

    def test_skips_untracked_pipeline_type(self) -> None:
        entry = {
            "concept_id": "24184532",
            "latest_record_id": "24184533",
            "pipeline_type": "extraction",
            "pipeline_name": "giga_connectome",
            "pipeline_version": "0.6.0",
            "in_nipoppy_community": True,
            "record_ids": ["24184533"],
        }
        self.assertIsNone(update_catalog.parse_index_entry(entry))

    def test_skips_entry_missing_metadata(self) -> None:
        entry = {
            "concept_id": "99999",
            "latest_record_id": "100000",
            "pipeline_type": "processing",
            "pipeline_name": None,
            "pipeline_version": "1.0.0",
            "in_nipoppy_community": True,
            "record_ids": ["100000"],
        }
        self.assertIsNone(update_catalog.parse_index_entry(entry))


class TestMergeCatalog(unittest.TestCase):
    def test_additive_merge_preserves_existing_and_adds_new(self) -> None:
        existing = [
            {"name": "fmriprep", "versions": ["20.2.0", "25.2.3"]},
            {"name": "tractoflow", "versions": ["2.4.2"]},
        ]
        incoming = [
            update_catalog.MirroredPipeline(
                pipeline_type="processing",
                name="fmriprep",
                version="25.2.3",
                concept_id="1",
                record_id="1",
                record_url="https://zenodo.org/records/1",
                mirror_url="",
            ),
            update_catalog.MirroredPipeline(
                pipeline_type="processing",
                name="FMRIPREP",
                version="25.2.8",
                concept_id="2",
                record_id="2",
                record_url="https://zenodo.org/records/2",
                mirror_url="",
            ),
            update_catalog.MirroredPipeline(
                pipeline_type="processing",
                name="bids-validator",
                version="2.0.3",
                concept_id="3",
                record_id="3",
                record_url="https://zenodo.org/records/3",
                mirror_url="",
            ),
            update_catalog.MirroredPipeline(
                pipeline_type="bidsification",
                name="dcm2bids",
                version="3.2.0",
                concept_id="4",
                record_id="4",
                record_url="https://zenodo.org/records/4",
                mirror_url="",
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
            update_catalog.MirroredPipeline(
                pipeline_type="processing",
                name="newpipe",
                version="1.0.0",
                concept_id="10",
                record_id="10",
                record_url="https://zenodo.org/records/10",
                mirror_url="",
            ),
            update_catalog.MirroredPipeline(
                pipeline_type="processing",
                name="newpipe",
                version="2.0.0",
                concept_id="11",
                record_id="11",
                record_url="https://zenodo.org/records/11",
                mirror_url="",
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


class TestEndToEnd(unittest.TestCase):
    def test_update_catalogs_from_index_file_and_summary(self) -> None:
        fake_index = {
            "schema_version": "1.0",
            "generated_at": "2026-12-14T09:35:00+00:00",
            "concepts": [
                {
                    "concept_id": "10",
                    "latest_record_id": "100",
                    "pipeline_type": "bidsification",
                    "pipeline_name": "dcm2bids",
                    "pipeline_version": "3.2.0",
                    "in_nipoppy_community": True,
                    "path": "records/10/100/files",
                    "record_ids": ["100"],
                },
                {
                    "concept_id": "20",
                    "latest_record_id": "200",
                    "pipeline_type": "processing",
                    "pipeline_name": "samseg_long",
                    "pipeline_version": "1.0.0",
                    "in_nipoppy_community": True,
                    "path": "records/20/200/files",
                    "record_ids": ["200"],
                },
                {
                    "concept_id": "30",
                    "latest_record_id": "300",
                    "pipeline_type": "processing",
                    "pipeline_name": "uncurated",
                    "pipeline_version": "1.0.0",
                    "in_nipoppy_community": False,
                    "path": "records/30/300/files",
                    "record_ids": ["300"],
                },
            ],
        }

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
            index_file = root / "index.json"
            index_file.write_text(json.dumps(fake_index), encoding="utf-8")

            additions, generated_at = update_catalog.update_catalogs(
                root, index_file=index_file
            )

            self.assertEqual(generated_at, "2026-12-14T09:35:00+00:00")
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

            summary = update_catalog.format_summary_markdown(
                additions, generated_at=generated_at
            )
            self.assertIn("nipoppy/pipeline-store-mirror/index.json", summary)
            self.assertIn("2026-12-14T09:35:00+00:00", summary)
            self.assertIn("bidsification/bidsification.json", summary)
            self.assertIn("processing/processing.json", summary)
            self.assertIn("[zenodo.100](https://zenodo.org/records/100)", summary)
            self.assertIn(
                "[files](https://github.com/nipoppy/pipeline-store-mirror/tree/main/records/20/200/files)",
                summary,
            )

    def test_update_catalogs_uses_fetch_index_when_no_file_given(self) -> None:
        fake_index = {"schema_version": "1.0", "concepts": []}
        tmp_base = "/var/tmp" if Path("/var/tmp").is_dir() else None
        with tempfile.TemporaryDirectory(dir=tmp_base) as tmpdir:
            root = Path(tmpdir)
            (root / "bidsification").mkdir()
            (root / "processing").mkdir()
            (root / "bidsification/bidsification.json").write_text("[]\n", encoding="utf-8")
            (root / "processing/processing.json").write_text("[]\n", encoding="utf-8")

            with mock.patch.object(
                update_catalog, "fetch_index", return_value=fake_index
            ) as mocked:
                additions, generated_at = update_catalog.update_catalogs(root)

            mocked.assert_called_once_with(update_catalog.DEFAULT_INDEX_URL)
            self.assertEqual(additions, [])
            self.assertIsNone(generated_at)


if __name__ == "__main__":
    unittest.main()

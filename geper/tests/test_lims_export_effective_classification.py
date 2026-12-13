"""
The LIMS export reports the SIGNED classification.

After an upheld reviewer override (here Uncertain Significance -> Likely Pathogenic, layered onto the signed results
exactly as `report.final_render_cli.apply_upheld_overrides` does) and approval, the hospital system must receive the
override's class as the reported class -- not the engine's pre-review class -- with the engine class and the override
provenance carried beside it. A finding without an override exports exactly as before. Synthetic data only.
"""

import copy
import csv
import json
import os
import tempfile
import unittest

from report.export_lims import (
    _CSV_COLUMNS,
    EXPORT_FORMAT_VERSION,
    LIMSExport,
    build_lims_export,
    export_lims_csv,
    export_lims_json,
)
from report.final_render_cli import apply_upheld_overrides
from tests.test_export_lims import _base_document, _clean_variant

_PRE_EXISTING_CLASSIFICATION_KEYS = {
    "acmg_classification",
    "triggered_criteria",
    "not_evaluated_criteria_count",
    "interpretation_outcome",
    "review_required_reasons",
}


def _vus_variant():
    v = _clean_variant()
    v["variant"] = dict(v["variant"], pos=43106600, id="SYN_VUS", ref="G", alt="T")
    v["candidate_interpretation"]["acmg_classification"] = {
        "classification": "Uncertain Significance",
        "triggered_criteria": [{"code": "PM2", "strength": "Supporting", "direction": "pathogenic"}],
        "not_evaluated_count": 5,
    }
    v["clinical_report"] = v["candidate_interpretation"]
    return v


_UPHELD = {
    "variant_key": "17:43106600:G>T",
    "new_classification": "Likely Pathogenic",
    "reason": "Segregates with disease in three affected relatives (synthetic).",
    "clinician": "dr-synthetic-01",
    "timestamp": "2026-12-01T09:30:00+00:00",
}


def _signed_document_with_override():
    doc = _base_document([_clean_variant(), _vus_variant()])
    apply_upheld_overrides(doc, [_UPHELD])
    return doc


class EffectiveClassificationExportTests(unittest.TestCase):
    def test_exported_class_is_the_signed_override(self):
        export = build_lims_export(_signed_document_with_override())
        c = export.findings[1].classification
        self.assertEqual(c.acmg_classification, "Likely Pathogenic")
        self.assertEqual(c.classification_source, "clinician_override")
        self.assertEqual(c.engine_acmg_classification, "Uncertain Significance")
        self.assertEqual(c.clinician_override.original_classification, "Uncertain Significance")
        self.assertEqual(c.clinician_override.new_classification, "Likely Pathogenic")
        self.assertEqual(c.clinician_override.clinician_id, "dr-synthetic-01")
        self.assertEqual(c.clinician_override.reason, _UPHELD["reason"])
        self.assertEqual(c.clinician_override.timestamp, _UPHELD["timestamp"])
        self.assertEqual(len(c.override_history), 1)
        self.assertEqual(export.export_format_version, "1.2.0")

    def test_written_json_carries_override_and_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "export.json")
            export_lims_json(_signed_document_with_override(), path)
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
        self.assertEqual(raw["export_format_version"], "1.2.0")
        overridden = raw["findings"][1]["classification"]
        self.assertEqual(overridden["acmg_classification"], "Likely Pathogenic")
        self.assertEqual(overridden["engine_acmg_classification"], "Uncertain Significance")
        self.assertEqual(overridden["clinician_override"]["clinician_id"], "dr-synthetic-01")
        # The un-overridden finding in the same export carries none of the override fields.
        self.assertEqual(set(raw["findings"][0]["classification"]), _PRE_EXISTING_CLASSIFICATION_KEYS)
        self.assertEqual(
            LIMSExport.model_validate(raw).findings[1].classification.acmg_classification, "Likely Pathogenic"
        )

    def test_csv_reports_override_and_carries_provenance_columns(self):
        from report.export_lims import _CSV_OVERRIDE_COLUMNS

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "export.csv")
            export_lims_csv(_signed_document_with_override(), path)
            with open(path, encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh)
                header = reader.fieldnames
                rows = list(reader)
        self.assertEqual(header, _CSV_COLUMNS + _CSV_OVERRIDE_COLUMNS)
        self.assertEqual(rows[1]["acmg_classification"], "Likely Pathogenic")
        self.assertEqual(rows[1]["engine_acmg_classification"], "Uncertain Significance")
        self.assertEqual(rows[1]["classification_source"], "clinician_override")
        self.assertEqual(rows[1]["override_clinician_id"], "dr-synthetic-01")
        self.assertEqual(rows[1]["override_timestamp"], _UPHELD["timestamp"])
        self.assertEqual(rows[1]["override_count"], "1")
        self.assertEqual(rows[0]["acmg_classification"], "Pathogenic")
        self.assertEqual(rows[0]["classification_source"], "engine")
        self.assertEqual(rows[0]["override_clinician_id"], "")

    def test_latest_of_several_overrides_is_reported(self):
        doc = _base_document([_vus_variant()])
        second = dict(_UPHELD, new_classification="Pathogenic", timestamp="2026-12-02T09:30:00+00:00")
        apply_upheld_overrides(doc, [_UPHELD, second])
        c = build_lims_export(doc).findings[0].classification
        self.assertEqual(c.acmg_classification, "Pathogenic")
        self.assertEqual([o.new_classification for o in c.override_history], ["Likely Pathogenic", "Pathogenic"])


class NoOverrideExportUnchangedTests(unittest.TestCase):
    def test_variant_without_override_exports_exactly_as_before(self):
        doc = _base_document([_clean_variant(), _vus_variant()])
        export = build_lims_export(copy.deepcopy(doc))
        self.assertEqual(export.export_format_version, EXPORT_FORMAT_VERSION)
        raw = json.loads(export.model_dump_json(exclude={"report_status"}))
        for finding, cls in zip(raw["findings"], ["Pathogenic", "Uncertain Significance"]):
            self.assertEqual(set(finding["classification"]), _PRE_EXISTING_CLASSIFICATION_KEYS)
            self.assertEqual(finding["classification"]["acmg_classification"], cls)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "export.csv")
            export_lims_csv(doc, path)
            with open(path, encoding="utf-8", newline="") as fh:
                self.assertEqual(next(csv.reader(fh)), _CSV_COLUMNS)


if __name__ == "__main__":
    unittest.main()

"""
`analysis_inputs`: the optional, additive per-case input of the analysis workflow (which layers were ordered for this sample, its
declared sex, and files inside the submitting organisation's directory). Stored in the SQLite submission store; the CLINICAL
database is untouched. Refusals happen at submission, before anything is stored.
"""

import sqlite3
import tempfile
import uuid
from pathlib import Path

import pytest

from api.submission_store import SubmissionKeyConflictError, SubmissionStore
from api.tests import test_interpretations_api as _base

ORG_A, ORDER, SAMPLE, _body = _base.ORG_A, _base.ORDER, _base.SAMPLE, _base._body
db_path, store, keys, client, cleanup = _base.db_path, _base.store, _base.keys, _base.client, _base.cleanup


def _place(vcf_root, org, name, text="x\n"):
    d = vcf_root / str(org)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")
    return str(d / name)


def _create(store, **kw):
    args = dict(
        org_id=str(ORG_A),
        submission_key="k",
        vcf_path="/v/x.vcf",
        assembly="GRCh38",
        sample_ref="s",
        consent_ref="c",
        order_id=str(ORDER),
        sample_id=str(SAMPLE),
    )
    args.update(kw)
    return store.create_or_replay_submission(**args)


INPUTS = {"ordered_layers": ["small_variant"], "files": {"idxstats": "/o/a.idxstats"}}


def test_absent_means_none_and_round_trips_through_every_read_path(store):
    plain, _ = _create(store, submission_key="plain")
    assert plain.analysis_inputs is None and store.get_submission(plain.id).analysis_inputs is None
    with_inputs, _ = _create(store, analysis_inputs=INPUTS)
    assert store.get_submission(with_inputs.id).analysis_inputs == INPUTS
    assert INPUTS in [s.analysis_inputs for s in store.get_queued_submissions()]
    store.update_status(with_inputs.id, "failed", error_message="x", failure_code="vcf_no_variants")
    assert [s.analysis_inputs for s in store.get_submissions_with_status("failed")] == [INPUTS]


def test_a_changed_or_dropped_input_is_a_key_conflict(store):
    first, _ = _create(store, analysis_inputs=INPUTS)
    again, replayed = _create(store, analysis_inputs=dict(INPUTS))
    assert replayed is True and again.id == first.id
    with pytest.raises(SubmissionKeyConflictError, match="analysis_inputs"):
        _create(store, analysis_inputs={"ordered_layers": ["rna"]})
    with pytest.raises(SubmissionKeyConflictError, match="analysis_inputs"):
        _create(store)


def test_a_store_file_from_before_the_column_existed_is_upgraded_in_place():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "old.db"
        conn = sqlite3.connect(path)
        conn.execute(
            """CREATE TABLE submissions (
                id TEXT PRIMARY KEY, org_id TEXT NOT NULL, order_id TEXT, submission_key TEXT NOT NULL,
                vcf_path TEXT NOT NULL, assembly TEXT NOT NULL, sample_ref TEXT NOT NULL, consent_ref TEXT NOT NULL,
                status TEXT NOT NULL, interpretation_id TEXT, run_document_ref TEXT, error_message TEXT,
                hpo_terms TEXT, qc_metrics TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE(org_id, submission_key))"""
        )
        conn.execute(
            "INSERT INTO submissions VALUES ('old-1', ?, NULL, 'k-old', '/v/x.vcf', 'GRCh38', 's', 'c', 'queued', NULL, NULL, "
            "NULL, '{}', '{}', '2026-01-01', '2026-01-01')",
            (str(ORG_A),),
        )
        conn.commit()
        conn.close()
        upgraded = SubmissionStore(path)
        assert upgraded.get_submission("old-1").analysis_inputs is None  # only the small-variant layer, as before
        new, _ = _create(upgraded, submission_key="k-new", analysis_inputs=INPUTS)
        assert upgraded.get_submission(new.id).analysis_inputs == INPUTS


# ── the HTTP contract ────────────────────────────────────────────────────────────────────────────────────────────────


def test_api_resolves_files_inside_the_organisation_and_stores_absolute_paths(client, store, vcf_root):
    idx = _place(vcf_root, ORG_A, "case.idxstats")
    r = client.post(
        "/interpretations",
        json=_body(
            submission_key="ai-1", analysis_inputs={"declared_sex": "female", "files": {"idxstats": "case.idxstats"}}
        ),
    )
    assert r.status_code == 202, r.text
    stored = store.get_submission(r.json()["id"]).analysis_inputs
    assert stored["files"]["idxstats"] == str(Path(idx).resolve()) and stored["declared_sex"] == "female"


def test_api_without_inputs_is_unchanged(client, store):
    r = client.post("/interpretations", json=_body(submission_key="ai-0"))
    assert r.status_code == 202 and store.get_submission(r.json()["id"]).analysis_inputs is None


@pytest.mark.parametrize(
    "bad",
    [
        "yes",
        {"surprise": 1},
        {"ordered_layers": ["telepathy"]},
        {"ordered_layers": []},
        {"declared_sex": "other"},
        {"files": {"genome": "a.txt"}},
        {"files": {"idxstats": "a.vcf"}},  # wrong suffix for the role
        {"files": {"idxstats": "x.idxstats"}, "parent_vcfs": {"P": "p.vcf"}, "extra": 1},
        {"files": {"family_vcf": "j.vcf"}, "parent_vcfs": {"P": "p.vcf"}},
        {"parent_vcfs": {"has space": "p.vcf"}},
    ],
)
def test_api_refuses_a_malformed_shape_with_422(client, bad):
    r = client.post("/interpretations", json=_body(submission_key=f"bad-{uuid.uuid4()}", analysis_inputs=bad))
    assert r.status_code == 422


@pytest.mark.parametrize("path", ["../other.idxstats", "/etc/passwd.idxstats", "missing.idxstats"])
def test_api_refuses_a_file_outside_the_organisation_or_absent_with_400_and_stores_nothing(
    client, store, vcf_root, path
):
    _place(vcf_root, uuid.uuid4(), "other.idxstats")  # another organisation's file
    key = f"out-{uuid.uuid4()}"
    r = client.post("/interpretations", json=_body(submission_key=key, analysis_inputs={"files": {"idxstats": path}}))
    assert r.status_code == 400
    assert "/etc" not in r.text and str(vcf_root) not in r.text
    assert store.get_queued_submissions() == []


def test_another_organisations_file_is_refused(client, store, vcf_root):
    other = _place(vcf_root, uuid.uuid4(), "theirs.idxstats")
    r = client.post(
        "/interpretations", json=_body(submission_key="x-org", analysis_inputs={"files": {"idxstats": other}})
    )
    assert r.status_code == 400 and store.get_queued_submissions() == []

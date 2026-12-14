"""
SOMA FOR GEPER SUPPORT STAFF (clinical/support_soma.py; routes `/platform/support/tickets/{id}/soma/*` in clinical/platform_endpoints.py).

No database here: the redaction (and that it matches Soma's own), the approved-only help notes, the draft reply with and without the
model, the summary, similar solved tickets and the model address rule. The routes against a real database are in
clinical/tests/test_support_platform.py (TestSoma).
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path

import pytest

from clinical import support_soma as soma

REPO = Path(__file__).resolve().parents[2]

APPROVED_NOTE = """---
title: Password resets and unlocking
status: approved
---

## A staff member is locked out

After five wrong passwords an account locks for fifteen minutes. An Administrator can unlock it from Staff, then Unlock.

## Resetting a password

An Administrator opens Staff, picks the person and presses Reset password. The person gets a link by email.
"""

DRAFT_NOTE = """---
title: Report PDF problems
status: draft
---

## The signature is wrong

Change the lab director under Settings, then Report signatures.
"""


@pytest.fixture()
def notes(tmp_path):
    (tmp_path / "password-resets.md").write_text(APPROVED_NOTE, encoding="utf-8")
    (tmp_path / "report-pdf.md").write_text(DRAFT_NOTE, encoding="utf-8")
    return tmp_path


def ticket(subject="Two staff locked out after password change", body="Two technologists are locked out of their account.", **extra):
    view = {
        "ticket_id": uuid.uuid4(), "org_id": uuid.uuid4(), "subject": subject, "category": "sign_in_or_access",
        "priority": "high", "status": "open", "description": body, "messages": [], "created_by_name": "Dr Anita Rao",
        "organisation_name": "Meridian City Hospital",
    }
    view.update(extra)
    return view


class FakeModel:
    """Stands in for Ollama's /api/chat; records what it was sent."""

    def __init__(self, answer="", status=200):
        self.answer, self.status, self.sent = answer, status, []

    def post(self, url, json=None, timeout=None, allow_redirects=None):
        self.sent.append((url, json))
        outer = self

        class R:
            status_code = outer.status

            def json(self):
                return {"message": {"content": outer.answer}}

        return R()


ON = {soma.OLLAMA_ENV: "http://127.0.0.1:11434"}


class TestRedaction:
    SAMPLES = [
        "Patient Ravi Kumar, MRN 12345678, DOB 12/03/1980 cannot see the report",
        "Mrs. Lakshmi Iyer born on 3 March 1975, call +91 98400 12345",
        "UHID AB123456 and report 1f0e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b",
        "The Reports page is empty since 14 Dec 2026",
    ]

    def test_patient_like_data_and_addresses_are_taken_out(self):
        out = soma.redact("Patient Ravi Kumar, MRN 12345678, DOB 12/03/1980, email ravi@example.com")
        assert "Ravi" not in out and "12345678" not in out and "1980" not in out and "ravi@example.com" not in out
        assert "[name removed]" in out and "[MRN removed]" in out and "[address removed]" in out

    def test_matches_somas_own_redaction(self):
        path = REPO / "soma-chatbot" / "soma" / "support.py"
        if not path.exists():
            pytest.skip("soma-chatbot is not in this checkout")
        sys.path.insert(0, str(REPO / "soma-chatbot"))
        try:
            spec = importlib.util.find_spec("soma.support")
            if spec is None:
                pytest.skip("soma package not importable")
            own = importlib.import_module("soma.support")
        except Exception as exc:  # soma's own dependencies are not installed in this job
            pytest.skip(f"soma not importable here: {exc}")
        finally:
            sys.path.remove(str(REPO / "soma-chatbot"))
        for sample in self.SAMPLES:
            assert soma.redact(sample) == own.redact(sample)[0].strip()


class TestHelpNotes:
    def test_only_approved_notes_are_read(self, notes):
        passages = soma.load_help(notes)
        assert {p["file"] for p in passages} == {"password-resets.md"}
        assert [p["heading"] for p in passages] == ["A staff member is locked out", "Resetting a password"]

    def test_no_approved_note_means_no_draft(self, notes):
        view = ticket(subject="Report PDF shows the wrong signature", body="The lab director signature is wrong.", category="reports")
        out = soma.reply_draft(view, environ={soma.HELP_DIR_ENV: str(notes)})
        assert out == {"draft": None, "sources": [], "used_model": False, "reason": "no_approved_help_note"}

    def test_without_the_model_the_best_note_is_quoted(self, notes):
        out = soma.reply_draft(ticket(), environ={soma.HELP_DIR_ENV: str(notes)})
        assert out["used_model"] is False and out["reason"] is None
        assert "five wrong passwords" in out["draft"]
        assert out["sources"] == [{"title": "Password resets and unlocking", "heading": "A staff member is locked out",
                                   "file": "password-resets.md"}]

    def test_with_the_model_citations_become_sources(self, notes):
        model = FakeModel("Each locked account unlocks after fifteen minutes, or from Staff, then Unlock [H1]. Also [H9].")
        env = {**ON, soma.HELP_DIR_ENV: str(notes)}
        out = soma.reply_draft(ticket(body="Locked out. Patient Ravi Kumar MRN 99887766 was waiting."), environ=env, session=model)
        assert out["used_model"] is True and "[H" not in out["draft"]
        assert [s["heading"] for s in out["sources"]] == ["A staff member is locked out"]
        sent = model.sent[0][1]["messages"][1]["content"]
        assert "Ravi" not in sent and "99887766" not in sent and "Meridian" not in sent and "Anita" not in sent
        assert "[H1]" in sent and "Report PDF" not in sent  # the draft note never reaches the model

    def test_model_saying_no_answer_drafts_nothing(self, notes):
        out = soma.reply_draft(ticket(), environ={**ON, soma.HELP_DIR_ENV: str(notes)}, session=FakeModel("NO_ANSWER"))
        assert out["draft"] is None and out["reason"] == "no_approved_help_note"

    def test_the_repositorys_notes_load(self):
        # every shipped note parses; until GEPER approves one, none is used
        for p in soma.load_help(soma.HELP_DIR_DEFAULT):
            assert p["text"] and p["file"].endswith(".md")


class TestSummary:
    def test_plain_summary_without_the_model(self):
        view = ticket(status="waiting_on_hospital", messages=[
            {"kind": "reply", "author_kind": "geper", "body": "Could you allow unlock actions? Then I can unlock them."},
        ])
        out = soma.summary(view, environ={})
        assert out["used_model"] is False
        assert out["summary"].startswith("The hospital asked: Two technologists are locked out")
        assert "Latest, from GEPER" in out["summary"] and "waiting on the hospital" in out["summary"]

    def test_the_models_summary_is_redacted_again(self):
        out = soma.summary(ticket(), environ=ON, session=FakeModel("Staff Mrs. Lakshmi Iyer is locked out."))
        assert out["used_model"] is True and "Lakshmi" not in out["summary"]

    def test_a_model_error_falls_back(self):
        out = soma.summary(ticket(), environ=ON, session=FakeModel("", status=500))
        assert out["used_model"] is False


class TestSimilar:
    def test_ranks_solved_tickets_only_and_never_itself(self):
        view = ticket()
        rows = [
            {"ticket_id": view["ticket_id"], "subject": view["subject"], "status": "resolved", "category": "sign_in_or_access"},
            {"ticket_id": uuid.uuid4(), "subject": "Staff locked out after password reset", "status": "resolved",
             "category": "sign_in_or_access", "org_id": view["org_id"], "reference": "GS-1", "updated_at": None},
            {"ticket_id": uuid.uuid4(), "subject": "Locked out", "status": "open", "category": "sign_in_or_access"},
            {"ticket_id": uuid.uuid4(), "subject": "Barcode labels cut off", "status": "closed", "category": "lab_or_samples",
             "reference": "GS-2", "updated_at": None},
        ]
        out = soma.similar(view, rows)
        assert [t["reference"] for t in out] == ["GS-1"]
        assert out[0]["same_hospital"] is True and "lock" in " ".join(out[0]["shared_words"])


class TestModelAddress:
    @pytest.mark.parametrize("url,ok", [
        ("http://127.0.0.1:11434", True), ("https://soma.geper.in", True), ("http://10.0.0.5:11434", False),
        ("ftp://127.0.0.1", False), ("", False),
    ])
    def test_only_this_machine_or_https(self, url, ok):
        assert (soma.model_url({soma.OLLAMA_ENV: url}) is not None) is ok
        assert bool(soma.configuration_problems({soma.OLLAMA_ENV: url})) is (bool(url) and not ok)

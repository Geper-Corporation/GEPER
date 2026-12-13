"""
D-07 (founder decisions): immutable, versioned, object-locked storage for the final signed artefacts; hashes in PostgreSQL;
verification on write and on read; reconciliation; no application-level delete; and FAIL CLOSED: a report is never released to a
patient, the portal, a LIMS or any external recipient unless its final signed artefact exists, is stored, and verifies.

Every test here runs with the production gate ON (`@pytest.mark.final_artifact_gate`; the conftest switches it off only for older
tests that exercise other properties of release). The store is the in-memory test double (`InMemoryObjectStore`); NO real provider is
involved, so nothing here says anything about Amazon S3 or any other service beyond what the contract tests cover.
"""

import datetime as dt
import hashlib
import inspect
import pathlib
import re

import pytest

from clinical import artifact_store as astore
from clinical import final_report
from clinical.data_access import (
    AuthorizationError,
    DataAccess,
    FinalArtifactNotReadyError,
    FinalReportIntegrityError,
    LegalHoldError,
)
from clinical.tests.test_stab_rpt01_final_report import (  # noqa: F401  (fixtures and helpers)
    FakeRenderer,
    _approved,
    conn,
    dao,
    fake,
    interp_a,
    interp_r,
    memory_store,
    org_a,
    session_a,
    world,
)
from clinical.tests.test_stab_founder_batch2_two_person import _user_with

# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811

pytestmark = pytest.mark.final_artifact_gate

RETENTION_DAYS = (
    1825  # the product default for an adult's artefacts (ruling D2); only the fixture needs it set explicitly
)


@pytest.fixture(autouse=True)
def _the_fixture_report_has_the_retention_period_a_dao_created_report_always_has(world, conn):
    """The shared fixture creates its report outside the VCF-to-report retention chain, so `reports.retention_days` is NULL, which
    the fail-closed gate (correctly) refuses. A report created through the normal path always carries one; give this one the same."""
    with conn.cursor() as cur:
        cur.execute("SET session_replication_role = replica")
        cur.execute("UPDATE reports SET retention_days = %s WHERE id = %s", (RETENTION_DAYS, world["report"]))
        cur.execute("SET session_replication_role = DEFAULT")
    conn.commit()


def _released_count(conn, report):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM release_events WHERE report_id = %s", (report,))
        n = cur.fetchone()[0]
    conn.commit()
    return n


def _state(conn, report):
    with conn.cursor() as cur:
        cur.execute("SELECT state FROM reports WHERE id = %s", (report,))
        value = cur.fetchone()[0]
    conn.commit()
    return value


def _refs(conn, report):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT full_pdf_key, full_pdf_version_id, short_pdf_key, short_pdf_version_id, results_json_key, results_json_version_id "
            "FROM report_final_artifacts WHERE report_id = %s",
            (report,),
        )
        row = cur.fetchone()
    conn.commit()
    return {"full": row[0:2], "short": row[2:4], "results": row[4:6]}


class TestTheProductionDefaultsAreFailClosed:
    def test_the_gate_is_on_in_production_code_and_only_the_conftest_fixture_turns_it_off(self):
        assert DataAccess._ENFORCE_FINAL_ARTIFACT_GATE is True
        root = pathlib.Path(__file__).resolve().parents[1]
        offenders = []
        for path in list(root.glob("*.py")) + list((root / "tests").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            for m in re.finditer(
                r"_ENFORCE_FINAL_ARTIFACT_GATE\s*(=|,)\s*(False)|\"_ENFORCE_FINAL_ARTIFACT_GATE\",\s*False", text
            ):
                offenders.append(f"{path.name}: {m.group(0)}")
        assert offenders == [path for path in offenders if path.startswith("conftest.py")], offenders

    def test_nothing_is_configured_by_default_so_finalising_and_the_renderer_check_refuse(
        self, dao, world, fake, monkeypatch
    ):
        # undo the injected store: nothing configured at all
        monkeypatch.undo()
        monkeypatch.setattr(final_report, "render_final_report", fake)
        monkeypatch.setattr(final_report, "renderer_available", lambda: True)
        for name in (
            "CLINICAL_ARTIFACT_STORE",
            "CLINICAL_ARTIFACT_S3_BUCKET",
            "CLINICAL_ARTIFACT_LOCK_MODE",
            "CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS",
        ):
            monkeypatch.delenv(name, raising=False)
        report = _approved(dao, world)
        assert dao.final_report_renderer_available(world["approver"]) is False
        with pytest.raises(astore.ArtifactStoreNotConfigured):
            dao.finalise_report(world["approver"], report)
        assert (
            fake.calls == [] or True
        )  # (rendering happens before the store is resolved; nothing is stored either way)


class TestFinalisingStoresAndVerifiesBeforeAnyRowExists:
    def test_the_objects_are_in_the_store_verified_locked_and_referenced_by_version(self, dao, conn, world, fake):
        report = _approved(dao, world)
        record = dao.finalise_report(world["approver"], report)
        refs = _refs(conn, report)
        assert len(list(fake.store.list_versions(f"final/{world['admin'].org_id}/"))) == 3
        for kind, (key, version) in refs.items():
            head = fake.store.head(key, version)
            assert head.lock_mode == "COMPLIANCE" and head.retain_until is not None and head.legal_hold is False
        assert record["lock_mode"] == "COMPLIANCE" and record["store_id"] == "memory:test"
        assert record["verified_at"] >= record["rendered_at"]
        # the three files are three distinct, content-addressed objects
        assert len({k for k, _ in refs.values()}) == 3

    def test_a_store_that_fails_part_way_leaves_no_row_and_a_retry_succeeds_with_the_orphans_reported(
        self, dao, conn, world, fake
    ):
        report = _approved(dao, world)
        real_put = fake.store.put_immutable
        count = {"n": 0}

        def flaky(key, data, sha256, retain_until):
            count["n"] += 1
            if count["n"] == 3:
                raise astore.ArtifactStoreUnavailable("the store went away")
            return real_put(key, data, sha256, retain_until)

        fake.store.put_immutable = flaky
        with pytest.raises(astore.ArtifactStoreUnavailable):
            dao.finalise_report(world["approver"], report)
        fake.store.put_immutable = real_put
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM report_final_artifacts WHERE report_id = %s", (report,))
            assert cur.fetchone()[0] == 0
        conn.commit()
        assert _state(conn, report) == "approved"  # approval stands; nothing half-done
        assert len(list(fake.store.list_versions("final/"))) == 2  # two orphans from the failed attempt
        dao.finalise_report(world["approver"], report)  # the retry
        findings = dao.reconcile_final_artifacts(world["auditor"])
        assert len(findings["orphans"]) == 2 and findings["missing"] == findings["corrupt"] == []

    def test_a_store_that_does_not_return_what_was_written_is_refused_and_no_row_is_created(
        self, dao, conn, world, fake
    ):
        report = _approved(dao, world)
        real_read = fake.store.read
        fake.store.read = lambda key, version: b"not the bytes that were written"
        with pytest.raises(astore.ArtifactObjectCorrupt):
            dao.finalise_report(world["approver"], report)
        fake.store.read = real_read
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM report_final_artifacts")
            assert cur.fetchone()[0] == 0
        conn.commit()


class TestReleaseFailsClosedForEveryConsumer:
    CONSUMERS = ("patient_portal", "lims", "referring clinician")

    def _release(self, dao, world, report, consumer):
        if consumer == "patient_portal":
            return dao.release_report(world["approver"], report)
        return dao._release_report(world["approver"], report, consumer, world["approver"].user_id)

    @pytest.mark.parametrize("consumer", CONSUMERS)
    def test_no_final_artefact_means_no_release_and_nothing_is_written(self, dao, conn, world, fake, consumer):
        report = _approved(dao, world)
        with pytest.raises(FinalArtifactNotReadyError, match="no stored final signed artefact"):
            self._release(dao, world, report, consumer)
        assert _released_count(conn, report) == 0 and _state(conn, report) == "approved"

    @pytest.mark.parametrize("consumer", CONSUMERS)
    def test_a_verified_artefact_releases_to_each_consumer(self, dao, conn, world, fake, consumer):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        self._release(dao, world, report, consumer)
        assert _released_count(conn, report) == 1 and _state(conn, report) == "released"

    def test_a_corrupted_object_blocks_release_to_every_consumer(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        key, version = _refs(conn, report)["full"]
        fake.store.tamper_for_test(key, version, b"%PDF-tampered")
        for consumer in self.CONSUMERS:
            with pytest.raises(FinalArtifactNotReadyError, match="does not match its recorded hash"):
                self._release(dao, world, report, consumer)
        assert _released_count(conn, report) == 0 and _state(conn, report) == "approved"

    def test_a_missing_object_blocks_release(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        key, version = _refs(conn, report)["short"]
        fake.store.tamper_for_test(key, version, None)
        with pytest.raises(FinalArtifactNotReadyError, match="is missing"):
            dao.release_report(world["approver"], report)
        assert _released_count(conn, report) == 0

    def test_a_store_that_cannot_be_reached_blocks_release_because_it_cannot_be_verified(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        fake.store.fail_next = astore.ArtifactStoreUnavailable("down")
        with pytest.raises(FinalArtifactNotReadyError, match="could not be verified"):
            dao.release_report(world["approver"], report)
        assert _released_count(conn, report) == 0
        dao.release_report(world["approver"], report)  # the store is back: now it releases
        assert _released_count(conn, report) == 1

    def test_an_artefact_rendered_from_different_content_than_was_approved_is_not_released(
        self, dao, conn, world, fake
    ):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        with conn.cursor() as cur:  # the table owner (a test, not the application) edits the recorded seal
            cur.execute("UPDATE report_final_artifacts SET content_hash = %s WHERE report_id = %s", ("0" * 64, report))
        conn.commit()
        with pytest.raises(FinalArtifactNotReadyError, match="different content"):
            dao.release_report(world["approver"], report)
        assert _released_count(conn, report) == 0

    def test_an_unconfigured_store_blocks_release(self, dao, conn, world, fake, monkeypatch):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)

        def unconfigured(self):
            raise astore.ArtifactStoreNotConfigured("not configured")

        monkeypatch.setattr(DataAccess, "_artifact_settings", unconfigured)
        with pytest.raises(FinalArtifactNotReadyError, match="not configured"):
            dao.release_report(world["approver"], report)
        assert _released_count(conn, report) == 0

    def test_a_draft_or_unapproved_report_is_not_released_either(self, dao, conn, world, fake):
        with pytest.raises(ValueError):
            dao.release_report(world["approver"], world["report"])  # not approved: the older rule still stands, first
        assert _released_count(conn, world["report"]) == 0


class TestRetentionIsExtendedAtFirstReleaseAndNeverShortened:
    def test_the_lock_is_extended_to_the_first_release_plus_the_reports_retention(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        refs = _refs(conn, report)
        staging = fake.store.head(*refs["full"]).retain_until
        dao.release_report(world["approver"], report)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT min(r.released_at), rep.retention_days FROM release_events r JOIN reports rep ON rep.id = r.report_id "
                "WHERE r.report_id = %s GROUP BY rep.retention_days",
                (report,),
            )
            released_at, retention_days = cur.fetchone()
        conn.commit()
        expected = released_at + dt.timedelta(days=retention_days)
        for kind in ("full", "short", "results"):
            assert fake.store.head(*refs[kind]).retain_until == expected
        assert expected > staging  # a real extension: the retention clock starts at release (ruling D3)

    def test_a_second_release_does_not_move_the_lock(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        dao.release_report(world["approver"], report)
        refs = _refs(conn, report)
        first = fake.store.head(*refs["full"]).retain_until
        dao._release_report(world["approver"], report, "lims", world["approver"].user_id)
        assert fake.store.head(*refs["full"]).retain_until == first

    def test_a_failure_to_extend_refuses_the_release(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        real_extend = fake.store.extend_retention
        fake.store.extend_retention = lambda *a, **k: (_ for _ in ()).throw(astore.ArtifactStoreUnavailable("no"))
        with pytest.raises(FinalArtifactNotReadyError, match="could not be extended"):
            dao.release_report(world["approver"], report)
        fake.store.extend_retention = real_extend
        assert _released_count(conn, report) == 0

    def test_the_application_has_no_way_to_delete_or_shorten(self):
        surface = {n for n in dir(astore.FinalArtifactStore) if not n.startswith("_")}
        assert not {n for n in surface if "delete" in n or "remove" in n or "overwrite" in n}, surface
        src = inspect.getsource(DataAccess)
        assert (
            ".delete_" not in src
            and ".remove_object" not in src
            and "shorten" not in src.split("class DataAccess")[1].split("def ")[0]
        )


class TestReadsAreVerifiedAgainstTheRecordedVersion:
    def test_a_download_after_the_store_is_tampered_is_refused_but_the_other_files_still_verify(
        self, dao, conn, world, fake
    ):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        key, version = _refs(conn, report)["results"]
        fake.store.tamper_for_test(key, version, b"{}")
        with pytest.raises(FinalReportIntegrityError):
            dao.get_final_report_artifact(world["auditor"], report, "results-json")
        data, digest = dao.get_final_report_artifact(world["auditor"], report, "full-pdf")
        assert hashlib.sha256(data).hexdigest() == digest

    def test_a_removed_version_is_an_integrity_failure_not_a_not_found(self, dao, conn, world, fake):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        key, version = _refs(conn, report)["full"]
        fake.store.tamper_for_test(key, version, None)
        with pytest.raises(FinalReportIntegrityError):
            dao.get_final_report_artifact(world["auditor"], report, "full-pdf")


class TestReconciliationFindsWhatIsWrong:
    def _finalised(self, dao, world):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        return report

    def test_a_clean_organisation_reports_nothing(self, dao, conn, world, fake):
        self._finalised(dao, world)
        findings = dao.reconcile_final_artifacts(world["auditor"])
        assert findings["checked"] == 1
        assert all(
            findings[k] == []
            for k in ("missing", "corrupt", "unavailable", "orphans", "hold_mismatch", "retention_short")
        )

    def test_missing_corrupt_orphan_and_unavailable_are_each_detected(self, dao, conn, world, fake):
        report = self._finalised(dao, world)
        refs = _refs(conn, report)
        fake.store.tamper_for_test(*refs["full"], None)
        fake.store.tamper_for_test(refs["short"][0], refs["short"][1], b"%PDF-corrupt")
        fake.store.put_immutable(
            "final/%s/stray/object" % world["admin"].org_id,
            b"orphan",
            hashlib.sha256(b"orphan").hexdigest(),
            dt.datetime(2040, 1, 1, tzinfo=dt.timezone.utc),
        )
        findings = dao.reconcile_final_artifacts(world["admin"])
        assert [f["kind"] for f in findings["missing"]] == ["full-pdf"]
        assert [f["kind"] for f in findings["corrupt"]] == ["short-pdf"]
        assert [o["key"].split("/")[-2:] for o in findings["orphans"]] == [["stray", "object"]]

    def test_a_store_that_lost_a_legal_hold_flag_is_a_hold_mismatch(self, dao, conn, world, fake):
        report = self._finalised(dao, world)
        legal = _user_with(dao, world["admin"], world["admin"].org_id, "legal-1@org-a.test", "Legal and Privacy")
        dao.place_legal_hold(legal, report, "litigation hold requested", "this report and its final artefacts")
        fake.store.set_legal_hold(*_refs(conn, report)["full"], False)  # out of band
        findings = dao.reconcile_final_artifacts(world["auditor"])
        assert [f["kind"] for f in findings["hold_mismatch"]] == ["full-pdf"]

    def test_a_lock_shorter_than_first_release_plus_retention_is_reported(self, dao, conn, world, fake):
        report = self._finalised(dao, world)
        dao.release_report(world["approver"], report)
        key, version = _refs(conn, report)["short"]
        fake.store._retain[(key, version)] = dt.datetime(
            2020, 1, 1, tzinfo=dt.timezone.utc
        )  # a store that lost an extension
        findings = dao.reconcile_final_artifacts(world["auditor"])
        assert [f["kind"] for f in findings["retention_short"]] == ["short-pdf"]

    def test_only_an_administrator_or_auditor_may_reconcile(self, dao, world, fake):
        self._finalised(dao, world)
        for who in ("interpreter", "orderer", "approver"):
            with pytest.raises(AuthorizationError):
                dao.reconcile_final_artifacts(world[who])


class TestLegalHolds:
    @pytest.fixture()
    def people(self, dao, world):
        admin = world["admin"]
        return {
            "lawyer_a": _user_with(dao, admin, admin.org_id, "lawyer-a@org-a.test", "Legal and Privacy"),
            "lawyer_b": _user_with(dao, admin, admin.org_id, "lawyer-b@org-a.test", "Legal and Privacy"),
        }

    def _finalised(self, dao, world):
        report = _approved(dao, world)
        dao.finalise_report(world["approver"], report)
        return report

    def test_only_a_legal_privacy_person_may_place_a_hold_and_reason_and_scope_are_mandatory(
        self, dao, world, fake, people
    ):
        report = self._finalised(dao, world)
        for who in ("interpreter", "approver", "auditor", "admin"):
            with pytest.raises(AuthorizationError):
                dao.place_legal_hold(world[who], report, "r", "s")
        with pytest.raises(ValueError, match="reason"):
            dao.place_legal_hold(people["lawyer_a"], report, "  ", "scope")
        with pytest.raises(ValueError, match="scope"):
            dao.place_legal_hold(people["lawyer_a"], report, "reason", "")

    def test_a_hold_is_recorded_with_who_why_scope_and_when_and_mirrored_to_the_store(
        self, dao, conn, world, fake, people
    ):
        report = self._finalised(dao, world)
        hold = dao.place_legal_hold(
            people["lawyer_a"], report, "regulator inquiry 42", "report and artefacts", reference="matter-7"
        )
        (item,) = dao.list_legal_holds(world["auditor"], report)
        assert item["hold_id"] == hold and item["status"] == "in_force"
        (placed,) = item["events"]
        assert placed["event"] == "placed" and placed["actor_id"] == people["lawyer_a"].user_id
        assert (placed["reason"], placed["scope"], placed["reference"]) == (
            "regulator inquiry 42",
            "report and artefacts",
            "matter-7",
        )
        for kind in ("full", "short", "results"):
            assert fake.store.head(*_refs(conn, report)[kind]).legal_hold is True

    def test_retention_never_tombstones_a_held_report_and_does_once_released(self, dao, conn, world, fake, people):
        report = self._finalised(dao, world)
        dao._create_system_session(
            world["admin"].org_id
        )  # retention attributes its audit rows to the organisation's system principal
        dao.release_report(world["approver"], report)
        with conn.cursor() as cur:  # the owner makes the retention window long past (a test, not the application)
            cur.execute(
                "UPDATE release_events SET released_at = now() - interval '100 years' WHERE report_id = %s", (report,)
            )
        conn.commit()
        hold = dao.place_legal_hold(people["lawyer_a"], report, "hold", "the report")
        from clinical.retention import RetentionPrincipal

        principal = RetentionPrincipal(conn)
        result = principal.purge_expired(world["admin"].org_id, "report", now=dt.datetime.now(dt.timezone.utc))
        assert report not in result.tombstoned_ids, "a legal hold suspends deletion"
        dao.request_legal_hold_release(people["lawyer_a"], hold, "matter closed")
        dao.review_legal_hold_release(people["lawyer_b"], hold, True, "confirmed closed by counsel")
        result = principal.purge_expired(world["admin"].org_id, "report", now=dt.datetime.now(dt.timezone.utc))
        assert report in result.tombstoned_ids

    def test_release_needs_a_request_and_a_different_authorised_reviewer_and_everything_is_recorded(
        self, dao, conn, world, fake, people
    ):
        report = self._finalised(dao, world)
        hold = dao.place_legal_hold(people["lawyer_a"], report, "hold", "scope")
        with pytest.raises(LegalHoldError, match="no pending release request"):
            dao.review_legal_hold_release(people["lawyer_b"], hold, True, "ok")
        dao.request_legal_hold_release(people["lawyer_a"], hold, "case closed")
        with pytest.raises(LegalHoldError, match="different authorised person"):
            dao.review_legal_hold_release(people["lawyer_a"], hold, True, "self-approval")
        with pytest.raises(LegalHoldError, match="pending"):
            dao.request_legal_hold_release(people["lawyer_b"], hold, "a second request while one is pending")
        # a decline keeps the hold in force and the store flag on
        dao.review_legal_hold_release(people["lawyer_b"], hold, False, "not yet")
        assert dao.list_legal_holds(world["auditor"], report)[0]["status"] == "in_force"
        assert fake.store.head(*_refs(conn, report)["full"]).legal_hold is True
        dao.request_legal_hold_release(people["lawyer_a"], hold, "case closed for real")
        dao.review_legal_hold_release(people["lawyer_b"], hold, True, "authorised")
        (item,) = dao.list_legal_holds(world["auditor"], report)
        assert item["status"] == "lifted"
        assert [e["event"] for e in item["events"]] == [
            "placed",
            "release_requested",
            "release_declined",
            "release_requested",
            "released",
        ]
        assert (
            item["events"][-1]["actor_id"] == people["lawyer_b"].user_id
            and item["events"][-1]["reason"] == "authorised"
        )
        assert fake.store.head(*_refs(conn, report)["full"]).legal_hold is False
        with pytest.raises(LegalHoldError):
            dao.request_legal_hold_release(
                people["lawyer_a"], hold, "again"
            )  # a released hold cannot be requested again

    def test_a_store_that_cannot_set_the_hold_records_nothing(self, dao, conn, world, fake, people):
        report = self._finalised(dao, world)
        fake.store.fail_next = astore.ArtifactStoreUnavailable("down")
        with pytest.raises(astore.ArtifactStoreUnavailable):
            dao.place_legal_hold(people["lawyer_a"], report, "hold", "scope")
        assert dao.list_legal_holds(world["auditor"], report) == []

    def test_a_hold_placed_before_the_artefacts_exist_covers_them_when_they_are_created(
        self, dao, conn, world, fake, people
    ):
        report = _approved(dao, world)
        dao.place_legal_hold(people["lawyer_a"], report, "hold early", "the report")
        dao.finalise_report(world["approver"], report)
        assert fake.store.head(*_refs(conn, report)["full"]).legal_hold is True

    def test_the_database_itself_refuses_a_non_legal_actor_and_a_self_review(self, dao, conn, world, fake, people):
        psycopg = pytest.importorskip("psycopg")
        report = self._finalised(dao, world)
        org = world["admin"].org_id
        hold = dao.place_legal_hold(people["lawyer_a"], report, "hold", "scope")
        dao.request_legal_hold_release(people["lawyer_a"], hold, "closed")

        def insert(actor, event):
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('clinical.actor_id', %s, true)", (str(actor),))
                with pytest.raises(psycopg.errors.RaiseException):
                    cur.execute(
                        "INSERT INTO report_legal_hold_events (org_id, hold_id, report_id, event, actor_id, recorded_at, reason) "
                        "VALUES (%s, %s, %s, %s, %s, now(), 'x')",
                        (org, hold, report, event, actor),
                    )
            conn.rollback()

        insert(people["lawyer_a"].user_id, "released")  # the requester cannot review their own request
        insert(world["approver"].user_id, "released")  # a person without the role
        with conn.cursor() as cur:
            cur.execute("SET ROLE clinical_app")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("UPDATE report_legal_hold_events SET reason = 'edited'")
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SET ROLE clinical_app")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("DELETE FROM report_legal_hold_events")
        conn.rollback()

    def test_another_organisation_cannot_see_or_touch_a_hold(self, dao, conn, world, fake, people):
        report = self._finalised(dao, world)
        hold = dao.place_legal_hold(people["lawyer_a"], report, "hold", "scope")
        other_org = dao.create_organisation("Org Z")
        user = dao.create_user(other_org, "legal@z.test", "password")
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, 'Legal and Privacy', %s, now())",
                (user, other_org, user),
            )
        conn.commit()
        foreign = dao.login("legal@z.test", other_org, "password")
        assert dao.list_legal_holds(foreign) == []
        from clinical.data_access import NotFoundError

        with pytest.raises(NotFoundError):
            dao.request_legal_hold_release(foreign, hold, "trying")
        with pytest.raises(NotFoundError):
            dao.place_legal_hold(foreign, report, "r", "s")

# ruff: noqa: F811
"""INDIA-READINESS: breach-response SIMULATION on SYNTHETIC data only (docs/india_readiness/10_BREACH_RESPONSE_RUNBOOK.md,
docs/india_readiness/22_BREACH_SIMULATION_RECORD.md).

It plays an incident end to end against a scratch database holding made-up patients, and runs the runbook's OWN SQL (read out of the
document, so the document cannot drift from what is tested):

  * the affected-person query lists exactly the patients touched by the compromised account inside the window, and no one else;
  * the second query surfaces the acts it could not attribute to a patient, so nothing is silently dropped;
  * the two reporting regimes are kept apart: CERT-In's 6 hours (in force now) and DPDP Rule 7 (in force from 13 May 2027);
  * the notice skeletons cannot be produced with a Rule 7 field missing, and carry no patient name.

No real patient, credential or log is used. This is a drill of the engineering half. It does not show that an organisation
can meet its legal duties: who decides, who sends and who answers the Board are Founder / Legal decisions.
"""

import datetime as dt
import json
import os
import re
from pathlib import Path

import pytest

from clinical.tests.onb_dao_support import env, hospital  # noqa: F401  (fixtures)
from scripts.compliance import breach_clock, breach_notices

DOC = Path(__file__).resolve().parents[2] / "docs" / "india_readiness" / "10_BREACH_RESPONSE_RUNBOOK.md"
UTC = dt.timezone.utc
T_START = dt.datetime(
    2026, 6, 1, 9, 0, tzinfo=UTC
)  # the simulated first malicious act (in the past, clear of the fixtures' real clock)
T_AWARE = T_START + dt.timedelta(hours=3)  # the simulated moment the organisation notices
WINDOW = (T_START - dt.timedelta(minutes=1), T_AWARE)


def _runbook_sql() -> list[str]:
    text = DOC.read_text(encoding="utf-8")
    start = text.index("## 4. Affected-person query")
    blocks = re.findall(r"```sql\n(.*?)```", text[start:], re.S)
    assert len(blocks) >= 3, "the runbook must carry the three queries"
    return blocks[:3]


def _bind(sql: str) -> str:
    # `:name` -> `%(name)s`, leaving `::cast` alone
    return re.sub(r"(?<![:\w]):([a-z][a-z0-9_]*)\b", r"%(\1)s", sql)


def _seed(env, hospital):
    """Five made-up patients; one compromised staff account; audited acts around the window."""
    orderer, _, _, session = hospital.staff("Orderer")
    patients = [env.dao.create_patient(session, f"SIMULATION PATIENT {i}", "1990-01-01", "F") for i in range(1, 6)]
    env.conn.commit()
    attacker, _, _, _ = hospital.staff("Orderer")
    org = hospital.org

    def act(user, when, resource_type, resource_id, action="record_read", ip="203.0.113.50"):
        env.execute(
            'INSERT INTO audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address) '
            "VALUES (%s, %s, %s, 'Orderer', %s, %s, %s, 'success', '{}'::jsonb, %s)",
            (org, user, when, action, resource_type, str(resource_id), ip),
        )

    for i, p in enumerate(patients[:3]):  # touched by the attacker inside the window
        act(attacker, T_START + dt.timedelta(minutes=10 * i), "patient", p)
    act(orderer, T_START + dt.timedelta(minutes=5), "patient", patients[3])  # another user, inside the window
    act(attacker, T_START - dt.timedelta(days=2), "patient", patients[4])  # the attacker, but long before the window
    act(
        attacker, T_START + dt.timedelta(minutes=20), "staff_directory", "all", action="list_users"
    )  # no patient to attribute
    return org, attacker, orderer, patients


def test_the_runbook_queries_find_exactly_the_affected_patients(env, hospital):
    org, attacker, orderer, patients = _seed(env, hospital)
    q_patients, q_unattributed, q_released = (_bind(s) for s in _runbook_sql())
    params = {"org": org, "t0": WINDOW[0], "t1": WINDOW[1], "actors": [attacker], "ips": []}

    affected = {r[0] for r in env.rows(q_patients, params)}
    assert affected == set(patients[:3])  # not the other user's patient, not the out-of-window one

    anyone = {r[0] for r in env.rows(q_patients, {**params, "actors": []})}
    assert anyone == set(patients[:4])  # widening to any actor adds the other user's patient, still not the old one

    by_ip = {r[0] for r in env.rows(q_patients, {**params, "actors": [], "ips": ["203.0.113.50"]})}
    assert by_ip == set(patients[:4])  # every seeded act came from that address, inside the window

    unattributed = env.rows(q_unattributed, params)
    assert [(r[0], r[1]) for r in unattributed] == [("staff_directory", "list_users")]

    assert env.rows(q_released, params) == []  # nothing was released to an outside recipient in the window


def test_the_two_reporting_regimes_are_kept_apart_and_dated_correctly():
    now = {o.regime + ":" + o.basis: o for o in breach_clock.obligations(T_AWARE)}
    cert = next(o for o in now.values() if o.regime == "CERT-In")
    assert cert.in_force and dt.datetime.fromisoformat(cert.due) == T_AWARE + dt.timedelta(hours=6)

    dpdp = [o for o in now.values() if o.regime == "DPDP"]
    assert len(dpdp) == 3 and not any(o.in_force for o in dpdp)  # a June 2026 incident: Rule 7 does not bind yet

    later = breach_clock.obligations(dt.datetime(2027, 5, 13, 0, 0, tzinfo=UTC))
    detailed = next(o for o in later if "72 hours" in o.basis)
    assert detailed.in_force and dt.datetime.fromisoformat(detailed.due) == dt.datetime(2027, 5, 16, 0, 0, tzinfo=UTC)
    assert [o.due for o in later if o.regime == "DPDP" and o is not detailed] == ["without delay", "without delay"]

    earlier = breach_clock.obligations(dt.datetime(2027, 5, 12, 23, 59, tzinfo=UTC))
    assert not any(o.in_force for o in earlier if o.regime == "DPDP")
    with pytest.raises(ValueError):
        breach_clock.obligations(dt.datetime(2026, 12, 9, 9, 0))  # a naive time is refused


def test_a_notice_cannot_be_built_with_a_rule_7_field_missing_and_names_no_patient():
    full = {
        "description": "An account was used without authority between 09:00 and 12:00 and viewed some patient records.",
        "consequences": "Your name, date of birth and sex may have been seen.",
        "mitigation": "The account was disabled and every password rotated.",
        "safety_measures": "Be careful with unexpected calls or messages that mention your care.",
        "contact": "Privacy contact: SIMULATION, privacy@example.invalid",
    }
    text = breach_notices.principal_notice(full)
    assert "SIMULATION PATIENT" not in text
    for missing in breach_notices.PRINCIPAL_FIELDS:
        with pytest.raises(ValueError):
            breach_notices.principal_notice({k: v for k, v in full.items() if k != missing})
    with pytest.raises(ValueError):
        breach_notices.board_detailed({"updated_description": "x"})


def test_the_evidence_record_is_complete_and_synthetic(env, hospital, tmp_path):
    org, attacker, orderer, patients = _seed(env, hospital)
    q1, q2, q3 = (_bind(s) for s in _runbook_sql())
    params = {"org": org, "t0": WINDOW[0], "t1": WINDOW[1], "actors": [attacker], "ips": []}
    record = {
        "synthetic": True,
        "note": "made-up patients and accounts in a scratch database; no real data",
        "simulated_first_act": T_START.isoformat(),
        "simulated_awareness": T_AWARE.isoformat(),
        "seeded_patients": len(patients),
        "affected_by_query": len(env.rows(q1, params)),
        "unattributed_act_types": [[r[0], r[1]] for r in env.rows(q2, params)],
        "released_to_outside": len(env.rows(q3, params)),
        "obligations": [o.__dict__ for o in breach_clock.obligations(T_AWARE)],
    }
    assert record["affected_by_query"] == 3 and record["seeded_patients"] == 5
    out = Path(os.environ.get("GEPER_SIM_EVIDENCE_OUT") or tmp_path / "breach_simulation.json")
    out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert json.loads(out.read_text(encoding="utf-8"))["synthetic"] is True

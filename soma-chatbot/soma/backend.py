"""Read-only client for the GEPER clinical API.

It acts only inside the logged-in user's own session, so the backend's roles,
organisation scoping, consent checks and audit trail all still apply. The only
POST it makes is the login. Nothing it receives is written to disk here.
"""
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

from . import SomaError
from .variants import canonical_assembly, canonical_chrom, variant_key

# Report states whose content may be shown. A draft, returned, under-review or
# retracted report keeps the whole analysis withheld.
REVIEWED_STATES = frozenset({"approved", "released"})
SESSION_COOKIE = "clinical_session"
TIMEOUT = 30


# A hospital medical record number: letters, digits and . / - _ only. GEPER keeps
# it in `external_identifiers`, unique per organisation, which is what stops a
# patient being registered twice.
MRN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./_-]{0,63}$")


def is_patient_uuid(value):
    try:
        uuid.UUID(str(value).strip())
        return True
    except ValueError:
        return False


def is_loopback(url):
    return urlsplit(url).hostname in ("localhost", "127.0.0.1", "::1")


def _uuid(value, label):
    try:
        return str(uuid.UUID(str(value).strip()))
    except ValueError:
        raise SomaError(f"{label} must be a UUID, for example 123e4567-e89b-12d3-a456-426614174000.")


@dataclass
class Analysis:
    interpretation_id: str
    assembly: str
    report_states: list
    variants: set = field(default_factory=set)
    not_assessed: set = field(default_factory=set)
    details: dict = field(default_factory=dict)  # variant -> gene, classification
    warnings: list = field(default_factory=list)
    limitations: list = field(default_factory=list)
    complete: bool = True
    source: str = "GEPER chromosome summary"


@dataclass
class Withheld:
    interpretation_id: str
    report_states: list
    reason: str


class GeperClient:
    def __init__(self, base_url):
        self.base_url = str(base_url).strip().rstrip("/")
        parts = urlsplit(self.base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise SomaError("The GEPER address must look like https://host or http://127.0.0.1:8000.")
        if parts.scheme != "https" and not is_loopback(self.base_url):
            raise SomaError("A GEPER server on another machine must use https.")
        self._http = requests.Session()
        # A local server must never be reached through a system proxy.
        self._http.trust_env = not is_loopback(self.base_url)
        self._token = None
        self._adopted = False

    def adopt(self, token):
        """Use a GEPER session that the staff app signed in. Soma never ends it (logout only forgets it)."""
        self._http.cookies.clear()
        self._token = token
        self._adopted = True

    @property
    def logged_in(self):
        return self._token is not None

    def session_token(self):
        """The GEPER session this client uses, for a call the person asked for (raising a support ticket)."""
        return self._token

    def _send(self, method, path, **kwargs):
        headers = kwargs.pop("headers", {})
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            return self._http.request(
                method, self.base_url + path, headers=headers,
                timeout=TIMEOUT, allow_redirects=False, **kwargs
            )
        except requests.Timeout:
            raise SomaError("GEPER did not answer in time.")
        except requests.RequestException:
            raise SomaError(f"Cannot reach GEPER at {self.base_url}. Is the server running?")

    def login(self, email, password, totp_code, org_id=None):
        body = {"email": email, "password": password, "totp_code": totp_code}
        if org_id:
            body["org_id"] = _uuid(org_id, "Organisation id")
        self._token = None
        self._http.cookies.clear()
        response = self._send("POST", "/auth/login", json=body)
        if response.status_code == 204:
            token = response.cookies.get(SESSION_COOKIE)
            self._http.cookies.clear()
            if not token:
                raise SomaError("GEPER accepted the login but returned no session.")
            self._token = token
            return
        if response.status_code == 409:
            try:
                organisations = [
                    {"org_id": str(o["org_id"]), "name": str(o["name"])}
                    for o in response.json()["organisations"]
                ]
            except (ValueError, KeyError, TypeError):
                organisations = []
            choices = "\n".join(f"  {o['org_id']}  {o['name']}" for o in organisations)
            raise SomaError(
                "Your account belongs to several organisations. Sign in again with one of these ids:\n" + choices,
                code="organisation_choice_required", organisations=organisations,
            )
        raise SomaError({
            401: "Sign-in failed. Check the email, password and authenticator code.",
            403: "This account must set up its authenticator code in GEPER before it can sign in.",
            429: "Too many sign-in attempts. Wait a minute and try again.",
        }.get(response.status_code, f"Sign-in failed (GEPER answered {response.status_code})."),
            code="geper_login_failed")

    def health(self):
        """Whether the GEPER server answers its liveness probe. Needs no sign-in."""
        try:
            response = self._http.get(self.base_url + "/healthz", timeout=5, allow_redirects=False)
        except requests.RequestException:
            return {"ok": False, "url": self.base_url, "message": f"GEPER is not reachable at {self.base_url}."}
        if response.status_code == 200:
            return {"ok": True, "url": self.base_url, "message": ""}
        return {"ok": False, "url": self.base_url, "message": f"GEPER answered {response.status_code}."}

    def logout(self):
        """End the GEPER session on the server, then forget it here.

        The local copy is cleared even if GEPER cannot be reached, so SOMA
        never keeps using a session the user asked to end.
        """
        token, self._token = self._token, None
        self._http.cookies.clear()
        if not token or self._adopted:
            return False
        try:
            response = self._http.request(
                "POST", self.base_url + "/auth/logout", headers={"Authorization": f"Bearer {token}"},
                timeout=TIMEOUT, allow_redirects=False,
            )
            return response.status_code in (204, 401)
        except requests.RequestException:
            return False

    def forget_session(self):
        """Clear the local session only (GEPER already ended it)."""
        self._token = None
        self._http.cookies.clear()

    def _get(self, path):
        return self._send_checked(path)

    def _send_checked(self, path, params=None):
        if not self._token:
            raise SomaError("You are not signed in to GEPER.", code="geper_login_required")
        response = self._send("GET", path, params=params)
        if response.status_code == 200:
            return response
        try:
            body = response.json()
            detail = body.get("detail") if isinstance(body, dict) else None
        except ValueError:
            body, detail = None, None
        detail = detail if isinstance(detail, str) else ""
        status = response.status_code
        if status == 401:
            self.forget_session()
            raise SomaError("Your GEPER session has expired. Sign in again.", code="geper_session_expired")
        if status == 403 and detail == "password_change_required":
            raise SomaError("GEPER requires you to change your password before you can continue. "
                            "Change it in GEPER, then sign in again.", code="password_change_required")
        if status == 403:
            raise SomaError(f"GEPER refused access: {detail or 'your role does not allow this.'}", code="geper_forbidden")
        if status == 404:
            raise SomaError("GEPER has no such record in your organisation.", code="geper_not_found")
        if status == 409:
            raise SomaError(f"GEPER reports a conflict: {detail or 'the record changed or is in another state.'}",
                            code=(body.get("code") if isinstance(body, dict) else None) or "geper_conflict")
        if status in (400, 422):
            raise SomaError(f"GEPER did not accept the request: {detail or 'invalid input.'}", code="geper_invalid")
        if status == 429:
            raise SomaError("GEPER is limiting requests. Wait a minute before trying again.", code="geper_throttled")
        if status >= 500:
            raise SomaError(f"GEPER had a server error ({status}). Try again later; nothing was changed.",
                            code="geper_server_error")
        raise SomaError(f"GEPER request failed ({status}). {detail}".strip(), code="geper_error")

    def _get_json(self, path):
        try:
            return self._get(path).json()
        except ValueError:
            raise SomaError("GEPER returned a response that is not JSON.")

    def patient_analyses(self, patient_id):
        patient_id = _uuid(patient_id, "Patient id")
        body = self._get_json(f"/clinic/patients/{patient_id}/genome/chromosomes")
        if not isinstance(body, dict) or not isinstance(body.get("analyses"), list):
            raise SomaError("GEPER's genome response has an unexpected shape. Update SOMA to match the backend.")
        return body["analyses"]

    def _patient_record(self, item):
        if not isinstance(item, dict) or not item.get("patient_id"):
            raise SomaError("GEPER's patient record has an unexpected shape. Update SOMA to match the backend.")
        return {
            "patient_id": _uuid(item["patient_id"], "Patient id"),
            "mrn": item.get("mrn"),
            "name": item.get("name"),
            "dob": item.get("dob"),
            "sex": item.get("sex"),
        }

    def patient_profile(self, patient_id):
        """Name, date of birth, sex and (when GEPER has it) MRN, to confirm identity.

        Returns None if this account may read genomes but not patient details.
        """
        patient_id = _uuid(patient_id, "Patient id")
        try:
            return self._patient_record(self._get_json(f"/clinic/patients/{patient_id}"))
        except SomaError as error:
            if error.code == "geper_forbidden":
                return None
            raise

    def _page(self, path, params, label):
        response = self._send_checked(path, params=params)
        try:
            body = response.json()
            items = body["items"]
            assert isinstance(items, list) and all(isinstance(i, dict) for i in items)
            return items, int(body.get("total", len(items)))
        except (ValueError, KeyError, TypeError, AssertionError):
            raise SomaError(f"GEPER's {label} have an unexpected shape. Update SOMA to match the backend.")

    def signing_identity(self):
        """The signed-in clinician's own printed identity, or None if GEPER has an incomplete record."""
        try:
            body = self._get_json("/auth/me/signing-identity")
        except SomaError as error:
            if error.code in ("incomplete_clinician_identity", "geper_forbidden"):
                return None
            raise
        if not isinstance(body, dict):
            return None
        return {k: body.get(k) for k in ("full_name", "registration_number", "hospital")}

    def search_patients(self, query, limit=20):
        """Patients whose NAME contains `query` (GEPER's own search). A name never identifies a patient."""
        query = " ".join(str(query or "").split())
        if not 2 <= len(query) <= 100:
            raise SomaError("Type 2 to 100 characters of the patient's name.", code="search_too_short")
        items, total = self._page("/clinic/patients", {"q": query, "limit": str(limit)}, "patients")
        return [self._patient_record(i) | {"disabled": bool(i.get("disabled"))} for i in items], total

    def patient_consents(self, patient_id):
        """The patient's consent records. `status` displays the row; it is not a processing decision."""
        patient_id = _uuid(patient_id, "Patient id")
        items, _ = self._page(f"/clinic/patients/{patient_id}/consents", {"limit": "50"}, "consents")
        keys = ("consent_id", "scope", "status", "recorded_at", "withdrawn_at", "superseded_by")
        return [{k: i.get(k) for k in keys} for i in items]

    def patient_orders(self, patient_id):
        patient_id = _uuid(patient_id, "Patient id")
        items, _ = self._page("/clinic/orders", {"patient_id": patient_id, "limit": "50"}, "orders")
        keys = ("order_id", "test_id", "state", "priority", "required_scope", "created_at", "placed_at", "cancelled_at")
        return [{k: i.get(k) for k in keys} for i in items]

    def find_patient_by_mrn(self, mrn):
        """The one patient of this organisation with this MRN.

        Expects GEPER to filter `GET /clinic/patients?mrn=...` and to include
        `mrn` in each patient. If the server ignores the filter, SOMA refuses
        rather than risk picking the wrong patient. Two or more matches are a
        duplicate record, which a person must resolve in GEPER.
        """
        mrn = str(mrn or "").strip()
        if not MRN_RE.match(mrn):
            raise SomaError("Enter an MRN (letters, digits, . / - _) or a GEPER patient UUID.", code="patient_required")
        response = self._send_checked("/clinic/patients", params={"mrn": mrn, "limit": "50"})
        try:
            items = response.json()["items"]
            assert isinstance(items, list)
        except (ValueError, KeyError, TypeError, AssertionError):
            raise SomaError("GEPER's patient list has an unexpected shape. Update SOMA to match the backend.")
        if any(not isinstance(i, dict) or "mrn" not in i for i in items) or any(i["mrn"] != mrn for i in items):
            raise SomaError(
                "This GEPER server cannot look patients up by MRN yet. Use the patient's GEPER UUID.",
                code="geper_mrn_unsupported",
            )
        matches = [self._patient_record(i) for i in items]
        if not matches:
            raise SomaError(f"GEPER has no patient with MRN {mrn} in your organisation.", code="geper_not_found")
        if len(matches) > 1:
            raise SomaError(
                f"GEPER has {len(matches)} patients with MRN {mrn}. That is a duplicate record. "
                "SOMA will not choose one: ask a GEPER administrator to resolve it, or use the patient's UUID.",
                code="duplicate_mrn", matches=matches,
            )
        return matches[0]

    def patient_overview(self, patient_id):
        """Analyses of one patient for display. Unreviewed ones show only their state."""
        overview = []
        for entry in self.patient_analyses(patient_id):
            states = list(entry.get("report_states") or [])
            reviewed = bool(states) and set(states) <= REVIEWED_STATES
            item = {
                "interpretation_id": str(entry.get("interpretation_id")),
                "report_states": states,
                "reviewed": reviewed,
                "created_at": entry.get("created_at"),
            }
            if reviewed and entry.get("status") == "ok":
                item["assembly"] = canonical_assembly(entry.get("assembly"))
                item["variant_count"] = sum(
                    (c.get("small_variants") or {}).get("count") or 0 for c in entry.get("chromosomes") or []
                )
            overview.append(item)
        return overview

    def reviewed_variants(self, patient_id):
        """Return (reviewed analyses, withheld analyses) for one patient.

        Variants are requested only for analyses whose every report is
        approved or released.
        """
        patient_id = _uuid(patient_id, "Patient id")
        reviewed, withheld, wanted = {}, [], {}
        try:
            for entry in self.patient_analyses(patient_id):
                key, states = entry["interpretation_id"], list(entry["report_states"])
                if not states or not set(states) <= REVIEWED_STATES:
                    withheld.append(Withheld(key, states, "Its report has not passed review."))
                    continue
                assembly = canonical_assembly(entry.get("assembly"))
                if entry.get("status") != "ok" or not assembly:
                    withheld.append(Withheld(key, states, entry.get("reason") or "The analysis is not readable."))
                    continue
                analysis = Analysis(
                    key, assembly, states,
                    warnings=list(entry.get("warnings", [])),
                    limitations=list(entry.get("limitations", [])),
                )
                analysis.complete = not (
                    entry.get("unmapped_variant_count") or entry.get("invalid_variant_count")
                )
                for chromosome in entry["chromosomes"]:
                    name, small = chromosome["name"], chromosome["small_variants"]
                    if small["status"] == "not_assessed":
                        analysis.not_assessed.add(name)
                        analysis.complete = False
                    if small["count"]:
                        wanted.setdefault(name, {})[key] = small["count"]
                reviewed[key] = analysis

            for name, expected in wanted.items():
                self._add_chromosome(patient_id, name, expected, reviewed)
        except (KeyError, TypeError, AttributeError):
            raise SomaError("GEPER's genome response has an unexpected shape. Update SOMA to match the backend.")
        return list(reviewed.values()), withheld

    def _add_chromosome(self, patient_id, name, expected, reviewed):
        body = self._get_json(f"/clinic/patients/{patient_id}/genome/chromosomes/{canonical_chrom(name)}")
        received = set()
        for entry in body["analyses"]:
            key = entry["interpretation_id"]
            if key not in expected:
                continue
            # A report can be retracted between the two requests.
            if not set(entry["report_states"]) <= REVIEWED_STATES or not entry["report_states"]:
                raise SomaError("A report's review state changed while reading. Run the command again.")
            variants = entry["chromosome"]["small_variants"]["variants"]
            if len(variants) != expected[key]:
                raise SomaError("GEPER's variant list changed while reading. Run the command again.")
            reviewed[key].variants.update(
                variant_key(v["chrom"], v["pos"], v["ref"], v["alt"]) for v in variants
            )
            received.add(key)
        if received != set(expected):
            raise SomaError("GEPER returned an incomplete variant list. Run the command again.")

    def final_report(self, patient_id, report_id):
        """The signed results of one reviewed report of this patient."""
        report_id = _uuid(report_id, "Report id")
        status = self._get_json(f"/review/reports/{report_id}")
        try:
            interpretation = status["interpretation_id"]
            state, retracted = status["state"], status["is_retracted"]
        except (KeyError, TypeError):
            raise SomaError("GEPER's report status has an unexpected shape.")
        if interpretation not in {a.get("interpretation_id") for a in self.patient_analyses(patient_id)}:
            raise SomaError("That report does not belong to the selected patient.")
        if retracted is not False:
            raise SomaError("That report has been retracted and cannot be used.")
        if state not in REVIEWED_STATES:
            raise SomaError(f"That report is '{state}'. Only approved or released reports can be used.")

        response = self._get(f"/review/reports/{report_id}/final-report/results-json")
        digest = hashlib.sha256(response.content).hexdigest()
        if response.headers.get("X-Content-SHA256", "").lower() != digest:
            raise SomaError("The downloaded report failed its integrity check and was discarded.")
        try:
            document = json.loads(response.content)
            analysis = Analysis(
                interpretation, canonical_assembly(document["assembly"]), [state],
                source=f"signed final report {report_id} (sha256 {digest})",
            )
            analysis.complete = document.get("run_complete") is True
            if not analysis.complete:
                analysis.warnings.append("The analysis run did not complete.")
            for item in document["variants"]:
                v = item["variant"]
                key = variant_key(v["chrom"], v["pos"], v["ref"], v["alt"])
                result = item.get("interpretation_result") or {}
                analysis.variants.add(key)
                analysis.details[key] = {
                    "gene": result.get("gene_symbol"),
                    "classification": result.get("acmg_classification"),
                }
        except (ValueError, KeyError, TypeError, AttributeError):
            raise SomaError("The final report's results file has an unexpected shape.")
        if not analysis.assembly:
            raise SomaError("The final report does not state a supported genome assembly.")
        return analysis

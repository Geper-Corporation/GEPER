"""Owner rule (Dec 13): when a reviewer's upheld disagreement changed a classification, the patient summary line says
"Your doctor is reviewing this result. Please discuss it with them." Research-use and panel withholding stay "unavailable",
and summaries sealed under template v1 stay servable."""

from clinical import patient_summary as ps

DOC = [("small_variant", "positive", "validated")]


def test_doctor_review_sentence_is_exact():
    assert ps.STATE_TEXT["doctor_review"] == "Your doctor is reviewing this result. Please discuss it with them."


def test_under_review_layer_uses_doctor_review_and_beats_withheld():
    body = ps.build_summary(DOC, under_doctor_review=("small_variant",), withheld=("small_variant",))
    item = next(i for i in body["items"] if i["analysis_type"] == "small_variant")
    assert item["state"] == "doctor_review"
    assert item["text"] == ps.STATE_TEXT["doctor_review"]
    assert ps.is_well_formed(body)


def test_withheld_alone_stays_unavailable():
    body = ps.build_summary(DOC, withheld=("small_variant",))
    item = next(i for i in body["items"] if i["analysis_type"] == "small_variant")
    assert item["state"] == "unavailable"


def test_v1_bodies_stay_valid_but_cannot_carry_new_state():
    body = ps.build_summary(DOC, withheld=("small_variant",))
    v1 = dict(body, template_version="patient-summary/1")
    assert ps.is_well_formed(v1)
    review = ps.build_summary(DOC, under_doctor_review=("small_variant",))
    assert not ps.is_well_formed(dict(review, template_version="patient-summary/1"))

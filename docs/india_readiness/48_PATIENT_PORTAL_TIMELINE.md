# 48. Patient portal: order timeline in plain words

`GET /portal/me/tests` now also returns, for each of the patient's own orders:

* `progress` - `current_stage`, `situation`, `message`, `attention` (`none`, `failed` or `cancelled`). Derived from the six existing stages alone by `describe_order_progress`. `message` is one of nine **fixed sentences** (`PORTAL_PROGRESS_MESSAGES`); no record's free text (a QC reason, a note, a name) can reach a patient through it.
* `sample_received_at` - when the first sample arrived (null until then).
* `qc_recorded_at` - when the last sample's QC verdict was recorded (null while any sample is pending).

Nothing existing changed: the stages, their values and every other field are as before (the exact-key pin in `test_w134_patient_status.py` was widened by these three keys, not loosened).

## Limits, stated
* Sample and analysis are never "in progress" in this platform (it does not observe them so), so the sentences say what comes next, not that it is running.
* There are no timestamps for analysis, review or report stages; none is invented.
* **The nine sentences are proposed default wording.** The hospital's clinical lead should approve them before any patient sees them. Changing a sentence changes nothing else.
* This exposes no findings, classifications or report content. A patient-readable report, a patient summary, and patient-initiated cancel or consent withdrawal are separate decisions and are not part of this change.

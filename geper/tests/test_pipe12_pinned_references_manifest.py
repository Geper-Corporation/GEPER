"""PIPE-12 follow-up: the four formerly mutable references are recorded in the manifest as immutable identifiers, with an honest evidence class.

What this pins (see docs/MODEL_CHECKPOINT_INTEGRITY.md, "Pinned references", and docs/review/PIPE12_AUTHENTICITY_ASSESSMENT.md):
  * every SpliceFormer / RNA-FM / SPiP / MMSplice artifact carries `provenance.pinned_reference` with source URL, an immutable
    identifier (40-hex commit, 40-hex HuggingFace revision, or the PyPI wheel SHA-256 plus exact version), retrieval date,
    `verification_method` and exactly one `evidence_class`;
  * the identifiers literally written below (an independent statement, not a re-import) equal what the loaders use;
  * NO artifact claims `publisher_authenticated`: nothing was verified against a publisher signature, and the validator refuses the
    claim without a `publisher_signature` record;
  * the validator rejects malformed or dishonest `pinned_reference` blocks (negative controls).

Nothing here touches the network.
"""

import copy

import pytest

from pipeline.models import checkpoint_integrity as integrity

# Independent statements of what was verified live on 2026-11-28 (git ls-remote / HuggingFace API / PyPI JSON API).
SPLICEFORMER_COMMIT = "24c0d2fef64bbd5cee3bd09222c432c97a0c9827"
RNA_FM_REVISION = "91d4a46d28d8054a7b429955e8fc0c253ba0afd6"
SPIP_COMMIT = "cae95fe0ee7a2602630b7a4eacbf7cfa0e1763f0"
MMSPLICE_VERSION = "2.4.0"
MMSPLICE_WHEEL_SHA256 = "d70a3a281b9433b89e6a8612cc2ca2611f54c35b90f46e16772b2868ec94b60a"
MMSPLICE_SDIST_SHA256 = "e467f5a96485afe1fbd01ab91dc22261df9c256fb67c4bc0d8fb38017b99c0ed"

SPIP_GITHUB_IDS = (
    "spip.model.RData",
    "spip.RefFiles.RData",
    "spip.dataRefSeqhg19.RData",
    "spip.dataRefSeqhg38.RData",
)
SPIP_SOURCEFORGE_IDS = ("spip.transcriptome_hg19.RData", "spip.transcriptome_hg38.RData")
SPLICEFORMER_IDS = tuple(f"spliceformer.transformer_encoder_40k_171022_{i}" for i in range(10))
RNA_FM_IDS = ("rna-fm.rna_fm_t12", "rna-fm.mrna_fm_t12")
MMSPLICE_IDS = tuple(
    f"mmsplice.{name}" for name in ("Acceptor.h5", "Donor.h5", "Exon.h5", "Intron3.h5", "Intron5.h5", "layers.py")
)

# artifact id -> (identifier_kind, identifier, evidence_class), as assessed in PIPE12_AUTHENTICITY_ASSESSMENT.md section 2.
EXPECTED = {}
EXPECTED.update({i: ("git_commit", SPLICEFORMER_COMMIT, "independently_cross_checked") for i in SPLICEFORMER_IDS})
EXPECTED.update({i: ("huggingface_revision", RNA_FM_REVISION, "same_origin_checksum") for i in RNA_FM_IDS})
EXPECTED.update({i: ("git_commit", SPIP_COMMIT, "same_origin_checksum") for i in SPIP_GITHUB_IDS})
EXPECTED.update({i: ("none_movable_download_url", None, "same_origin_checksum") for i in SPIP_SOURCEFORGE_IDS})
EXPECTED.update({i: ("pypi_wheel_sha256", MMSPLICE_WHEEL_SHA256, "independently_cross_checked") for i in MMSPLICE_IDS})


def _entries():
    return integrity.load_default_manifest()["artifacts"]


def _reference(artifact_id):
    return _entries()[artifact_id]["provenance"]["pinned_reference"]


@pytest.mark.parametrize("artifact_id", sorted(EXPECTED))
def test_each_of_the_four_families_records_an_immutable_identifier_a_date_a_method_and_one_evidence_class(artifact_id):
    kind, identifier, evidence_class = EXPECTED[artifact_id]
    reference = _reference(artifact_id)
    integrity.validate_pinned_reference(artifact_id, reference)
    assert reference["identifier_kind"] == kind
    assert reference["identifier"] == identifier
    assert reference["evidence_class"] == evidence_class
    assert reference["source_url"].startswith("https://")
    # SpliceFormer moved to its MIT-licence commit on 2026-12-14 (same bytes); the others were retrieved on 2026-11-28.
    assert reference["retrieved_on"] == ("2026-12-14" if artifact_id.startswith("spliceformer.") else "2026-11-28")
    assert len(reference["verification_method"]) > 80  # a real description, not a placeholder


def test_the_expected_table_covers_exactly_the_artifacts_of_the_four_families():
    family_prefixes = ("spliceformer.", "rna-fm.", "spip.", "mmsplice.")
    in_manifest = {a for a in _entries() if a.startswith(family_prefixes)}
    assert in_manifest == set(EXPECTED), "a new artifact of these families needs a pinned_reference (and an entry here)"


def test_no_artifact_in_the_manifest_claims_publisher_authenticity():
    """No publisher signature or attestation was verified for any artifact; the manifest must not claim one."""
    for artifact_id, entry in _entries().items():
        reference = entry["provenance"].get("pinned_reference") or {}
        assert reference.get("evidence_class") != "publisher_authenticated", artifact_id
        assert "publisher_signature" not in reference, artifact_id


def test_the_github_and_huggingface_source_urls_name_the_immutable_identifier_not_a_branch_or_tag():
    for artifact_id in SPLICEFORMER_IDS + SPIP_GITHUB_IDS + RNA_FM_IDS:
        entry = _entries()[artifact_id]
        identifier = entry["provenance"]["pinned_reference"]["identifier"]
        for url in (entry["source_url"], entry["provenance"]["pinned_reference"]["source_url"]):
            assert f"/{identifier}/" in url, (artifact_id, url)
            for movable in ("/master/", "/main/", "/HEAD/", "/v1.0.0/"):
                assert movable not in url, (artifact_id, url)


def test_the_mmsplice_reference_records_exact_version_wheel_hash_and_the_sdist_hash():
    for artifact_id in MMSPLICE_IDS:
        reference = _reference(artifact_id)
        assert reference["version"] == MMSPLICE_VERSION
        assert reference["identifier"] == MMSPLICE_WHEEL_SHA256
        assert reference["sdist_sha256"] == MMSPLICE_SDIST_SHA256
        assert reference["requirement_line"] == f"mmsplice=={MMSPLICE_VERSION} --hash=sha256:{MMSPLICE_WHEEL_SHA256}"


def test_the_sourceforge_transcriptomes_are_recorded_as_having_no_immutable_identifier():
    for artifact_id in SPIP_SOURCEFORGE_IDS:
        reference = _reference(artifact_id)
        assert reference["identifier"] is None
        assert reference["identifier_kind"] == "none_movable_download_url"
        assert reference["evidence_class"] == "same_origin_checksum"
        assert "NOT pinned" in reference["verification_method"]


# ------------------------------------------------------------------------------------------------------------- negative controls


def _good_reference():
    return copy.deepcopy(_reference("spip.model.RData"))


def test_the_shipped_manifest_validates_with_the_extended_validator():
    integrity.validate_manifest(integrity.load_default_manifest())


@pytest.mark.parametrize(
    "mutation",
    [
        {"evidence_class": "trusted"},
        {"evidence_class": None},
        {"evidence_class": "publisher_authenticated"},  # claimed without a publisher_signature record
        {"identifier": "v1.0.0"},
        {"identifier": "master"},
        {"identifier": "cae95fe"},  # abbreviated
        {"identifier": SPIP_COMMIT.upper()},
        {"identifier": SPIP_COMMIT + "0"},
        {"identifier": None},
        {"identifier_kind": "git_tag"},
        {"verification_method": ""},
        {"verification_method": None},
        {"source_url": ""},
        {"retrieved_on": "28-11-2026"},
        {"retrieved_on": None},
    ],
)
def test_the_validator_refuses_a_malformed_or_dishonest_pinned_reference(mutation):
    reference = _good_reference()
    reference.update(mutation)
    with pytest.raises(integrity.CheckpointManifestError):
        integrity.validate_pinned_reference("spip.model.RData", reference)


def test_publisher_authenticated_is_accepted_only_with_a_complete_signature_record():
    reference = _good_reference()
    reference["evidence_class"] = "publisher_authenticated"
    reference["publisher_signature"] = {"signer": "someone", "tool": "cosign", "verified_on": "2026-11-28"}
    integrity.validate_pinned_reference("x", reference)  # a verified signature record is the only way in
    reference["publisher_signature"] = {"signer": "someone"}
    with pytest.raises(integrity.CheckpointManifestError):
        integrity.validate_pinned_reference("x", reference)


def test_a_pypi_reference_needs_a_64_hex_wheel_hash_and_a_version_and_a_none_reference_must_have_no_identifier():
    reference = copy.deepcopy(_reference("mmsplice.layers.py"))
    for broken in ({"identifier": "d70a3a28"}, {"version": ""}, {"version": None}):
        candidate = {**reference, **broken}
        with pytest.raises(integrity.CheckpointManifestError):
            integrity.validate_pinned_reference("mmsplice.layers.py", candidate)
    sourceforge = copy.deepcopy(_reference("spip.transcriptome_hg19.RData"))
    sourceforge["identifier"] = SPIP_COMMIT
    with pytest.raises(integrity.CheckpointManifestError):
        integrity.validate_pinned_reference("spip.transcriptome_hg19.RData", sourceforge)


def test_validate_entry_runs_the_pinned_reference_check_so_a_bad_block_blocks_loading():
    entry = copy.deepcopy(_entries()["spip.model.RData"])
    entry["provenance"]["pinned_reference"]["identifier"] = "master"
    with pytest.raises(integrity.CheckpointManifestError):
        integrity.validate_entry("spip.model.RData", entry)


def test_an_entry_without_a_pinned_reference_block_still_validates_for_the_other_families():
    entry = copy.deepcopy(_entries()["spip.model.RData"])
    del entry["provenance"]["pinned_reference"]
    integrity.validate_entry("spip.model.RData", entry)


# ------------------------------------------------------------------------------------------------------ require_approved_reference


@pytest.mark.parametrize(
    "bad",
    [
        "v1.0.0",
        "main",
        "master",
        "HEAD",
        "",
        "24c0d2f",
        "2c225dc23794007d7fc0db6b710b5addf2330303",
        SPLICEFORMER_COMMIT.upper(),
        "g" * 40,
        "a" * 40,
        None,
        5,
        b"x" * 40,
    ],
)
def test_require_approved_reference_refuses_tags_branches_abbreviations_other_commits_and_non_strings(bad):
    with pytest.raises(integrity.CheckpointReferenceNotApprovedError):
        integrity.require_approved_reference(bad, {SPLICEFORMER_COMMIT}, what="test")


def test_require_approved_reference_accepts_exactly_the_approved_commit_and_is_a_model_load_error():
    assert (
        integrity.require_approved_reference(SPLICEFORMER_COMMIT, {SPLICEFORMER_COMMIT}, what="test")
        == SPLICEFORMER_COMMIT
    )
    from utils.exceptions import ModelLoadError

    assert issubclass(integrity.CheckpointReferenceNotApprovedError, ModelLoadError)
    assert issubclass(integrity.CheckpointReferenceNotApprovedError, integrity.CheckpointIntegrityError)

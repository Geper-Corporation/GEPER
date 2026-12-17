"""
Loader for the official Spliceformer model + one pretrained checkpoint.

Distinct from `pipeline.models.cache.WeightCache` (the generic
on-disk-weight-file cache every plugin shares) the same way
`pipeline/models/mmsplice/loader.py` is distinct from
`pipeline/models/mmsplice/cache.py`: this module is about
*constructing the model and getting weights into it*; `cache.py`
(reused here, not reimplemented) is about *where the downloaded
weight file lives on disk*.
"""

from pathlib import Path

import torch

from pipeline.models import checkpoint_integrity as integrity
from utils.logger import get_logger

logger = get_logger(__name__)

# The v1.0.0 release, kept as a HUMAN LABEL ONLY. It names the
# Zenodo-archived release (DOI 10.5281/zenodo.14019451), which is worth
# recording, but it is NOT what the download resolves through -- see below.
DEFAULT_SOURCE_TAG = "v1.0.0"

# The COMMIT the v1.0.0 tag named when this was pinned, and what every
# download actually resolves through.
#
# *** THIS USED TO BE THE TAG ITSELF, WITH A COMMENT CLAIMING THAT PINNING
# IT MEANT THE SOURCE/WEIGHTS "NEVER SILENTLY CHANGE UNDERNEATH A RUNNING
# DEPLOYMENT". THAT CLAIM WAS FALSE. *** A git tag is a movable label, and
# this one is LIGHTWEIGHT -- `git ls-remote` against the real repository
# returns no peeled `^{}` line, so it points straight at a commit and the
# upstream owner can reassign it at any time. Two deployments that both
# recorded "spliceformer v1.0.0" could have downloaded different bytes, and
# nothing in the provenance record would have shown it.
#
# Verified against the real upstream repository on 2026-09-10, not assumed:
#   git ls-remote https://github.com/benniatli/Spliceformer.git refs/tags/v1.0.0
#     -> 2c225dc23794007d7fc0db6b710b5addf2330303   (no ^{} line: lightweight)
# and the checkpoint URL returns 200 through the sha exactly as through the
# tag, so this substitution changes which ref is trusted and nothing else.
#
# This also brings SpliceFormer into line with every other model here: ESM-2,
# HyenaDNA, Enformer and Borzoi all pin 40-hex commit shas, and SpliceBERT
# pins a fixed Zenodo record. This was the last mutable pin.
# 2026-12-14: moved to the commit where the author added the MIT LICENSE (24c0d2f, "Create LICENSE", 2024-12-18). The pinned
# commit above (2c225dc, tag v1.0.0) had no licence file. The ten checkpoints are byte-identical at both commits (same git blob ids,
# same SHA-256 as checkpoint_manifest.json). Upstream main (875b6a0) later CHANGED the checkpoints and is not approved.
DEFAULT_SOURCE_REF = "24c0d2fef64bbd5cee3bd09222c432c97a0c9827"

# PIPE-12 follow-up: the ONLY refs a download may resolve through. `CONFIG.splicing.SPLICEFORMER_SOURCE_REF` (env
# `GEPER_SPLICEFORMER_SOURCE_REF`) feeds `download_checkpoint`, and it used to default to the movable tag `v1.0.0`; it now
# defaults to DEFAULT_SOURCE_REF and anything else is REFUSED (no silent fallback to the pinned commit, no tag, no branch). The
# tests keep this set equal to `provenance.pinned_reference.identifier` of every `spliceformer.*` entry in
# checkpoint_manifest.json, so a new ref needs a reviewed manifest change as well as a change here.
APPROVED_SOURCE_REFS = frozenset({DEFAULT_SOURCE_REF})


def require_approved_source_ref(ref) -> str:
    """Returns `ref` if it is exactly an approved 40-hex commit; otherwise raises
    `checkpoint_integrity.CheckpointReferenceNotApprovedError` (a `ModelLoadError`) naming the bad value."""
    return integrity.require_approved_reference(
        ref, APPROVED_SOURCE_REFS, what="SpliceFormer source ref (GEPER_SPLICEFORMER_SOURCE_REF)"
    )


# One of the ten "transformer_encoder_40k_171022_*" replicate
# checkpoints shipped in Results/PyTorch_Models/ in the official repo
# (replicate 0). The "40k" in the filename is the encoder's CL_max
# (flanking context, 40,000nt) -- NOT the same number as the "45k" in
# "Spliceformer-45k" (SL + CL_max = 5,000 + 40,000 = 45,000, the total
# input window; see TOTAL_INPUT_LENGTH below). Verified directly
# against the actual file listing of the pinned v1.0.0 tag -- no
# "*_45k_*"-named checkpoint exists anywhere in the repository; using
# that name 404s against raw.githubusercontent.com. The paper's own
# headline benchmarks average all ten replicate seeds (Methods, "Model
# training": "The model weights were randomly initialized ten
# times and trained... The reported results... are the average
# predictions of ten models."). GEPER's plugin runs a single replicate
# by default -- consistent with EnformerPlugin/BorzoiPlugin, which
# also each run one model instance rather than a multi-seed ensemble.
# Documented, not silently understated: see
# SpliceFormerPlugin.metadata().license_notes.
DEFAULT_CHECKPOINT = "transformer_encoder_40k_171022_0"

_RAW_URL_TEMPLATE = "https://raw.githubusercontent.com/benniatli/Spliceformer/{ref}/Results/PyTorch_Models/{checkpoint}"

# From the official repo's own inference/delta-scoring notebook
# (Code/get_clinvar_delta_for_transformer.ipynb): SL=5000, CL_max=40000
# -- total input length 45,000 ("Spliceformer-45k"). CL_max is the
# encoder's calibrated flanking context -- the pretrained weights
# below were trained with exactly this value, it is not a free
# parameter here -- SL is the number of central positions the model
# then scores per forward pass.
CL_MAX = 40_000
SL = 5_000
TOTAL_INPUT_LENGTH = SL + CL_MAX  # 45,000

# Model hyperparameters, exactly as used to instantiate SpliceFormer
# for inference in the official repo's own notebook (the cell that
# loads `transformer_encoder_...` checkpoints):
#   SpliceFormer(CL_max, bn_momentum=0.01, depth=4, heads=4,
#                n_transformer_blocks=2, determenistic=True)
# n_channels/dim_head/mlp_dim/maxSeqLength are left at model.py's own
# defaults (32/32/512/512) since the notebook doesn't override them
# either; depth=4 * n_transformer_blocks=2 = 8 total transformer
# encoder layers with 4 heads each, matching the paper's Methods
# description ("eight transformer encoders with four heads").
# `determenistic=True` is the documented test-time behavior (paper
# Methods: "during test time, we simply select the acceptors and
# donors with the largest logits").
MODEL_KWARGS = dict(
    bn_momentum=0.01,
    depth=4,
    heads=4,
    n_transformer_blocks=2,
    determenistic=True,
)


def build_model():
    """
    Instantiate the official, untrained `SpliceFormer` architecture
    (call `load_checkpoint_into` afterwards to load pretrained
    weights). The vendored module is imported here, not at this
    file's top level, so importing `spliceformer_plugin.py` (and
    therefore this module) never itself requires `einops`/a real
    `torch` install -- only actually building the model does. This
    mirrors how EnformerPlugin/BorzoiPlugin defer
    `import enformer_pytorch` / `import borzoi_pytorch` to inside
    `_load_impl`/`_infer_impl` rather than their own module top level.
    """
    from pipeline.models.spliceformer.vendor.model import SpliceFormer

    return SpliceFormer(CL_MAX, **MODEL_KWARGS)


def checkpoint_artifact_id(checkpoint: str = DEFAULT_CHECKPOINT) -> str:
    """PIPE-12: the manifest id of one checkpoint file. Not parameterised by the git ref: the digest pins the bytes, so any ref
    that serves different bytes is refused as a digest mismatch and one that serves the same bytes is the same artifact."""
    return f"spliceformer.{checkpoint}"


def checkpoint_url(ref: str = DEFAULT_SOURCE_REF, checkpoint: str = DEFAULT_CHECKPOINT) -> str:
    # PIPE-12 follow-up: a URL is never built from a tag, a branch or an unapproved commit.
    return _RAW_URL_TEMPLATE.format(ref=require_approved_source_ref(ref), checkpoint=checkpoint)


def download_checkpoint(dest_path: Path, ref: str = DEFAULT_SOURCE_REF, checkpoint: str = DEFAULT_CHECKPOINT) -> Path:
    """
    Downloads one official pretrained checkpoint file (a raw
    `torch.save`d state_dict -- see `load_checkpoint_into` below for
    the matching load convention) from the pinned GitHub ref into
    `dest_path`, streaming so the download (tens of MB) is never held
    fully in memory. Uses `requests`, already an unconditional GEPER
    dependency (see requirements.txt), rather than adding a new one.
    Writes to a `.part` sibling first and atomically renames on
    success, so a failed/interrupted download never leaves a
    corrupt file at `dest_path` for `WeightCache`/`is_available`-style
    callers to mistake for a good one.
    """
    import requests

    # PIPE-12 follow-up: an unapproved ref (a tag such as "v1.0.0", a branch, any commit but the pinned one) is refused with a
    # clear error before anything else happens. It is NOT replaced by the pinned commit: a misconfiguration must be visible.
    require_approved_source_ref(ref)
    # PIPE-12: an unpinned checkpoint is refused before the first byte is fetched.
    integrity.require_pinned(checkpoint_artifact_id(checkpoint))

    url = checkpoint_url(ref, checkpoint)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(dest_path.name + ".part")
    logger.info(f"Downloading SpliceFormer checkpoint '{checkpoint}' from {url} ...")
    with requests.get(url, stream=True, timeout=60) as response:
        response.raise_for_status()
        with open(tmp_path, "wb") as fh:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    fh.write(chunk)
    # PIPE-12: verify the downloaded bytes BEFORE they are moved into the cache under the real name; a mismatch deletes the
    # download (ours, a temp file) and raises.
    try:
        integrity.verify_file(tmp_path, checkpoint_artifact_id(checkpoint))
    except integrity.CheckpointIntegrityError:
        tmp_path.unlink(missing_ok=True)
        raise
    tmp_path.replace(dest_path)
    logger.info(f"SpliceFormer checkpoint saved to {dest_path} (SHA-256 verified).")
    return dest_path


def load_checkpoint_into(model, checkpoint_path: Path, device) -> None:
    """
    Loads a downloaded checkpoint's state_dict into `model`.

    The official repo's own notebook loads checkpoints with
    `model.load_state_dict(torch.load(path))` directly, but only after
    conditionally wrapping the target model in `nn.DataParallel` first
    (`if torch.cuda.device_count() > 1: model = nn.DataParallel(model)`
    -- see Code/get_clinvar_delta_for_transformer.ipynb). The published
    checkpoints were saved from a `DataParallel`-wrapped model (every
    key is prefixed `module.`, confirmed by inspecting the actual
    downloaded state_dict), so a direct `load_state_dict` against a
    plain, unwrapped `model` -- what `build_model()` returns, since
    GEPER's inference path is single-process/single-device and never
    wraps in `DataParallel` -- raises a "Missing key(s)"/"Unexpected
    key(s)" `RuntimeError` for every parameter. Stripping the `module.`
    prefix (the standard, well-established fix for loading a
    DataParallel-trained checkpoint into a non-DataParallel model --
    `DataParallel` only adds that one attribute-name layer around the
    exact same submodules) restores the same effective weights the
    notebook's own multi-GPU path would load, without requiring GEPER
    to actually wrap/unwrap a `DataParallel` module for a single
    device.
    """
    # PIPE-12: runs for a freshly downloaded checkpoint AND for one reused from the cache. `torch.load` unpickles, so the bytes
    # must be the pinned bytes first. A cached file that no longer matches raises here and is left in place for the operator.
    integrity.verify_file(checkpoint_path, checkpoint_artifact_id(Path(checkpoint_path).name))
    state_dict = torch.load(
        str(checkpoint_path), map_location=device, weights_only=True
    )  # QA-F02: tensors only, explicitly
    if all(key.startswith("module.") for key in state_dict):
        state_dict = {key[len("module.") :]: value for key, value in state_dict.items()}
    model.load_state_dict(state_dict)

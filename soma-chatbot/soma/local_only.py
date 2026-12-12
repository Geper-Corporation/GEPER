"""Hospital mode: nothing SOMA handles leaves the servers it runs on.

Set SOMA_LOCAL_ONLY=1 on a hospital deployment (for example GEPER's servers in
India). Then:

- the tools that call services on the internet are not offered to the model
  (online NCBI ClinVar search, the ClinVar record check built on it, and the
  GitHub repository reader), and calling them directly refuses;
- repository questions get a fixed answer instead of reading GitHub;
- the language model, speech-to-text and voice must be on servers that the
  deployment approved (see soma/voice.py and README.md).

The local ClinVar copy and the comparison against it keep working.
"""
import os

# Tools that send what is asked to a service on the internet.
OUTSIDE_TOOLS = ("search_clinvar", "validate_clinvar_variant", "inspect_geper_repository")

REPOSITORY_OFF = (
    "Questions about the GEPER source code are switched off on this server, because answering "
    "them means reading GitHub, which is outside this hospital's servers."
)


class LeavesServers(Exception):
    """A call would have sent data to a service outside the approved servers."""


def local_only():
    return os.environ.get("SOMA_LOCAL_ONLY", "").strip() == "1"


def refuse_outside(service):
    """Raise when hospital mode is on. `service` names where the data would have gone."""
    if local_only():
        raise LeavesServers(f"{service} is outside this hospital's servers, so SOMA does not call it "
                            "(SOMA_LOCAL_ONLY=1).")

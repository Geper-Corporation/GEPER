"""Run GEPER's real HTTP routes over SYNTHETIC data, for trying SOMA end to end.

    $env:SOMA_GEPER_SRC = "C:\\path\\to\\GEPER"
    python tests\\geper_fake_server.py            (listens on 127.0.0.1:8000)

The test account, patient and report ids are printed at start. Nothing here
is real patient data, and this server must never hold any.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_geper_contract as contract  # noqa: E402


def main(port=8000):
    if not contract.GEPER_SRC:
        raise SystemExit("Set SOMA_GEPER_SRC to a GEPER checkout first.")
    import uvicorn

    data = contract.FakeData()
    print("Synthetic GEPER on http://127.0.0.1:%d" % port)
    print("  test patient:      ", contract.PATIENT)
    print("  reviewed analysis: ", contract.REVIEWED)
    print("  draft analysis:    ", contract.DRAFT)
    print("  signed report:     ", contract.REPORT)
    print("  sign-in details are in tests/test_geper_contract.py (FakeData.login_resolving)")
    uvicorn.run(contract.build_app(data), host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 8000)

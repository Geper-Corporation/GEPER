# ruff: noqa: F811, F401, F403, E402, E731, E741, PGH004, B018
"""QA probe harness: re-uses the clinical suite's own conftest, INCLUDING its underscore-named autouse fixtures
(`from x import *` would drop those; they pin the legacy tenant mode, MFA and password-policy switches)."""

import clinical.tests.conftest as _clinical_conftest

globals().update({k: v for k, v in vars(_clinical_conftest).items() if not k.startswith("__")})

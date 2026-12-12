"""QA audit BE-016: the clinical API and platform containers drain in-flight requests on SIGTERM before Docker kills them.

uvicorn is told to wait `--timeout-graceful-shutdown N` seconds; the compose service must give the container MORE than N seconds (`stop_grace_period`), or Docker's
SIGKILL arrives first (its default is 10 s) and a request inside a transaction is cut off. Files only: nothing is started."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.clinical.yml").read_text())["services"]
DOCKERFILE = (ROOT / "clinical" / "Dockerfile.slim").read_text()


def _seconds(value: str) -> int:
    match = re.fullmatch(r"(\d+)s", str(value).strip())
    assert match, f"expected whole seconds like '30s', got {value!r}"
    return int(match.group(1))


def _uvicorn_wait(command: list) -> int:
    assert "--timeout-graceful-shutdown" in command, command
    return int(command[command.index("--timeout-graceful-shutdown") + 1])


def test_the_image_default_command_sets_a_graceful_shutdown_wait():
    cmd = re.search(r'^CMD (\[.*clinical\.app:app.*\])$', DOCKERFILE, re.M).group(1)
    assert '"--timeout-graceful-shutdown", "25"' in cmd


def test_the_platform_service_command_sets_a_graceful_shutdown_wait():
    assert _uvicorn_wait(COMPOSE["clinical-platform"]["command"]) == 25


def test_every_serving_container_is_given_longer_than_uvicorn_waits():
    for service in ("clinical-api", "clinical-platform"):
        grace = _seconds(COMPOSE[service]["stop_grace_period"])
        assert grace > 25, f"{service}: stop_grace_period {grace}s must exceed uvicorn's 25 s wait or SIGKILL arrives first"

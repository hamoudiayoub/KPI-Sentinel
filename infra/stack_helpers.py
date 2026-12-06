"""Access to the local compose stack from integration tests: its .env values and compose.

Shared by the fixtures of infra/conftest.py and by tests in other folders (importable
because `infra` is on the pytest path).
"""

import subprocess
from pathlib import Path

COMPOSE_DIR = Path(__file__).resolve().parent / "compose"
COMPOSE_FILE = COMPOSE_DIR / "docker-compose.yml"
ENV_FILE = COMPOSE_DIR / ".env"
COMPOSE = [
    "docker", "compose",
    "--project-directory", str(COMPOSE_DIR), "-f", str(COMPOSE_FILE),
    "--profile", "all",
]  # fmt: skip


def read_env_file(path: Path = ENV_FILE) -> dict[str, str]:
    """Parses the KEY=VALUE lines of a .env file, ignoring comments and blank lines."""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def run_compose(
    *args: str, stdin: str | None = None, timeout_s: float = 120
) -> subprocess.CompletedProcess[str]:
    """Runs `docker compose <args>` on the local stack; the caller checks the return code."""
    return subprocess.run(
        [*COMPOSE, *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )

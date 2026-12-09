"""Every port the Compose stack publishes listens on 127.0.0.1 by default.

On 0.0.0.0 the stack's Postgres (password `authz`) was reachable from the
internet, and scanners tried to log in to it within hours
(design-notes/bugs.md, bug 3).
"""

import re
from pathlib import Path

COMPOSE_FILE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
LOCAL_ONLY = '"${BIND_ADDRESS:-127.0.0.1}:'


def published_ports(text: str) -> list[str]:
    """The entries of every `ports:` list, as written.

    A text scan rather than a YAML parser: the project doesn't depend on one,
    and the entries are one per line.
    """
    entries: list[str] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() != "ports:":
            continue
        indent = len(line) - len(line.lstrip())
        for entry in lines[i + 1 :]:
            stripped = entry.strip()
            if stripped.startswith("#"):
                continue
            if len(entry) - len(entry.lstrip()) <= indent or not stripped.startswith(
                "- "
            ):
                break
            entries.append(stripped.removeprefix("- "))
    return entries


def test_the_scan_finds_ports_lists() -> None:
    text = (
        "  api:\n    ports:\n      # a comment\n      - '8080:8000'\n    healthcheck:\n"
    )
    assert published_ports(text) == ["'8080:8000'"]


def test_every_published_port_is_local_only_by_default() -> None:
    ports = published_ports(COMPOSE_FILE.read_text())
    # postgres, redis, api, receiver, jaeger UI and OTLP, prometheus, grafana,
    # alertmanager
    assert len(ports) == 9
    exposed = [p for p in ports if not p.startswith(LOCAL_ONLY)]
    assert not exposed, f"published on every interface: {exposed}"
    # Sanity check on the pattern: host address, host port, container port.
    assert all(
        re.fullmatch(r'"\$\{BIND_ADDRESS:-127\.0\.0\.1\}:.+:\d+"', p) for p in ports
    )

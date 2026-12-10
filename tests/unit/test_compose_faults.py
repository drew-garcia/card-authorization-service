"""The Redis fault overlay and the Redis settings the failure bug bash relies on.

A text scan, like test_compose_ports.py: the project has no YAML parser.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OVERLAY = ROOT / "docker-compose.faults.yml"
COMPOSE = ROOT / "docker-compose.yml"


def _lines(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text().splitlines()]


def test_the_overlay_publishes_nothing() -> None:
    """Its Toxiproxy control API would let anyone on the network slow Redis."""
    assert "ports:" not in _lines(OVERLAY)


def test_the_api_reaches_redis_through_the_proxy() -> None:
    lines = _lines(OVERLAY)
    assert "REDIS_URL: redis://redis-proxy:6379/0" in lines
    assert "redis-proxy:" in lines


def test_the_proxy_forwards_to_redis() -> None:
    [proxy] = json.loads((ROOT / "docker/toxiproxy/redis-proxies.json").read_text())
    assert proxy == {
        "name": "redis",
        "listen": "0.0.0.0:6379",
        "upstream": "redis:6379",
        "enabled": True,
    }


def test_redis_compacts_its_append_only_file_early() -> None:
    """A restart replays the whole file and answers LOADING meanwhile: the
    default 64 MB took 3.6 s (design-notes/bugs.md, bug 12)."""
    lines = _lines(COMPOSE)
    i = lines.index("- --auto-aof-rewrite-min-size")
    assert lines[i + 1] == "- 8mb"
    # Durability and no eviction are still on.
    assert "- --appendonly" in lines and "- noeviction" in lines

#!/usr/bin/env python3
"""Read-only snapshot of the Paper host: revision markers, containers, schema, timers, health.

Usage: capture_baseline.py [--out .release/baseline.json] [--cache]
--cache reuses the existing --out file when the host revision markers are unchanged.
Secrets are never read into the output; env files contribute only a sha256.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from _common import REMOTE_ROOT, HEALTH_UNIT, REPO, canonical, parse_health_line, health_status, sha256_bytes, write_json  # noqa: E402,E501

SEP = "@@@"
MARKERS_CMD = (f"for f in {REMOTE_ROOT}/.*-revision; do [ -f \"$f\" ] && "
               f"printf '%s\\t%s\\n' \"$(basename \"$f\")\" \"$(head -c 200 \"$f\")\"; done")
LABEL = '{{index .Config.Labels "org.opencontainers.image.revision"}}'
SERVICE = '{{index .Config.Labels "com.docker.compose.service"}}'
FULL_CMD = "; ".join([
    f"echo {SEP}markers", MARKERS_CMD,
    f"echo {SEP}containers",
    "ids=$(sudo docker ps -q); [ -n \"$ids\" ] && sudo docker inspect --format "
    f"'{{{{.Name}}}}\t{SERVICE}\t{{{{.Image}}}}\t{LABEL}\t{{{{.State.Status}}}}' $ids",
    f"echo {SEP}schema",
    "pg=$(sudo docker ps -q --filter label=com.docker.compose.service=postgres | head -1); "
    "[ -n \"$pg\" ] && sudo docker exec \"$pg\" sh -c "
    "'psql -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\" -Atc \"select version_num from alembic_version\"'",
    f"echo {SEP}timers",
    "systemctl list-units --all --plain --no-legend 'swing-*.timer'",
    f"echo {SEP}env",
    f"sudo sh -c 'cat {REMOTE_ROOT}/.env {REMOTE_ROOT}/.env.* 2>/dev/null' | sha256sum",
    f"echo {SEP}health",
    # journald splits lines over 48 KiB; keep several candidates and parse the newest whole one.
    f"sudo journalctl -u {HEALTH_UNIT} -n 50 --no-pager -o short-iso | grep '{{' | tail -8",
    "true",
])


def sections(raw: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    current = None
    for line in raw.splitlines():
        if line.startswith(SEP):
            current = line[len(SEP):].strip()
            out[current] = []
        elif current is not None and line.strip():
            out[current].append(line.rstrip("\n"))
    return out


def parse_markers(lines: list[str]) -> dict[str, str]:
    markers = {}
    for line in lines:
        name, _, value = line.partition("\t")
        key = name.lstrip(".")
        if key.endswith("-revision"):
            key = key[: -len("-revision")]
        markers[key] = value.strip()
    return dict(sorted(markers.items()))


def parse(raw: str) -> dict:
    s = sections(raw)
    containers = {}
    for line in s.get("containers", []):
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        name, service, image, label, state = parts[:5]
        containers[service or name.lstrip("/")] = {
            "name": name.lstrip("/"), "image_id": image,
            "revision_label": label if label != "<no value>" else "", "state": state}
    timers = {}
    for line in s.get("timers", []):
        cols = line.split()
        if len(cols) >= 4:
            timers[cols[0]] = {"load": cols[1], "active": cols[2], "sub": cols[3]}
    candidates = s.get("health") or []
    health_line, payload = "", None
    for line in reversed(candidates):
        payload = parse_health_line(line)
        if payload is not None:
            health_line = line
            break
    health = {"line_time": health_line.split(" ", 1)[0] if health_line else None,
              "status": health_status(payload) if payload else "missing"}
    if candidates and health_line != candidates[-1]:
        # The newest line was split or malformed; report it instead of hiding it.
        health["newest_line_unparsed"] = candidates[-1].split(" ", 1)[0]
    if payload:
        inner = payload.get("health") or {}
        health.update({"incident_status": payload.get("incident_status"),
                       "failed": inner.get("failed"), "warnings": inner.get("warnings")})
    schema = (s.get("schema") or [None])[-1]
    env = (s.get("env") or [""])[-1].split(" ")[0]
    return {"markers": parse_markers(s.get("markers", [])), "containers": dict(sorted(containers.items())),
            "schema_revision": schema, "timers": timers, "env_sha256": env or None,
            "health": health}


def capture(out: Path, use_cache: bool) -> tuple[dict, bool]:
    if use_cache and out.exists():

        cached = json.loads(out.read_text())
        markers = parse_markers(sections(f"{SEP}markers\n" + _common.ssh(MARKERS_CMD)).get("markers", []))
        if markers and markers == cached.get("markers"):
            return cached, True
    snapshot = parse(_common.ssh(FULL_CMD, timeout=120))
    snapshot["captured_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    snapshot["host"] = _common.HOST.split("@")[-1]
    write_json(out, snapshot)
    return snapshot, False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=REPO / ".release/baseline.json")
    parser.add_argument("--cache", action="store_true")
    args = parser.parse_args(argv)
    snapshot, cached = capture(args.out, args.cache)
    text = canonical(snapshot)
    print(f"{'cached' if cached else 'captured'} {args.out} sha256={sha256_bytes(text.encode())}")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

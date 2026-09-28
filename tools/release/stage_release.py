#!/usr/bin/env python3
"""Stage a frozen release on the host: tree tarball, offline image build, checks.

Usage: stage_release.py [.release/manifest.json] [--out .release/stage.json] [--dry-run]

Replaces the hand-written T7a/T7b staging. For the manifest revision it:
1. builds `git archive` of the revision locally, uploads it to
   /opt/swing-release-staging/<rev>/ and extracts it to tree/ (tarball sha256 checked);
2. builds the candidate image with `--network none`: the revision's source over the
   dependency layer of the running worker image (production pins, no pip install);
   a release that changes backend/pyproject.toml or the Dockerfile is refused;
3. checks the image: label = revision, every role module imports, alembic head =
   the revision's head, and the staged host scripts hash to the revision's blobs;
4. tags `swing-trading-assistant-<role>:stage-<rev12>` for every image role.
Nothing running is touched: no `compose up`, no `:latest` retag, no markers.
The result (tarball sha, image id, check results) is written to --out.
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from _common import REPO, git, sha256_bytes, write_json  # noqa: E402

STAGING_ROOT = "/opt/swing-release-staging"
ROLES = ("worker", "planner", "governor", "advisor", "notifier", "api", "migrate")
ROLE_MODULES = ("worker", "governor", "notifier", "api", "config")
HOST_SCRIPTS = ("backend/scripts/cloud_healthcheck.py", "backend/scripts/cloud_health_alert.py",
                "backend/scripts/cloud_backup.py")
DEPENDENCY_FILES = ("backend/pyproject.toml", "backend/Dockerfile")
DOCKERFILE = """\
# Candidate {rev}: source over the running worker image's dependency layer; no network.
FROM {base}
USER root
RUN rm -rf /app/backend /app/deploy /app/compose.yaml /app/compose.cloud-paper.yaml \\
      /usr/local/lib/python3.12/site-packages/swing_trading_assistant
COPY compose.yaml compose.cloud-paper.yaml .dockerignore .gitignore /app/
COPY deploy /app/deploy
COPY backend/ /app/backend/
RUN cp -a /app/backend/src/swing_trading_assistant /usr/local/lib/python3.12/site-packages/ \\
 && python -m compileall -q /usr/local/lib/python3.12/site-packages/swing_trading_assistant
USER app
WORKDIR /app/backend
ENV EXECUTION_DIAGNOSTICS_REVISION={rev}
LABEL org.opencontainers.image.revision={rev}
CMD ["uvicorn", "swing_trading_assistant.api:app", "--host", "0.0.0.0", "--port", "8000"]
"""


def upload(local: Path, remote: str, timeout: int = 300) -> None:
    """Stream a local file to the host (tests monkeypatch this)."""
    with local.open("rb") as handle:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-i", _common.SSH_KEY,
             _common.HOST, f"cat > {shlex.quote(remote)}"],
            stdin=handle, capture_output=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"upload failed: {result.stderr.decode()[:300]}")


def local_alembic_head(revision: str) -> str:
    """The single head revision id among the revision's migration files."""
    names = git("ls-tree", "--name-only", revision, "backend/migrations/versions/").split()
    ids, downs = set(), set()
    for name in names:
        text = git("show", f"{revision}:{name}")
        own = re.search(r'^revision\s*(?::\s*str\s*)?=\s*["\']([^"\']+)["\']', text, re.M)
        down = re.search(r'^down_revision\s*(?::[^=]+)?=\s*["\']([^"\']+)["\']', text, re.M)
        if own:
            ids.add(own.group(1))
        if down:
            downs.add(down.group(1))
    heads = sorted(ids - downs)
    if len(heads) != 1:
        raise ValueError(f"expected one alembic head, found {heads}")
    return heads[0]


def plan(manifest: dict, worker_container: str = "swing-trading-assistant-worker-1") -> dict:
    revision = manifest["revision"]
    short = revision[:12]
    stage = f"{STAGING_ROOT}/{revision}"
    changed = set(manifest.get("files", {})) | set(manifest.get("unreleased_t0_files", []))
    touched = sorted(changed & set(DEPENDENCY_FILES))
    if touched:
        raise ValueError("dependency files changed; needs a reviewed full build: "
                         + ", ".join(touched))
    base_tag = f"swing-stage-deps-base:{short}"
    image = f"swing-trading-assistant-stage:{short}"
    return {"revision": revision, "short": short, "stage": stage, "base_tag": base_tag,
            "image": image, "worker_container": worker_container,
            "tarball": f"{stage}/release-{revision}.tgz",
            "tags": [f"swing-trading-assistant-{role}:stage-{short}" for role in ROLES]}


def build_commands(p: dict) -> str:
    q = shlex.quote
    imports = "; ".join(f"import swing_trading_assistant.{m}" for m in ROLE_MODULES)
    return " && ".join([
        "set -e",
        f"cd {q(p['stage'])}",
        f"rm -rf tree && mkdir tree && tar -xzf {q(p['tarball'])} -C tree",
        # Dependency layer = exactly what production runs now.
        f"base=$(sudo docker inspect -f '{{{{.Image}}}}' {q(p['worker_container'])})",
        f"sudo docker tag \"$base\" {q(p['base_tag'])}",
        f"sudo docker build -q --network none -f Dockerfile -t {q(p['image'])} tree >/dev/null",
        f"echo IMAGE=$(sudo docker image inspect -f '{{{{.Id}}}}' {q(p['image'])})",
        "echo LABEL=$(sudo docker image inspect -f "
        f"'{{{{index .Config.Labels \"org.opencontainers.image.revision\"}}}}' {q(p['image'])})",
        f"sudo docker run --rm --network none --entrypoint python {q(p['image'])} "
        f"-c {q(imports)} && echo IMPORTS=ok",
        f"echo ALEMBIC=$(sudo docker run --rm --network none --entrypoint python {q(p['image'])} "
        "-m alembic heads 2>/dev/null | awk '{print $1}' | tr '\\n' ' ')",
        *[f"echo HASH {s} $(sha256sum tree/{s} | cut -d' ' -f1)" for s in HOST_SCRIPTS],
        *[f"sudo docker tag {q(p['image'])} {q(tag)}" for tag in p["tags"]],
        "echo TAGGED=ok",
    ])


def parse_output(raw: str) -> dict:
    out: dict = {"hashes": {}}
    for line in raw.splitlines():
        if line.startswith("HASH "):
            _, name, digest = (line.split() + ["", ""])[:3]
            out["hashes"][name] = digest
        elif "=" in line:
            key, _, value = line.partition("=")
            out[key.strip().lower()] = value.strip()
    return out


def verify(p: dict, result: dict, expected_head: str) -> list[str]:
    problems = []
    if result.get("label") != p["revision"]:
        problems.append(f"image label {result.get('label')!r} != revision")
    if result.get("imports") != "ok":
        problems.append("role modules failed to import")
    if result.get("alembic", "").split() != [expected_head]:
        problems.append(f"alembic heads {result.get('alembic')!r} != {expected_head}")
    for script in HOST_SCRIPTS:
        blob = subprocess.run(["git", "show", f"{p['revision']}:{script}"], cwd=REPO,
                              capture_output=True, check=False)
        want = sha256_bytes(blob.stdout) if blob.returncode == 0 else None
        if result["hashes"].get(script) != want:
            problems.append(f"host script hash mismatch: {script}")
    if result.get("tagged") != "ok":
        problems.append("role tags not applied")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("manifest", type=Path, nargs="?", default=REPO / ".release/manifest.json")
    parser.add_argument("--out", type=Path, default=REPO / ".release/stage.json")
    parser.add_argument("--dry-run", action="store_true", help="print the host commands only")
    args = parser.parse_args(argv)
    try:
        p = plan(json.loads(args.manifest.read_text()))
        head = local_alembic_head(p["revision"])
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit("NO-STAGE: " + str(error)) from None
    dockerfile = DOCKERFILE.format(rev=p["revision"], base=p["base_tag"])
    if args.dry_run:
        print(dockerfile)
        print(build_commands(p).replace(" && ", " &&\n"))
        return 0
    tarball = args.out.parent / f"release-{p['revision']}.tgz"
    tarball.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "archive", "--format=tar.gz", "-o", str(tarball), p["revision"]],
                   cwd=REPO, check=True)
    digest = sha256_bytes(tarball.read_bytes())
    dockerfile_local = args.out.parent / f"Dockerfile.stage-{p['short']}"
    dockerfile_local.write_text(dockerfile)
    _common.ssh(f"sudo install -d -m 0755 -o \"$(id -un)\" {shlex.quote(p['stage'])}")
    upload(tarball, p["tarball"])
    upload(dockerfile_local, f"{p['stage']}/Dockerfile")
    remote_sha = _common.ssh(f"sha256sum {shlex.quote(p['tarball'])}").split()[0]
    if remote_sha != digest:
        raise SystemExit("NO-STAGE: uploaded tarball hash mismatch")
    result = parse_output(_common.ssh(build_commands(p), timeout=1800))
    problems = verify(p, result, head)
    summary = {"revision": p["revision"], "stage": p["stage"], "tarball_sha256": digest,
               "image_id": result.get("image"), "tags": p["tags"], "alembic_head": head,
               "host_script_sha256": result["hashes"], "problems": problems,
               "verdict": "STAGED" if not problems else "NO-STAGE"}
    write_json(args.out, summary)
    print(json.dumps(summary, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Stage a frozen release on the host: tree tarball, offline image build, checks.

Usage: stage_release.py [.release/manifest.json] [--out .release/stage.json] [--dry-run]
                        [--full-build]

Replaces the hand-written T7a/T7b staging. For the manifest revision it:
1. builds `git archive` of the revision locally, uploads it to
   /opt/swing-release-staging/<rev>/ and extracts it to tree/ (tarball sha256 checked);
2. builds the candidate image with `--network none`: the revision's source over the
   dependency layer of the running worker image (production pins, no pip install);
   a release that changes a dependency file (pyproject.toml, Dockerfile, *.lock) is
   refused unless --full-build;
3. checks the image: label = revision, every role module imports, alembic head =
   the revision's head, and the staged host scripts hash to the revision's blobs;
4. tags `swing-trading-assistant-<role>:stage-<rev12>` for every image role.
Nothing running is touched: no `compose up`, no `:latest` retag, no markers.
The result (tarball sha, image id, check results) is written to --out.

--full-build (reviewed dependency change; see the swing-release skill, "Dependency changes"):
allowed only when the manifest's dependency change includes a backend/requirements*.lock
change, and the revision's Dockerfile installs only from the hash-locked files. Step 2 becomes a networked `docker build --pull=false --target runtime` of the
revision's own Dockerfile (pip --require-hashes --no-deps), then the same offline label
layer. Steps 3-4 are unchanged; additionally the image's `pip freeze` must equal the lock,
and every package that differs from the running worker image must be in the reviewed lock
diff (manifest base -> revision). stage.json records the freeze, the base image digest and
the diff against the running image.
The base image: every external FROM must be digest-pinned (`image:tag@sha256:...`); the
host pulls it by digest only if missing. The candidate must sit on that base's RootFS
layers, and the base's layers and PYTHON_VERSION must equal the running worker image's
lower layers and PYTHON_VERSION, else NO-STAGE. The only exception is a reviewed base
change: the manifest's Dockerfile diff changes a FROM line that was already digest-pinned
(a floating old FROM is never a reviewed base). stage.json records the base ref, digest,
layers and Python version.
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
PINNED_REF = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
HOST_SCRIPTS = ("backend/scripts/cloud_healthcheck.py", "backend/scripts/cloud_health_alert.py",
                "backend/scripts/cloud_backup.py")
RUNTIME_LOCK = "backend/requirements.lock"
LOCK_FILES = (RUNTIME_LOCK, "backend/requirements-build.lock", "backend/requirements-dev.lock")
IMAGE_LOCKS = LOCK_FILES[:2]  # the dev lock never reaches a deployed image
DEPENDENCY_FILES = ("backend/pyproject.toml", "backend/Dockerfile") + LOCK_FILES
# Installed by the base image / pip itself, or the project; never in the lock.
FREEZE_IGNORED = {"pip", "setuptools", "wheel", "swing-trading-assistant"}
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
FULL_DOCKERFILE = """\
# Candidate {rev}: label layer over the reviewed full build {base}; no network.
FROM {base}
ENV EXECUTION_DIAGNOSTICS_REVISION={rev}
LABEL org.opencontainers.image.revision={rev}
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


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_pins(text: str) -> dict[str, dict]:
    """{name: {version, marker, hashes}} from a `--generate-hashes` lock.

    ValueError on any requirement that is not an exact `name==version` pin with hashes."""
    pins: dict[str, dict] = {}
    entry: dict | None = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not raw[:1].isspace():
            req, _, marker = line.rstrip("\\ ").partition(";")
            match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)", req.strip())
            if not match:
                raise ValueError(f"lock line is not an exact pin: {raw.strip()!r}")
            entry = {"version": match.group(2), "marker": marker.strip(), "hashes": 0}
            pins[normalize(match.group(1))] = entry
        elif entry is not None:
            entry["hashes"] += line.count("--hash=sha256:")
    unhashed = sorted(name for name, pin in pins.items() if not pin["hashes"])
    if unhashed:
        raise ValueError("lock entries without sha256 hashes: " + ", ".join(unhashed))
    return pins


def freeze_pins(lines: list[str]) -> dict[str, str]:
    out = {}
    for line in lines:
        name, sep, version = line.strip().partition("==")
        if sep:
            out[normalize(name)] = version.strip()
        elif " @ " in line:
            left, _, right = line.partition(" @ ")
            out[normalize(left.strip())] = right.strip()
    return out


def from_refs(text: str | None) -> list[str]:
    """External images named by FROM lines (stage aliases excluded), in order."""
    refs, stages = [], set()
    for line in (text or "").splitlines():
        words = line.split()
        if len(words) < 2 or words[0].upper() != "FROM":
            continue
        words = [w for w in words[1:] if not w.startswith("--")]
        if words and words[0].lower() not in stages:
            refs.append(words[0])
        if len(words) >= 3 and words[1].upper() == "AS":
            stages.add(words[2].lower())
    return refs


def reviewed_base_change(old_dockerfile: str | None, new_dockerfile: str | None) -> bool:
    """True only when the reviewed Dockerfile diff moves an already digest-pinned FROM."""
    old, new = from_refs(old_dockerfile), from_refs(new_dockerfile)
    return bool(old) and old != new and all(PINNED_REF.fullmatch(ref) for ref in old)


def dockerfile_problems(text: str) -> list[str]:
    """Every pip install must be hash-locked (-r *.lock) or the --no-deps project install,
    and every external FROM image must be pinned by digest."""
    joined = text.replace("\\\n", " ")
    problems = []
    for ref in from_refs(text):
        if not PINNED_REF.fullmatch(ref):
            problems.append(f"Dockerfile FROM {ref} is not pinned by digest (@sha256:)")
    if len(set(from_refs(text))) > 1:
        problems.append("Dockerfile uses more than one external base image")
    for command in re.split(r"&&|;|\n", joined):
        if "pip install" not in command:
            continue
        words = command.split()
        req = words[words.index("-r") + 1] if "-r" in words[:-1] else ""
        locked = "--require-hashes" in words and "--no-deps" in words and req.endswith(".lock")
        project = "--no-deps" in words and "--no-build-isolation" in words and words[-1] == "."
        if not (locked or project):
            problems.append("Dockerfile pip install is not hash-locked: " + command.strip())
    if "-r requirements.lock" not in joined:
        problems.append("Dockerfile does not install requirements.lock")
    return problems


def full_build_check(touched: list[str]) -> None:
    """Raise unless a --full-build of these changed dependency files is permitted."""
    if not touched:
        raise ValueError("--full-build without a dependency change; use the default offline "
                         "stage")
    if not set(touched) & set(LOCK_FILES):
        raise ValueError("dependency change without a reviewed lock change (backend/"
                         "requirements*.lock; `make lock`): " + ", ".join(touched))


def plan(manifest: dict, worker_container: str = "swing-trading-assistant-worker-1",
         full_build: bool = False) -> dict:
    revision = manifest["revision"]
    short = revision[:12]
    stage = f"{STAGING_ROOT}/{revision}"
    changed = set(manifest.get("files", {})) | set(manifest.get("unreleased_t0_files", []))
    touched = sorted(changed & set(DEPENDENCY_FILES))
    if full_build:
        full_build_check(touched)
    elif touched:
        raise ValueError("dependency files changed; needs a reviewed full build "
                         "(--full-build, with the lock diff in the reviewed manifest): "
                         + ", ".join(touched))
    base_tag = (f"swing-stage-full-base:{short}" if full_build
                else f"swing-stage-deps-base:{short}")
    image = f"swing-trading-assistant-stage:{short}"
    return {"revision": revision, "short": short, "stage": stage, "base_tag": base_tag,
            "image": image, "worker_container": worker_container,
            "full_build": full_build, "base": manifest.get("base"),
            "dependency_files": touched,
            "tarball": f"{stage}/release-{revision}.tgz",
            "tags": [f"swing-trading-assistant-{role}:stage-{short}" for role in ROLES]}


def revision_file(revision: str | None, path: str) -> str | None:
    if not revision:
        return None
    blob = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=REPO,
                          capture_output=True, text=True, check=False)
    return blob.stdout if blob.returncode == 0 else None


def full_build_preflight(revision: str) -> tuple[dict[str, dict], str]:
    """Revision-side checks before anything is built: locks are exact and hashed, the
    Dockerfile installs only from them and its base is digest-pinned. Returns the
    revision's runtime lock pins and the base image ref."""
    dockerfile = revision_file(revision, "backend/Dockerfile")
    if dockerfile is None:
        raise ValueError("revision has no backend/Dockerfile")
    problems = dockerfile_problems(dockerfile)
    if problems:
        raise ValueError("; ".join(problems))
    pins: dict[str, dict] = {}
    for lock in IMAGE_LOCKS:
        text = revision_file(revision, lock)
        if text is None:
            raise ValueError(f"revision has no {lock}")
        parsed = lock_pins(text)
        if lock == RUNTIME_LOCK:
            pins = parsed
    refs = from_refs(dockerfile)
    if not refs:
        raise ValueError("revision Dockerfile has no FROM image")
    return pins, refs[0]


def build_commands(p: dict) -> str:
    q = shlex.quote
    imports = "; ".join(f"import swing_trading_assistant.{m}" for m in ROLE_MODULES)
    running = f"sudo docker inspect -f '{{{{.Image}}}}' {q(p['worker_container'])}"
    if p.get("full_build"):
        freeze = "sudo docker run --rm --network none --entrypoint python {} -m pip freeze --all"
        ref = q(p["base_ref"])  # digest-pinned (full_build_preflight)
        layers = ("echo {}_LAYERS=$(sudo docker image inspect -f "
                  "'{{{{range .RootFS.Layers}}}}{{{{.}}}} {{{{end}}}}' {})")
        python = ("echo {}_PYTHON=$(sudo docker image inspect -f "
                  "'{{{{range .Config.Env}}}}{{{{println .}}}}{{{{end}}}}' {} "
                  "| sed -n 's/^PYTHON_VERSION=//p')")
        base_steps = [
            # Reviewed full build: the revision's own Dockerfile, pip --require-hashes from
            # the lock. Network only for this build; the base is pulled by digest if missing.
            f"sudo docker image inspect {ref} >/dev/null 2>&1 || sudo docker pull -q {ref} "
            ">/dev/null",
            f"sudo docker build -q --pull=false --target runtime -f tree/backend/Dockerfile "
            f"-t {q(p['base_tag'])} tree >/dev/null",
            "echo BASE_IMAGE_DIGEST=$(sudo docker image inspect -f "
            f"'{{{{index .RepoDigests 0}}}}' {ref})",
            freeze.format(q(p["base_tag"])) + " | sed 's/^/FREEZE /'",
            # Read-only: a throwaway container of the running worker image's freeze.
            f"running=$({running})",
            freeze.format('"$running"') + " | sed 's/^/RUNNING /'",
            # Base identity: pinned base vs candidate vs running image (inspect only).
            layers.format("BASE", ref), python.format("BASE", ref),
            layers.format("CANDIDATE", q(p["base_tag"])),
            python.format("CANDIDATE", q(p["base_tag"])),
            layers.format("RUNNING", '"$running"'), python.format("RUNNING", '"$running"'),
        ]
    else:
        base_steps = [
            # Dependency layer = exactly what production runs now.
            f"base=$({running})",
            f"sudo docker tag \"$base\" {q(p['base_tag'])}",
        ]
    return " && ".join([
        "set -e",
        f"cd {q(p['stage'])}",
        f"rm -rf tree && mkdir tree && tar -xzf {q(p['tarball'])} -C tree",
        *base_steps,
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
    out: dict = {"hashes": {}, "freeze": [], "running_freeze": []}
    for line in raw.splitlines():
        if line.startswith("HASH "):
            _, name, digest = (line.split() + ["", ""])[:3]
            out["hashes"][name] = digest
        elif line.startswith("FREEZE "):
            out["freeze"].append(line[len("FREEZE "):].strip())
        elif line.startswith("RUNNING "):
            out["running_freeze"].append(line[len("RUNNING "):].strip())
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


def dependency_diff(before: dict[str, str], after: dict[str, str]) -> dict:
    names = sorted((set(before) | set(after)) - FREEZE_IGNORED)
    return {"added": {n: after[n] for n in names if n not in before},
            "removed": {n: before[n] for n in names if n not in after},
            "changed": {n: [before[n], after[n]] for n in names
                        if n in before and n in after and before[n] != after[n]}}


def verify_full_build(result: dict, pins: dict[str, dict],
                      base_pins: dict[str, dict]) -> tuple[list[str], dict]:
    """Freeze == lock, and every move against the running image is in the reviewed lock
    diff (base lock -> revision lock; no base lock means every line was reviewed)."""
    problems = []
    freeze = freeze_pins(result.get("freeze", []))
    if not freeze:
        problems.append("no pip freeze recorded for the full build")
    for name, version in sorted(freeze.items()):
        if name in FREEZE_IGNORED:
            continue
        if name not in pins:
            problems.append(f"installed but not in the lock: {name}=={version}")
        elif pins[name]["version"] != version:
            problems.append(f"{name}=={version} != lock {pins[name]['version']}")
    for name, pin in sorted(pins.items()):
        if freeze and not pin["marker"] and name not in freeze:
            problems.append(f"locked but not installed: {name}=={pin['version']}")
    if not result.get("base_image_digest"):
        problems.append("base image digest not recorded")
    running = freeze_pins(result.get("running_freeze", []))
    diff = dependency_diff(running, freeze)
    if not running:
        problems.append("running worker image freeze not recorded")
    else:
        reviewed = {n for n in set(pins) | set(base_pins)
                    if (pins.get(n) or {}).get("version")
                    != (base_pins.get(n) or {}).get("version")}
        moved = set(diff["added"]) | set(diff["removed"]) | set(diff["changed"])
        for name in sorted(moved - reviewed):
            problems.append(f"{name} differs from the running image but is not in the "
                            "reviewed lock diff")
    return problems, diff


def verify_base(result: dict, base_change: bool = False) -> tuple[list[str], dict]:
    """The candidate sits on the pinned base, and that base is the running worker image's
    base (RootFS lower layers + PYTHON_VERSION) unless the base change was reviewed."""
    base = result.get("base_layers", "").split()
    candidate = result.get("candidate_layers", "").split()
    running = result.get("running_layers", "").split()
    base_py = result.get("base_python", "")
    candidate_py = result.get("candidate_python", "")
    running_py = result.get("running_python", "")
    problems = []
    if not base or not base_py:
        problems.append("base image layers / PYTHON_VERSION not recorded")
    if not candidate or candidate[:len(base)] != base:
        problems.append("candidate image is not built on the pinned base image layers")
    if candidate_py != base_py:
        problems.append(f"candidate PYTHON_VERSION {candidate_py!r} != base {base_py!r}")
    if not base_change:
        if not running:
            problems.append("running worker image layers not recorded")
        elif running[:len(base)] != base:
            problems.append("base RootFS layers differ from the running worker image's lower "
                            "layers (unreviewed base change)")
        if candidate_py != running_py:
            problems.append(f"candidate PYTHON_VERSION {candidate_py!r} != running "
                            f"{running_py!r} (unreviewed base change)")
    record = {"base_image_digest": result.get("base_image_digest"),
              "python_version": candidate_py, "running_python_version": running_py,
              "base_layers": base, "base_change_reviewed": base_change}
    return problems, record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("manifest", type=Path, nargs="?", default=REPO / ".release/manifest.json")
    parser.add_argument("--out", type=Path, default=REPO / ".release/stage.json")
    parser.add_argument("--dry-run", action="store_true", help="print the host commands only")
    parser.add_argument("--full-build", action="store_true",
                        help="reviewed dependency change: networked build from the hash lock")
    args = parser.parse_args(argv)
    pins: dict[str, dict] = {}
    base_pins: dict[str, dict] = {}
    base_change = False
    try:
        p = plan(json.loads(args.manifest.read_text()), full_build=args.full_build)
        head = local_alembic_head(p["revision"])
        if p["full_build"]:
            pins, p["base_ref"] = full_build_preflight(p["revision"])
            base_change = reviewed_base_change(revision_file(p["base"], "backend/Dockerfile"),
                                               revision_file(p["revision"],
                                                             "backend/Dockerfile"))
            base_lock = revision_file(p["base"], RUNTIME_LOCK)
            base_pins = lock_pins(base_lock) if base_lock else {}
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit("NO-STAGE: " + str(error)) from None
    template = FULL_DOCKERFILE if p["full_build"] else DOCKERFILE
    dockerfile = template.format(rev=p["revision"], base=p["base_tag"])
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
               "mode": "full-build" if p["full_build"] else "offline",
               "image_id": result.get("image"), "tags": p["tags"], "alembic_head": head,
               "host_script_sha256": result["hashes"]}
    if p["full_build"]:
        extra, diff = verify_full_build(result, pins, base_pins)
        base_problems, base_record = verify_base(result, base_change)
        problems += extra + base_problems
        summary.update({"dependency_files": p["dependency_files"],
                        "base_image_ref": p["base_ref"], **base_record,
                        "pip_freeze": result["freeze"],
                        "dependency_diff_vs_running": diff})
    summary.update({"problems": problems, "verdict": "STAGED" if not problems else "NO-STAGE"})
    write_json(args.out, summary)
    print(json.dumps(summary, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Prepare only toolchains and package caches. Never run a project's scripts online."""
import hashlib
import json
from pathlib import Path
import re
import subprocess as sp
import tempfile

DOCKER = ("docker", "--context", "orbstack")
RECIPE = Path(__file__).with_name("tools.Dockerfile")
# Every command in the online stage is fixed by the installed tool, never by the working tree.
NPM = "npm ci --ignore-scripts --no-fund --no-audit"
PNPM = "pnpm install --frozen-lockfile --ignore-scripts"
BUN = "bun install --frozen-lockfile --ignore-scripts"
PROFILES = {"node22": NPM, "node24": NPM, "pg18": NPM, "site": NPM, "astro": NPM,
            "pnpm10": PNPM, "pnpm11": PNPM, "bun": BUN, "bun_latest": BUN,
            "blood": "blood pkg fetch", "git": "true"}
MANIFEST = re.compile(r"(?:(?:packages|apps|services)/[A-Za-z0-9@_.-]+/)?package\.json")
LOCK = {NPM: ["package-lock.json"], PNPM: ["pnpm-lock.yaml", "pnpm-workspace.yaml"],
        BUN: ["bun.lock"], "blood pkg fetch": ["package.blood", "package.lock"], "true": []}


def git(*args):
    return sp.check_output(["git", "--no-replace-objects", *args], timeout=45)


def available():
    def ask(*args):
        return sp.check_output([*DOCKER, *args], timeout=5, text=True, stderr=sp.DEVNULL).strip()
    try:
        endpoint = ask("context", "inspect", "orbstack", "--format", "{{.Endpoints.docker.Host}}")
        return (endpoint.startswith("unix:///") and ask("info", "--format", "{{.OperatingSystem}}") == "OrbStack"
                and re.search(r"(?m)^Driver:\s+docker$", ask("buildx", "inspect", "orbstack")) is not None)
    except (sp.SubprocessError, OSError):
        return False


def prepared(image):
    if not re.fullmatch("sha256:[0-9a-f]{64}", image):
        return False
    return sp.run([*DOCKER, "image", "inspect", image], timeout=5, stdout=sp.DEVNULL,
                  stderr=sp.DEVNULL).returncode == 0


def manifests(sha, profile):
    command = PROFILES[profile]
    prefix = "site/" if profile == "site" else ""
    paths = set(LOCK[command])
    if command in (NPM, PNPM, BUN):
        paths.add("package.json")
        files = git("ls-tree", "-rz", "--name-only", sha, "--", prefix or ".").decode().split("\0")
        paths.update(f[len(prefix):] for f in files if f.startswith(prefix) and MANIFEST.fullmatch(f[len(prefix):]))
    return {path: git("cat-file", "blob", sha + ":" + prefix + path) for path in sorted(paths)}


def fingerprint(profile, files):
    digest = hashlib.sha256(profile.encode())
    for name, content in files.items():
        digest.update(name.encode() + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()


def validate_inputs(profile, files):
    # Enrollment is manual and requires reviewed manifests. Reject unexpected
    # dependency sources, package manager versions and executable pnpm extensions.
    for name, data in files.items():
        if any(part in ("", ".", "..") for part in name.split("/")):
            raise ValueError("Unexpected package path")
        if name == "package-lock.json":
            packages = json.loads(data)["packages"]
            if profile == "pg18" and not packages.get("node_modules/@prisma/engines-version", {}).get(
                    "version", "").endswith("-6.3c6e192761c0362d496ed980de936e2f3cebcd3a"):
                raise ValueError("Prisma engine changed. Refresh the pinned toolchain first.")
            for pkg in packages.values():
                url = pkg.get("resolved")
                if url and not pkg.get("link") and not url.startswith("https://registry.npmjs.org/"):
                    raise ValueError("Non-registry dependency. Use Blacksmith.")
        if name == "package.json" and profile in ("pnpm10", "pnpm11"):
            expected = {"pnpm10": "pnpm@10.26.0", "pnpm11": "pnpm@11.21.0"}[profile]
            if json.loads(data).get("packageManager") != expected:
                raise ValueError("Unexpected pnpm version")
        if name == "pnpm-workspace.yaml" and re.search(
                rb"(?im)^\s*[^#\n]*(?:registry|configDependencies|pnpmfile|plugins|proxy|token)\s*:", data):
            raise ValueError("pnpm requires an unsupported configuration")
        if name == "pnpm-lock.yaml":
            # Only ignore pnpm's deprecation messages, including YAML block text.
            data = re.sub(rb"(?m)^    deprecated: [|>][-+]?\n(?:      [^\n]*\n)*", b"", data)
            data = re.sub(rb"(?m)^    deprecated: [^\n]*$", b"", data)
        if name == "package.lock":
            data = data.replace(b'url: "https://github.com/anomalyco/blood.git"', b'')
        if name in ("pnpm-lock.yaml", "pnpm-workspace.yaml", "bun.lock", "package.blood", "package.lock") and re.search(
                rb"(?:https?://(?!registry\.npmjs\.org/)|git\+|git@|git://|ssh://|file://)", data, re.I):
            raise ValueError("Non-registry dependency. Use Blacksmith.")


def prepare(repository, profile, files):
    if not available():
        raise RuntimeError("Local OrbStack is unavailable")
    base = {"site": "node24", "git": "node24"}.get(profile, profile)
    if base not in PROFILES:
        raise ValueError("Unknown toolchain")
    validate_inputs(profile, files)
    with tempfile.TemporaryDirectory(prefix="dxd-tools-") as folder:
        work = Path(folder)
        ctx = work / "input"
        ctx.mkdir()
        for name, data in files.items():
            path = ctx / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
        dockerfile = RECIPE.read_text() + f"""
FROM {base} AS tools
RUN install -d -o 1000 -g 1000 /home/ci /work /deps
ENV HOME=/home/ci CI=true
USER 1000:1000
WORKDIR /deps
COPY --chown=1000:1000 . .
RUN {PROFILES[profile]} && rm -rf /deps/*
ENTRYPOINT []
WORKDIR /work
"""
        iid = work / "image"
        sp.run([*DOCKER, "buildx", "build", "--builder", "orbstack", "--platform", "linux/arm64",
                "--target", "tools", "--load", "--iidfile", iid, "--tag", "dxd-device/" + repository.split("/")[1],
                "-f", "-", ctx], input=dockerfile.encode(), check=True, timeout=900)
        ref = iid.read_text().strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", ref):
            raise ValueError("Invalid image ID")
        return ref

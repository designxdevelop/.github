"""Run a reviewed, signed main push in local OrbStack. No listener or Actions runner."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess as sp
import sys
import tempfile
import time

# The installed command runs under python -I, never import from the checkout.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import images
from images import DOCKER, git
import receipt

CONFIG = Path.home() / ".config/dxd-ci"
KEY = CONFIG / "receipt"
COMMITS = CONFIG / "commits"
SCRIPT = ".github/device-ci.sh"
HOOK = "hook.dxd-device-ci"
MAIN = receipt.MAIN


class Unavailable(Exception):
    """No check was performed. Trust only the full hosted workflow."""


class Failed(Exception):
    """Never retry a failing check on another machine."""


def oid(ref):
    return git("rev-parse", "--verify", ref).decode().strip()


def repository(url):
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                         r"(designxdevelop/[A-Za-z0-9_.-]+?)(?:\.git)?", url)
    if not match:
        raise Unavailable("not a DXD GitHub remote")
    return match[1]


def current():
    return repository(git("remote", "get-url", "--push", "origin").decode().strip())


def state_path():
    return Path(git("rev-parse", "--git-common-dir").decode().strip()).resolve() / "dxd-ci.json"


def definition(sha):
    text = git("cat-file", "blob", sha + ":" + SCRIPT).decode()
    match = re.search(r"(?m)^# dxd-ci: ([\w.-]+\.ya?ml) ([\w-]+) ([a-z0-9_]+)$", text)
    if not match or match[3] not in images.PROFILES:
        raise Unavailable("unknown check definition")
    workflow, job, profile = match.groups()
    return dict(workflow=workflow, job=job, profile=profile, script=oid(f"{sha}:{SCRIPT}"),
                workflow_id=oid(f"{sha}:.github/workflows/{workflow}"))


def trusted(sha, before, *, pinned_base=False):
    # A merge, a moved remote, or a commit signed by anyone else belongs on Blacksmith.
    if (sha if pinned_base else before) != oid("refs/remotes/origin/main") or before == sha:
        return False
    chain = git("rev-list", "--parents", "--max-count=21", before + ".." + sha).decode().splitlines()
    expected = sha
    for line in chain:
        parts = line.split()
        if len(parts) != 2 or parts[0] != expected:
            return False
        commit, expected = parts
        if b"\ngpgsig -----BEGIN SSH SIGNATURE-----" not in git("cat-file", "commit", commit).split(b"\n\n", 1)[0]:
            return False
        try:
            git("-c", "gpg.ssh.program=/usr/bin/ssh-keygen", "-c", f"gpg.ssh.allowedSignersFile={COMMITS}",
                "-c", "gpg.minTrustLevel=fully", "verify-commit", commit)
        except sp.CalledProcessError:
            return False
    return 0 < len(chain) <= 20 and expected == before


def target(remote, url, lines):
    if remote != "origin" or os.getenv("DXD_CI") == "hosted" or os.getenv("CI") or os.getenv("GITHUB_ACTIONS"):
        return None
    updates = [line.split() for line in lines]
    if len(updates) != 1 or len(updates[0]) != 4:
        return None
    local, sha, dest, before = updates[0]
    if (local not in (MAIN, "HEAD") or dest != MAIN or before == "0" * 40
            or not all(re.fullmatch(receipt.OID, s) for s in (sha, before))):
        return None
    state = json.loads(state_path().read_text())
    if (repository(url) != state["repo"] or current() != state["repo"] or git("symbolic-ref", "-q", "HEAD").strip() != MAIN.encode()
            or sha != oid(MAIN) or not trusted(sha, before)):
        raise Unavailable("only locally signed, linear main pushes qualify")
    if state["definition"]["profile"] == "site" and not git(
            "diff", "--name-only", before, sha, "--", "site", "alexa-relay", SCRIPT,
            ".github/workflows/" + state["definition"]["workflow"]):
        return None
    return state, sha, before


def pack(sha, full, dst):
    # No working tree, exported environment files, .git/config, hooks or credentials.
    # Send exact Git objects so a project can still inspect its real index and commit.
    args = [] if full else ["--no-walk"]
    ids = git("rev-list", "--objects", "--no-object-names", *args, sha)
    sp.run(["git", "--no-replace-objects", "pack-objects", "--stdout", "--compression=1"],
           input=ids, stdout=dst, check=True, timeout=120)
    dst.seek(0)


def check(image, sha, before, profile, *, log=None):
    if not re.fullmatch("sha256:[0-9a-f]{64}", image) or not images.available():
        raise Unavailable("start local OrbStack or use Blacksmith")
    full = profile == "git"
    # Never forward a proxy URL or its credentials from Docker's client configuration.
    no_proxy = [flag for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy")
                for variant in (name, name.upper()) for flag in ("-e", variant + "=")]
    command = """
        git init -q -b main
        git index-pack --stdin >/dev/null
        if [ "$1" = shallow ]; then echo "$GITHUB_SHA" >.git/shallow; fi
        git reset -q --hard "$GITHUB_SHA"
        test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
        test ! -S /var/run/docker.sock
        bash .github/device-ci.sh || exit 1
    """
    with tempfile.TemporaryFile() as src:
        pack(sha, full, src)
        # Docker create and start are separate so even a test that exits 75/125 is a failure.
        try:
            cid = sp.check_output([*DOCKER, "create", "--pull=never", "-i", "--network=none", "--cap-drop=ALL",
                                   "--security-opt=no-new-privileges", "--pids-limit=1024", "--cpus=5", "--memory=8g",
                                   "--user=1000:1000", *no_proxy, "-e", f"GITHUB_SHA={sha}", "-e", f"BASE_SHA={before}",
                                   "-e", "NEXT_TELEMETRY_DISABLED=1", "-e", "WRANGLER_SEND_METRICS=false",
                                   "-e", "TURBO_TELEMETRY_DISABLED=1", image, "bash", "-euc", command,
                                   "--", "full" if full else "shallow"], text=True, timeout=15).strip()
        except (OSError, sp.SubprocessError) as exc:
            raise Unavailable("no prepared container, run dxd-ci enable to refresh") from exc
        if not re.fullmatch(r"[0-9a-f]{64}", cid):
            raise Unavailable("missing container ID")
        try:
            sp.run([*DOCKER, "start", "-ai", cid], stdin=src, stdout=log, stderr=log, check=True, timeout=1800)
            status = sp.check_output([*DOCKER, "inspect", "--format", "{{.State.Status}}:{{.State.ExitCode}}", cid],
                                     text=True, timeout=10).strip()
            if status != "exited:0":
                raise Failed("the device did not confirm success")
        except (OSError, sp.SubprocessError) as exc:
            # A pre-launch engine error can fall back. A lost exit status cannot.
            if not isinstance(exc, sp.TimeoutExpired):
                with contextlib.suppress(OSError, sp.SubprocessError):
                    started = sp.check_output([*DOCKER, "inspect", "--format",
                                               "{{.State.Status}}:{{.State.StartedAt}}", cid],
                                              text=True, timeout=5).strip()
                    if started == "created:0001-01-01T00:00:00Z":
                        raise Unavailable("the container never started") from exc
            raise Failed(f"device check failed ({type(exc).__name__})") from exc
        finally:
            with contextlib.suppress(OSError, sp.SubprocessError):
                sp.run([*DOCKER, "rm", "-fv", cid], stdout=sp.DEVNULL, timeout=20, check=False)


def validate(state, sha):
    info = definition(sha)
    if info != state["definition"]:
        raise Unavailable("workflow or recipe changed, review it and run dxd-ci enable")
    profile = info["profile"]
    if images.fingerprint(profile, images.manifests(sha, profile)) != state["inputs"]:
        raise Unavailable("dependency inputs changed, run dxd-ci enable to refresh")


def verified(state, sha, before, *, log=None):
    validate(state, sha)
    info = state["definition"]
    print(f"Checking {state['repo']} {sha[:12]} offline in OrbStack…", flush=True)
    start = time.monotonic()
    check(state["image"], sha, before, info["profile"], log=log)
    elapsed = int(time.monotonic() - start)
    print(f"Passed {info['job']} in {elapsed}s.", flush=True)
    return elapsed


def pre_push(remote, url, lines):
    try:
        selected = target(remote, url, lines)
        if selected is None:
            return
        state, sha, before = selected
        info = state["definition"]
        # Keep successful pushes short. Show the complete failure before stopping.
        verbose = os.getenv("DXD_CI") == "verbose"
        output = contextlib.nullcontext() if verbose else tempfile.TemporaryFile(mode="w+", errors="replace")
        with output as log:
            try:
                elapsed = verified(state, sha, before, log=log)
            except Failed:
                if log is not None:
                    with contextlib.suppress(OSError, UnicodeError):
                        log.seek(0)
                        shutil.copyfileobj(log, sys.stderr)
                raise
        proof = receipt.sign(KEY, state["repo"], info["workflow"], info["job"], before, sha, elapsed)
        # The variable is public data. Only the signature authorizes reuse, never access to the variable.
        sp.run(["gh", "variable", "set", "DXD_CI_RECEIPT", "--repo", state["repo"], "--body", proof],
               check=True, timeout=15)
        print("Device receipt sent. Blacksmith will verify the exact push.")
    except (Unavailable, OSError, sp.SubprocessError, ValueError, KeyError) as exc:
        # Do not print a subprocess invocation containing a receipt.
        detail = str(exc) if isinstance(exc, Unavailable) else type(exc).__name__
        print(f"Using Blacksmith ({detail}).", file=sys.stderr)


LAUNCHER = Path.home() / ".local/bin/dxd-ci"


def hook_command():
    quoted = shlex.quote(str(LAUNCHER))
    return f"test ! -x {quoted} || {quoted} pre-push"


def has_hook():
    # Never displace a global, inherited or unrelated local hook.
    expected = {HOOK + ".command": hook_command(), HOOK + ".event": "pre-push"}
    results = []
    for scope in ([], ["--local"]):
        try:
            lines = git("config", *scope, "-z", "--get-regexp", r"^hook\.dxd-device-ci\.").decode().split("\0")
        except sp.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
            lines = []
        values = [line.split("\n", 1) for line in lines if line]
        if values and (len(values) != 2 or dict(values) != expected):
            raise Unavailable("another hook already uses the dxd-device-ci name")
        results.append(bool(values))
    if results[0] != results[1]:
        raise Unavailable("the device hook should only be installed locally")
    return results[0]


def ready_hook():
    if not os.access(LAUNCHER, os.X_OK):
        raise Unavailable("install the device command first")
    installed = has_hook()
    args = [] if installed else ["-c", HOOK + ".command=:", "-c", HOOK + ".event=pre-push"]
    if b"dxd-device-ci" not in git(*args, "hook", "list", "pre-push").splitlines():
        raise Unavailable("this Git does not support configurable hooks")
    return installed


def signer():
    if not KEY.is_file() or not COMMITS.is_file():
        raise Unavailable("missing device signer or approved commit keys")
    pub = " ".join(KEY.with_suffix(".pub").read_text().split()[:2])
    if "dxd " + pub not in receipt.SIGNERS.read_text().splitlines():
        raise Unavailable("this device has no matching verifier")


def save(state, installed):
    path = state_path()
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        json.dump(state, tmp, indent=2)
        tmp.write("\n")
    added = []
    try:
        if not installed:
            for key, value in ((".command", hook_command()), (".event", "pre-push")):
                git("config", "--local", HOOK + key, value)
                added.append((key, value))
        if not ready_hook():
            raise Unavailable("could not enable the device hook")
        os.replace(tmp.name, path)
    except Exception:
        Path(tmp.name).unlink(missing_ok=True)
        for key, value in reversed(added):
            git("config", "--local", "--fixed-value", "--unset", HOOK + key, value)
        raise


def enable(from_origin):
    installed = ready_hook()
    repo = current()
    remote = oid("refs/remotes/origin/main")
    sha = remote if from_origin else oid("HEAD")
    if not from_origin and git("symbolic-ref", "-q", "HEAD").strip() != MAIN.encode():
        raise Unavailable("enroll from reviewed main")
    before = remote if remote != sha else oid(sha + "^")
    if not trusted(sha, before, pinned_base=(sha == remote)):
        raise Unavailable("enroll from a reviewed, signed main commit")
    signer()
    info = definition(sha)
    profile = info["profile"]
    files = images.manifests(sha, profile)
    state = dict(repo=repo, definition=info, inputs=images.fingerprint(profile, files),
                 image=images.prepare(repo, profile, files))
    verified(state, sha, before)
    save(state, installed)
    print(f"Enabled for {repo}. Use git push normally.")


def disable():
    if has_hook():
        git("config", "--local", "--fixed-value", "--unset", HOOK + ".event", "pre-push")
        git("config", "--local", "--fixed-value", "--unset", HOOK + ".command", hook_command())
    state_path().unlink(missing_ok=True)
    print("Blacksmith only.")


def workspace_status(root):
    # Only report existing local enrollments. Never discover or fetch remote work.
    folders = sorted(p for p in root.iterdir() if not p.is_symlink() and not (p / ".git").is_symlink()
                     and (p / ".git/dxd-ci.json").is_file())
    if not folders:
        print("No enrolled checkouts here. Run dxd-ci inside a repository.")
        return
    for folder in folders:
        result = sp.run([sys.executable, "-I", "-B", HERE / "device.py", "status"], cwd=folder,
                        stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
        lines = result.stdout.splitlines()
        print(f"{folder.name:<26} {lines[-1] if lines else 'Status unavailable'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", default="status", choices=("status", "check", "enable", "disable", "pre-push"))
    parser.add_argument("remote", nargs="?")
    parser.add_argument("url", nargs="?")
    parser.add_argument("--from-origin", action="store_true", help="enroll reviewed origin/main without touching this worktree")
    args = parser.parse_args()
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        if args.mode == "pre-push":
            pre_push(args.remote, args.url, sys.stdin)
            return
        if args.mode == "enable":
            enable(args.from_origin)
            return
        if args.mode == "disable":
            disable()
            return
        if not Path(".git").exists() and not os.getenv("GIT_DIR"):
            repo = sp.run(["git", "rev-parse", "--show-toplevel"], text=True, capture_output=True, timeout=5)
            if repo.returncode == 0:
                os.chdir(repo.stdout.strip())
            elif args.mode == "status":
                workspace_status(Path.cwd())
                return
        if not state_path().is_file():
            raise Unavailable("no local enrollment")
        state = json.loads(state_path().read_text())
        if state["repo"] != current():
            raise Unavailable("origin changed")
        sha, remote = oid("HEAD"), oid("refs/remotes/origin/main")
        if not ready_hook():
            raise Unavailable("no local hook")
        signer()
        if args.mode == "status":
            if git("symbolic-ref", "-q", "HEAD").strip() != MAIN.encode():
                raise Unavailable("only signed main pushes run locally")
            if sha != remote:
                behind = int(git("rev-list", "--count", sha + ".." + remote))
                if behind:
                    raise Unavailable(f"enrolled, main is {behind} behind origin/main")
                if not trusted(sha, remote):
                    raise Unavailable("the local commits are not a signed, linear main update")
            validate(state, sha)
            if not images.available() or not images.prepared(state["image"]):
                raise Unavailable("start OrbStack or run dxd-ci enable to refresh")
            print(state["repo"], state["definition"]["job"], "ready in OrbStack")
            return
        before = remote if sha != remote else oid(sha + "^")
        if not trusted(sha, before, pinned_base=(sha == remote)):
            raise Unavailable("unverified commit")
        verified(state, sha, before)
    except (Unavailable, OSError, RuntimeError, ValueError, KeyError, sp.SubprocessError) as exc:
        print("Blacksmith:", exc, file=sys.stderr)
        return 0 if args.mode == "status" else 2
    except Failed as exc:
        print(f"STOP: {exc}. No receipt sent.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

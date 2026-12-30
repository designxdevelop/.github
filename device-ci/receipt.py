"""Only the device supervisor can issue a receipt. The hosted side has a public key."""
import base64
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile
import time

SIGNERS = Path(__file__).with_name("allowed_signers")
NAMESPACE = "dxd-device-ci-v1"
MAIN = "refs/heads/main"
OID = r"[0-9a-f]{40}"


def payload(repo, workflow, job, before, sha, created, elapsed):
    return f"{repo}\n{workflow}\n{job}\n{MAIN}\n{before}\n{sha}\n{created}\n{elapsed}\n".encode("ascii")


def sign(key, repo, workflow, job, before, sha, elapsed):
    created = int(time.time())
    message = payload(repo, workflow, job, before, sha, created, elapsed)
    signature = sp.check_output(["ssh-keygen", "-Y", "sign", "-q", "-n", NAMESPACE, "-f", key],
                                input=message, timeout=10, env={"PATH": "/usr/bin:/bin"})
    return f"{created}.{elapsed}." + base64.b64encode(signature).decode("ascii")


def verify(env):
    """An absent, stale, mismatched or unreadable proof is a cache miss."""
    if (env.get("GITHUB_EVENT_NAME") != "push" or env.get("GITHUB_REF") != MAIN
            or env.get("GITHUB_RUN_ATTEMPT") != "1"):
        return None
    repo, before, sha = (env.get(key, "") for key in ("GITHUB_REPOSITORY", "DEVICE_BEFORE", "GITHUB_SHA"))
    workflow = re.fullmatch(re.escape(repo) + r"/\.github/workflows/([\w.-]+\.ya?ml)@" + MAIN,
                            env.get("GITHUB_WORKFLOW_REF", ""))
    if (not workflow or not re.fullmatch(r"designxdevelop/[A-Za-z0-9_.-]+", repo)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", env.get("DEVICE_JOB", ""))
            or not re.fullmatch(OID, sha)
            or not re.fullmatch(OID, before) or before in (sha, "0" * 40)):
        return None
    try:
        raw = env.get("DEVICE_RECEIPT", "")
        if not re.fullmatch(r"[0-9]{10}\.[0-9]{1,5}\.[a-zA-Z0-9+/=]{1,2048}", raw):
            return None
        created, elapsed, signature = raw.split(".")
        if not -60 <= time.time() - int(created) <= 1800:
            return None
        message = payload(repo, workflow[1], env["DEVICE_JOB"], before, sha, created, elapsed)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "receipt.sig"
            path.write_bytes(base64.b64decode(signature, validate=True))
            sp.run(["ssh-keygen", "-Y", "verify", "-q", "-n", NAMESPACE, "-f", SIGNERS,
                    "-I", "dxd", "-s", path], input=message, capture_output=True, check=True, timeout=10)
        return int(elapsed)
    except (ValueError, KeyError, OSError, sp.SubprocessError):
        return None


if __name__ == "__main__":
    result = verify(os.environ)
    if result is None:
        print("No matching device check. Running on Blacksmith.")
    else:
        print(f"Verified the device check for {os.environ['GITHUB_SHA']} ({result}s).")
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("verified=true", file=output)

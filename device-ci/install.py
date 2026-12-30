"""Install a reviewed copy outside the worktree, without changing any repository."""
import os
from pathlib import Path
import shlex
import sys
import tempfile

SOURCE = Path(__file__).resolve().parent
RUNTIME = Path.home() / ".local/share/dxd-ci"
COMMAND = Path.home() / ".local/bin/dxd-ci"
MARKER = "# DXD device CI launcher"


def install():
    if COMMAND.is_symlink() or (COMMAND.exists() and MARKER not in COMMAND.read_text().splitlines()):
        raise SystemExit(f"Another program owns {COMMAND}")
    if RUNTIME.is_symlink() or (RUNTIME.exists() and not (RUNTIME / ".managed").is_file()):
        raise SystemExit(f"Another installation owns {RUNTIME}")
    COMMAND.parent.mkdir(parents=True, exist_ok=True)
    RUNTIME.mkdir(parents=True, exist_ok=True, mode=0o700)
    (RUNTIME / ".managed").touch()
    for name in ("device.py", "receipt.py", "images.py", "allowed_signers", "tools.Dockerfile"):
        with tempfile.NamedTemporaryFile(dir=RUNTIME, delete=False) as tmp:
            tmp.write((SOURCE / name).read_bytes())
        os.replace(tmp.name, RUNTIME / name)
    # A missing interpreter after an upgrade must not prevent ordinary pushes.
    python = shlex.quote(sys.executable)
    driver = shlex.quote(str(RUNTIME / "device.py"))
    with tempfile.NamedTemporaryFile(mode="w", dir=COMMAND.parent, delete=False) as tmp:
        tmp.write(f'''#!/bin/sh
{MARKER}
if [ ! -x {python} ] || [ ! -r {driver} ]; then
    echo "DXD device CI missing. Using Blacksmith." >&2
    [ "$1" = pre-push ] && exit 0
    exit 2
fi
exec {python} -I -B {driver} "$@"
''')
    os.chmod(tmp.name, 0o700)
    os.replace(tmp.name, COMMAND)
    print(f"Installed {COMMAND}. Use dxd-ci enable in a reviewed checkout.")


if __name__ == "__main__":
    install()

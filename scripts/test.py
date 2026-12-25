"""Run the tests in Docker, without network: python scripts/test.py [pytest arguments]."""

import hashlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# More would mostly wait for each other, and take the computer from its owner.
MOST_PROCESSES = 8
# A mounted folder is slow to read, above all on Windows, and every test that starts the
# service reads it again. So the tests run on a copy in memory, compiled once.
_RUN = (
    "cd /tmp/repo && python -m compileall -q src && export PYTHONPATH=/tmp/repo/src"
    ' && exec python -m pytest -p no:cacheprovider "$@"'
)


def copy_command(source: str, target: str) -> str:
    """Copy through a file, not a pipe: a pipe would hide that the reading failed."""
    return (f"mkdir {target} && tar -C {source} --exclude=.git -cf {target}.tar ."
            f" && tar -C {target} -xf {target}.tar")


def main() -> int:
    parts = [(ROOT / name).read_bytes() for name in ("Dockerfile", "requirements-test.lock")]
    image = f"kazimiesh-test:{hashlib.sha256(b'|'.join(parts)).hexdigest()[:12]}"
    found = subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0
    if not found:
        built = subprocess.run(["docker", "build", "-q", "--target", "test", "-t", image, str(ROOT)])
        if built.returncode:
            return built.returncode
    command = ["docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL",
               "--tmpfs", "/tmp:exec",  # some tests put a program of their own there
              
               "--mount", f"type=bind,source={ROOT},target=/app,readonly", image,
               "sh", "-c", f"{copy_command('/app', '/tmp/repo')} && {_RUN}", "sh", *parallel(sys.argv[1:]), *sys.argv[1:]]
    return subprocess.run(command).returncode


def parallel(arguments: list[str]) -> list[str]:
    """Run independent tests side by side, unless the caller says how to run them."""
    if any(a.startswith(("-n", "--numprocesses", "--dist", "--pdb", "-s")) for a in arguments):
        return []
    # A file stays in one process: its tests may share what was built once.
    return ["-n", str(min(MOST_PROCESSES, max(1, (os.cpu_count() or 2) // 2))), "--dist", "loadfile"]


if __name__ == "__main__":
    sys.exit(main())

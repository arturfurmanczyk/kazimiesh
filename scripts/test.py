"""Run the tests in Docker, without network: python scripts/test.py [pytest arguments]."""

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    parts = [(ROOT / name).read_bytes() for name in ("Dockerfile", "requirements.lock")]
    image = f"platnerz-test:{hashlib.sha256(b'|'.join(parts)).hexdigest()[:12]}"
    found = subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0
    if not found:
        built = subprocess.run(["docker", "build", "-q", "--target", "test", "-t", image, str(ROOT)])
        if built.returncode:
            return built.returncode
    command = ["docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL",
               "--tmpfs", "/tmp",
               "--mount", f"type=bind,source={ROOT},target=/app,readonly", image,
               "python", "-m", "pytest", "-p", "no:cacheprovider", *sys.argv[1:]]
    return subprocess.run(command).returncode


if __name__ == "__main__":
    sys.exit(main())

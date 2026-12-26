"""Open the panel with invented cards: python tests/web/demo_panel.py [port]

It runs in the test image, listens only on this computer and prints a new password
on every start. Stop it with Ctrl+C. Nothing is saved.
"""

import hashlib
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def image_name() -> str:
    parts = [(ROOT / name).read_bytes() for name in ("Dockerfile", "requirements-test.lock")]
    return f"kazimiesh-test:{hashlib.sha256(b'|'.join(parts)).hexdigest()[:12]}"


def in_docker(port: int) -> int:
    image = image_name()
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        print("Run the tests once first: python scripts/test.py -q")
        return 1
    command = ["docker", "run", "--rm", "--init", "--cap-drop", "ALL",
               "--publish", f"127.0.0.1:{port}:8000",
               "--mount", f"type=bind,source={ROOT},target=/app,readonly", image,
               "python", "tests/web/demo_panel.py", str(port), "--serve"]
    return subprocess.run(command).returncode


def serve(port: int) -> None:
    import uvicorn
    from argon2 import PasswordHasher
    from fake_cards import PROBLEMS, sample_cards

    from kazimiesh.web.app import WebConfig, create_app

    password = secrets.token_urlsafe(9)
    config = WebConfig(PasswordHasher().hash(password), f"http://localhost:{port}",
                       secure_cookies=False)
    app = create_app(sample_cards(), config, lambda: datetime.now(UTC), problem_of=PROBLEMS.get)
    print(f"\nOpen http://localhost:{port}\nPassword: {password}\n", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")


if __name__ == "__main__":
    arguments = [a for a in sys.argv[1:] if a != "--serve"]
    chosen = int(arguments[0]) if arguments else 8000
    if "--serve" in sys.argv:
        serve(chosen)
    else:
        sys.exit(in_docker(chosen))

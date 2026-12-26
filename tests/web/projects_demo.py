"""Open the panel with invented projects: python tests/web/projects_demo.py [port] [pl]

The demo shop has its whole story; "my-app" has data, a card and a failed download; "new-app" has
nothing yet. It runs in the test image, listens only on this computer and prints a new password
on every start. Stop it with Ctrl+C. Nothing is saved.
"""

import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from demo_panel import ROOT, image_name


def in_docker(port: int, language: str) -> int:
    image = image_name()
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        print("Run the tests once first: python scripts/test.py -q")
        return 1
    # As the tests do: on a copy, because the workshop of the demo cannot work on the mounted folder.
    start = ('mkdir /tmp/repo && tar -C /app --exclude=.git -cf - src tests | tar -C /tmp/repo -xf -'
             ' && cd /tmp/repo && export PYTHONPATH=/tmp/repo/src:/tmp/repo/tests/web'
             ' && exec python tests/web/projects_demo.py "$@" --serve')
    command = ["docker", "run", "--rm", "--init", "--cap-drop", "ALL", "--name", f"kazimiesh-projects-demo-{port}",
               "--publish", f"127.0.0.1:{port}:8000", "--tmpfs", "/tmp:exec",
               "--mount", f"type=bind,source={ROOT},target=/app,readonly", image,
               "sh", "-c", start, "sh", str(port), language]
    return subprocess.run(command).returncode


def serve(port: int, language: str) -> None:
    import secrets

    import uvicorn
    from argon2 import PasswordHasher

    from kazimiesh.analytics.report import report
    from kazimiesh.cards.store import SqliteCards, load_problem
    from kazimiesh.changes.desk import ChangeDesk
    from kazimiesh.core.export import parse_export
    from kazimiesh.core.settings import AppSettings, Source
    from kazimiesh.core.types import ProblemState
    from kazimiesh.demo.run import build
    from kazimiesh.demo.world import calls, export
    from kazimiesh.signals.queue import SqliteQueue
    from kazimiesh.signals.store import SqliteSignals
    from kazimiesh.web.app import WebConfig, create_app
    from kazimiesh.web.projects import Projects

    from fake_cards import fix_draft

    now = datetime.now(UTC)
    with tempfile.TemporaryDirectory() as folder:
        conn, settings, _ = build(Path(folder), now, language)
        others = tuple(AppSettings(app_id, name, Source("server.invalid", "kazimiesh"), folder)
                       for app_id, name in (("my-app", "My app"), ("new-app", "New app")))
        settings = replace(settings, apps=settings.apps + others)
        queue = SqliteQueue(conn, settings)
        cards = SqliteCards(conn, queue, settings)
        yesterday = now - timedelta(days=1)
        rows = lambda day: (calls(day, "order.create", 120) + calls(day, "order.create", 12, "internal_error")
                            + calls(day, "report.send", 80) + calls(day, "report.send", 9, "timeout"))
        SqliteSignals(conn).save(
            "my-app", parse_export(export(yesterday.date(), 20, rows, version="0.9.2", service="my-app")), yesterday)
        conn.execute("INSERT INTO fetches (app_id, fetched_at, row_count, rejected, error)"
                     " VALUES ('my-app', ?, 0, '[]', 'exit_255')", (now.strftime("%Y-%m-%dT%H:%M:%SZ"),))
        queue.refresh("my-app", now.date())
        first = conn.execute("SELECT id FROM problems WHERE app_id = 'my-app' ORDER BY id").fetchone()[0]
        cards.create("my-app", fix_draft(first, language="en"), now)
        queue.set_state(first, ProblemState.HAS_CARD)

        password = secrets.token_urlsafe(9)
        config = WebConfig(PasswordHasher().hash(password), f"http://localhost:{port}",
                           secure_cookies=False, demo=True)
        app = create_app(cards, config, lambda: datetime.now(UTC), problem_of=partial(load_problem, conn),
                         desk=ChangeDesk(conn, settings), projects=Projects(conn, settings),
                         analytics=lambda filters: report(conn, filters, datetime.now(UTC), count_demo=True))
        print(f"\nOpen http://localhost:{port}\nPassword: {password}\n", flush=True)
        uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")


if __name__ == "__main__":
    arguments = [a for a in sys.argv[1:] if a != "--serve"]
    chosen = int(arguments[0]) if arguments else 8000
    spoken = arguments[1] if len(arguments) > 1 else "en"
    if "--serve" in sys.argv:
        serve(chosen, spoken)
    else:
        sys.exit(in_docker(chosen, spoken))

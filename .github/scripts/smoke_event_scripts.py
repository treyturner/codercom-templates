"""Run the rendered event startup scripts from the mocked Codex template plan."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path


WORKERS = {
    "coder_script.github_event_tasks[0]": ("github_events", "app_server_unavailable"),
    "coder_script.keep_workflows_alive[0]": ("keep_workflows_alive", "github_credential_unavailable"),
    "coder_script.dependabot_batches[0]": ("dependabot", "app_server_unavailable"),
}


def rendered_scripts(plan_path):
    with plan_path.open() as stream:
        for line in stream:
            message = json.loads(line)
            if message.get("type") == "test_plan" and message.get("@testrun") == "event_script_sizes":
                return {change["address"]: change["change"]["after"]["script"]
                        for change in message["test_plan"]["resource_changes"] if change["address"] in WORKERS}
    raise SystemExit("Missing Terraform plan for event_script_sizes")


def run(command, env, home):
    result = subprocess.run(command, env=env, cwd=home, capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise SystemExit(f"Startup exited with status {result.returncode}\n{result.stdout}{result.stderr}")
    return [json.loads(line) for line in result.stdout.splitlines()]


def smoke(scripts, home):
    uv = home / "uv"
    # CI provides the same pinned Python dependencies in a disposable venv.
    # Keep the worker and its arguments intact while avoiding uv downloads.
    uv.write_text(
        '#!/bin/bash\nset -eu\n'
        '[[ "$1 $2 $3 $4 $5" == "run --no-project --python /usr/bin/python3 --script" ]]\n'
        f'shift 5\nexec {shlex.quote(sys.executable)} -B "$@"\n'
    )
    uv.chmod(0o700)
    env = {"HOME": str(home), "PATH": os.defpath, "CODEX_HOME": str(home / ".codex"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    pause = home / ".local/state/github-event-tasks/paused"
    pause.parent.mkdir(parents=True)
    cli = home / ".local/bin/github-event-tasks"
    if scripts.keys() != WORKERS.keys():
        raise SystemExit(f"Unexpected event startup scripts: {sorted(scripts)}")
    for address, (poller, missing_dependency) in WORKERS.items():
        script = scripts[address]
        if len(script.encode()) > 96 * 1024 or "/usr/local/bin/uv" not in script:
            raise SystemExit(f"Startup size or interpreter path changed for {address}")
        script = script.replace("/usr/local/bin/uv", shlex.quote(str(uv)))
        pause.touch()
        paused = run(["/bin/bash", "-c", script], env, home)
        if {"event": "github_event_poll_disabled_override", "poller": poller} not in paused:
            raise SystemExit(f"{address} did not honor the workspace pause: {paused}")
        pause.unlink()
        startup = run(["/bin/bash", "-c", script], env, home)
        if missing_dependency not in {event["event"] for event in startup}:
            raise SystemExit(f"{address} did not report the missing dependency: {startup}")
        missing_watch = {"event": "watch_owned_failed", "repo": None, "reason": "missing notifications-token"}
        if address == "coder_script.github_event_tasks[0]" and missing_watch not in startup:
            raise SystemExit(f"Scheduled Watch preview did not report its missing credential: {startup}")
        print(f"{address} passed its startup and pause smoke checks ({len(scripts[address].encode())} bytes)")
    if cli.stat().st_mode & 0o777 != 0o700:
        raise SystemExit("Installed CLI executable has unexpected permissions")
    status = run([str(cli), "--status"], env, home)
    if not any(event["event"] == "github_event_app_server" and event["available"] is False for event in status):
        raise SystemExit(f"Installed CLI status did not report the missing socket: {status}")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="event-script-smoke-") as scratch:
        smoke(rendered_scripts(Path(sys.argv[1])), Path(scratch))

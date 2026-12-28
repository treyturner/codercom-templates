import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import unix_serve

import dependabot
import poll


THREAD = "01a268b6-29c7-7ff0-8991-c20be7d87675"


class UnixAppServerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.socket = self.root / "rpc.sock"
        self.calls = []
        self.turns = []
        self.reject = None
        self.drop_turn_response = False
        self.padding = 0
        server = self.enterContext(unix_serve(self.handle, str(self.socket)))
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        self.addCleanup(runner.join, 2)
        self.addCleanup(server.shutdown)

    def handle(self, ws):
        try:
            for raw in ws:
                message = json.loads(raw)
                method = message["method"]
                if "id" not in message:
                    continue
                params = message["params"]
                self.calls.append(method)
                if method == self.reject:
                    self.reject = None
                    ws.send(json.dumps({"id": message["id"], "error": {"code": -32001, "message": "private"}}))
                    continue
                result = {}
                if method == "thread/start":
                    result = {"thread": {"id": THREAD}}
                elif method == "turn/start":
                    turn = {"id": "turn-1", "status": "completed", "items": [
                        {"type": "userMessage", "content": params["input"]}]}
                    self.turns.append(turn)
                    result = {"turn": turn}
                    if self.drop_turn_response:
                        ws.close()
                        return
                elif method == "thread/read":
                    result = {"thread": {"turns": self.turns, "padding": "z" * self.padding}}
                elif method == "thread/loaded/list":
                    result = {"data": [THREAD]}
                ws.send(json.dumps({"id": message["id"], "result": result}))
        except ConnectionClosed:
            pass

    def test_lost_turn_reply_reconciles_with_large_history_after_worker_restart(self):
        path = self.root / "requests.sqlite3"
        source = poll.PHAZERVILLE_SOURCE
        self.drop_turn_response = True
        prompt = "repair the exact checkout"
        with closing(poll.connect_store(path)) as db, poll.app_server(self.socket) as app:
            poll.enqueue(db, source, {"fork_sha": "a" * 40, "upstream_sha": "b" * 40, "run_id": 42})
            request = db.execute("SELECT * FROM requests").fetchone()
            with self.assertRaisesRegex(poll.AppTransportError, "turn/start disconnected"):
                poll.drive_task(db, request, app, self.root, "repair", prompt)
        self.padding = 1_080_000
        with closing(poll.connect_store(path)) as db, poll.app_server(self.socket) as app:
            request = db.execute("SELECT * FROM requests").fetchone()
            self.assertEqual(request["phase"], "starting_turn")
            poll.reconcile_turn(db, request, app, prompt)
            self.assertEqual(tuple(db.execute("SELECT phase, turn_id FROM requests").fetchone()), ("completed", "turn-1"))
        self.assertEqual(self.calls.count("turn/start"), 1)

    def test_message_over_cap_is_reported_and_running_state_is_preserved(self):
        repo = "owner/project"
        state = self.root / ".local/state/github-event-tasks" / repo / poll.CONTAINER_EVENT
        self.padding = poll.APP_RESPONSE_LIMIT
        with (patch.object(poll, "HOME", self.root), patch.object(poll, "installation_github"),
              patch.object(poll, "discover_containers", return_value=(None, []))):
            poll.run_container_subscription(repo, self.socket)
            with closing(poll.connect_task_db(state / "requests.sqlite3")) as db:
                db.execute("INSERT INTO requests (key, phase, thread_id, turn_id) VALUES (?, ?, ?, ?)",
                           ("fixture", "running", THREAD, "turn-1"))
                db.commit()
            poll.run_container_subscription(repo, self.socket)
            with closing(poll.connect_task_db(state / "requests.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT phase FROM requests").fetchone()[0], "running")
                self.assertIn("thread/read exceeded the 4 MiB", db.execute("SELECT reason FROM pending_reasons").fetchone()[0])
        self.assertNotIn("turn/start", self.calls)

    def test_dependency_notice_retries_only_definite_overload(self):
        (self.root / ".git").mkdir()
        self.reject = "thread/start"
        api = Mock(repo="owner/project")
        path = self.root / "batches.sqlite3"
        batch = {"id": "fixture", "phase": "review", "base": "a" * 40, "security": True,
                 "notices": {"start": {"state": "pending", "message": "review local changes"}}}
        with patch.object(poll.time, "time", return_value=10_000) as clock:
            for phase in ("thread/start", "turn/start", "success"):
                with closing(dependabot.ledger(path)) as db, poll.app_server(self.socket) as app:
                    self.reject = phase
                    row = db.execute("SELECT record FROM batches").fetchone()
                    if row:
                        batch = json.loads(row[0])
                    dependabot.deliver_notice(db, app, api, batch, self.root)
                    before = self.calls.copy()
                    dependabot.deliver_notice(db, app, api, batch, self.root)
                    self.assertEqual(before, self.calls)
                    clock.return_value += 900
        self.assertEqual(batch["thread"], THREAD)
        self.assertEqual(batch["notices"]["start"]["state"], "sent")
        self.assertEqual(self.calls.count("thread/start"), 2)
        self.assertEqual(self.calls.count("turn/start"), 2)
        self.assertEqual(len(self.turns), 1)

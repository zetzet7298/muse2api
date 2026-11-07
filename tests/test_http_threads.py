"""http driver: error bodies on the chat.stream ack, and sweeping old threads (no network)."""

from __future__ import annotations

import json

from muse2api.drivers.http import muse_client as mc


class FakeGateway:
    """Answers each request from ``handler(method, path, body) -> list of frames``."""

    def __init__(self, handler):
        self.handler = handler
        self.queue: list[dict] = []
        self.calls: list[tuple[str, str, dict]] = []
        self._next = 1

    def http(self, method, path, body=b"", headers=None, service=0):
        sid = self._next
        self._next += 1
        data = json.loads(body) if body else {}
        self.calls.append((method, path, data))
        for f in self.handler(method, path, data):
            self.queue.append({"stream_id": sid, "headers": [], "end_body": False, **f})
        return sid

    def recv_frame(self, timeout=60.0):
        return self.queue.pop(0) if self.queue else None


def _resp(status, body=b"", end=False):
    return {"kind": "response", "status": status, "body": body, "end_body": end}


def _chunk(data, end=False):
    return {"kind": "body_chunk", "data": data, "end_body": end}


def test_wait_ack_reads_the_error_body_chunk():
    err = {"ok": False, "error": {"code": "internal_error", "message": "failed to create session"}}
    gw = FakeGateway(lambda m, p, b: [_resp(500), _chunk(json.dumps(err).encode()), _chunk(b"", end=True)])
    cs = mc.ChatSession(None, gw, None)
    status, ack = cs.wait_ack(cs.send("hi", session_id="s1"), timeout=1)
    assert status == 500
    assert ack["error"]["message"] == "failed to create session"


def test_archive_finished_skips_running_and_archived_threads():
    sessions = [
        {"session_id": "main", "is_thread": False, "archived": False, "status": "completed"},
        {"session_id": "a", "is_thread": True, "archived": False, "status": "completed"},
        {"session_id": "b", "is_thread": True, "archived": False, "status": "errored"},
        {"session_id": "c", "is_thread": True, "archived": False, "status": "running"},
        {"session_id": "d", "is_thread": True, "archived": True, "status": "completed"},
    ]

    def handler(method, path, body):
        if path == "/api/session/list":
            return [_resp(200), _chunk(json.dumps({"ok": True, "result": {"sessions": sessions}}).encode(), end=True)]
        assert body["method"] == "/api/session/archive"
        return [_resp(200, b'{"ok":true}', end=True)]

    gw = FakeGateway(handler)
    cs = mc.ChatSession(None, gw, None)
    assert cs.archive_finished(timeout=5) == 2
    assert sorted(b["session_id"] for _, p, b in gw.calls if p == "/session/archive") == ["a", "b"]


def test_new_thread_idle_snapshot_does_not_end_the_turn():
    def ev(seq, event, **payload):
        return {"seq": seq, "event": event, "payload": payload}

    cs = mc.ChatSession(None, FakeGateway(lambda m, p, b: []), None)
    cs._buffered = [
        ev(1, "task.status", status="completed"),  # idle thread, turn not started yet
        ev(2, "message.user"),
        ev(3, "task.status", status="running"),
        ev(4, "task.status", status="completed"),
    ]
    events = cs.wait_turn(max_seconds=1, grace=0, require_user=True)
    assert [e["seq"] for e in events] == [1, 2, 3, 4]

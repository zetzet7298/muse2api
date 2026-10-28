"""POST /v1/images/batch: parallel jobs spread over the pool, no network.

The driver is a MockDriver subclass that records which account served each job and how
many jobs each account ran at the same time, so the split and the per-account cap are
both observable without touching muse.ai.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from muse2api.accounts.model import Account
from muse2api.app import create_app
from muse2api.config import Settings
from muse2api.drivers.base import MediaResult
from muse2api.drivers.mock import MockDriver

API_KEY = "test-key"
ADMIN_KEY = "admin-key"


class RecordingDriver(MockDriver):
    """MockDriver that records per-account concurrency and can fail chosen prompts."""

    def __init__(self, delay: float = 0.05, fail_prompts: tuple[str, ...] = ()) -> None:
        super().__init__(delay=delay)
        self.fail_prompts = fail_prompts
        self.per_account: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.calls: list[str] = []

    async def generate_image(self, account: Account, req) -> list[MediaResult]:
        self.calls.append(account.id)
        self.per_account[account.id] = self.per_account.get(account.id, 0) + 1
        self.peak[account.id] = max(self.peak.get(account.id, 0), self.per_account[account.id])
        try:
            await asyncio.sleep(self.delay)
            if any(p in req.prompt for p in self.fail_prompts):
                from muse2api.errors import UpstreamRefused

                raise UpstreamRefused("muse replied with text only")
            return await super().generate_image(account, req)
        finally:
            self.per_account[account.id] -= 1


def _client(tmp_path, driver, *, concurrency: int = 5, accounts: int = 2,
            max_jobs: int = 10) -> TestClient:
    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", api_key=API_KEY, admin_key=ADMIN_KEY,
        driver="mock", account_max_concurrency=concurrency, image_batch_max_jobs=max_jobs,
    )
    app = create_app(settings, driver)
    client = TestClient(app)
    client.__enter__()
    admin = {"Authorization": f"Bearer {ADMIN_KEY}"}
    for i in range(accounts):
        r = client.post("/admin/accounts", headers=admin,
                        json={"label": f"acc{i + 1}", "cookies": {"hatch_sess": f"s{i}"}})
        assert r.status_code == 200, r.text
    return client


@pytest.fixture
def auth() -> dict:
    return {"Authorization": f"Bearer {API_KEY}"}


def _batch(client, auth, prompts: list[str], **extra) -> dict:
    r = client.post("/v1/images/batch", headers=auth,
                    json={"jobs": [{"prompt": p} for p in prompts], **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_batch_splits_jobs_evenly_and_runs_them_in_parallel(tmp_path, auth):
    driver = RecordingDriver(delay=0.3)
    client = _client(tmp_path, driver, concurrency=2)
    try:
        started = time.monotonic()
        body = _batch(client, auth, [f"pixel art {i}" for i in range(4)])
        elapsed = time.monotonic() - started
    finally:
        client.__exit__(None, None, None)

    assert body["failed"] == 0 and body["count"] == 4
    assert [t["ok"] for t in body["tasks"]] == [True] * 4
    assert all(t["result"]["data"][0]["url"].endswith(".png") for t in body["tasks"])
    # 2 accounts x 2 slots: both accounts were busy at once, 2 jobs each.
    assert sorted(driver.peak.values()) == [2, 2]
    assert sorted(driver.calls.count(a) for a in driver.peak) == [2, 2]
    # Four 0.3 s jobs in parallel finish far sooner than 4 x 0.3 s serially.
    assert elapsed < 0.9


def test_batch_never_exceeds_the_per_account_cap(tmp_path, auth):
    driver = RecordingDriver(delay=0.2)
    client = _client(tmp_path, driver, concurrency=5)
    try:
        body = _batch(client, auth, [f"job {i}" for i in range(10)])
    finally:
        client.__exit__(None, None, None)
    assert body["count"] == 10 and body["failed"] == 0
    assert max(driver.peak.values()) <= 5
    counts = {acc: driver.calls.count(acc) for acc in driver.peak}
    assert sorted(counts.values()) == [5, 5]


def test_per_account_cap_overrides_the_global_one(tmp_path, auth):
    """A slow account can be capped lower; its extra jobs queue instead of piling on."""
    driver = RecordingDriver(delay=0.05)
    client = _client(tmp_path, driver, concurrency=5)
    admin = {"Authorization": f"Bearer {ADMIN_KEY}"}
    try:
        accounts = client.get("/admin/accounts", headers=admin).json()["data"]
        slow = sorted(accounts, key=lambda a: a["label"])[0]
        r = client.patch(f"/admin/accounts/{slow['id']}", headers=admin,
                         json={"max_concurrency": 1})
        assert r.json()["account"]["meta"]["max_concurrency"] == 1
        body = _batch(client, auth, [f"job {i}" for i in range(6)])
    finally:
        client.__exit__(None, None, None)
    assert body["failed"] == 0 and body["count"] == 6
    # Caps 1 + 5 over 6 jobs: the capped account takes 1 job, the healthy one 5, so the
    # slow account is not handed 3 jobs and made the bottleneck of the batch.
    assert driver.peak[slow["id"]] == 1
    assert driver.calls.count(slow["id"]) == 1
    others = [a for a in driver.peak if a != slow["id"]]
    assert driver.calls.count(others[0]) == 5


def test_jobs_past_the_cap_queue_instead_of_exceeding_it(tmp_path, auth):
    driver = RecordingDriver(delay=0.05)
    client = _client(tmp_path, driver, concurrency=2, accounts=2)
    try:
        body = _batch(client, auth, [f"job {i}" for i in range(8)])
    finally:
        client.__exit__(None, None, None)
    assert body["failed"] == 0 and body["count"] == 8
    assert max(driver.peak.values()) == 2
    assert sorted(driver.calls.count(a) for a in driver.peak) == [4, 4]


def test_batch_reports_a_failing_job_without_killing_the_rest(tmp_path, auth):
    driver = RecordingDriver(delay=0.01, fail_prompts=("boom",))
    client = _client(tmp_path, driver, concurrency=2)
    try:
        body = _batch(client, auth, ["ok one", "boom here", "ok two", "ok three"])
    finally:
        client.__exit__(None, None, None)
    assert body["failed"] == 1
    failed = [t for t in body["tasks"] if not t["ok"]]
    assert failed[0]["error"]["code"] == "upstream_refused"
    assert sum(t["ok"] for t in body["tasks"]) == 3


def test_batch_async_returns_one_task_to_poll(tmp_path, auth):
    driver = RecordingDriver(delay=0.01)
    client = _client(tmp_path, driver, concurrency=5)
    try:
        view = _batch(client, auth, ["a", "b", "c"], **{"async": True})
        assert view["object"] == "image.task" and view["id"].startswith("task_")
        for _ in range(100):
            polled = client.get(f"/v1/images/generations/{view['id']}", headers=auth).json()
            if polled["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.05)
    finally:
        client.__exit__(None, None, None)
    assert polled["status"] == "succeeded", polled
    assert polled["result"]["count"] == 3 and polled["result"]["failed"] == 0
    # Async results are media URLs, so tasks.json never holds base64 blobs.
    assert polled["result"]["tasks"][0]["result"]["data"][0]["url"]


def test_batch_rejects_more_than_the_job_limit(tmp_path, auth):
    driver = RecordingDriver(delay=0.01)
    client = _client(tmp_path, driver, concurrency=5, accounts=2, max_jobs=3)
    try:
        r = client.post("/v1/images/batch", headers=auth,
                        json={"jobs": [{"prompt": f"j{i}"} for i in range(4)]})
    finally:
        client.__exit__(None, None, None)
    assert r.status_code == 400
    assert "at most 3 jobs" in r.json()["error"]["message"]


def test_batch_rejects_too_many_reference_images(tmp_path, auth):
    driver = RecordingDriver(delay=0.01)
    client = _client(tmp_path, driver, concurrency=5)
    png = "data:image/png;base64,iVBORw0KGgo="
    try:
        r = client.post("/v1/images/batch", headers=auth,
                        json={"jobs": [{"prompt": "x", "image": [png] * 5}]})
    finally:
        client.__exit__(None, None, None)
    assert r.status_code == 400
    assert "jobs[0]" in r.json()["error"]["message"]

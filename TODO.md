# TODO

This file lists every reserved module and all outstanding work. It is the single source of truth for task assignment.

**How to claim a task**: open an issue titled `[Claim] <ID> <task name>` (for example `[Claim] B1 Direct HTTP protocol driver`), put your GitHub ID in the "Owner" column below, and submit a PR, so that nobody duplicates the work. See [CONTRIBUTING.md](CONTRIBUTING.md) for conventions and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design.

Priorities: **P0** must be done first · **P1** core feature · **P2** better experience · **P3** nice to have

---

## Overview

| ID | Task | Priority | Location | Owner | Status |
|---|---|---|---|---|---|
| A1 | Install dependencies, get tests and lint passing | P0 | `tests/` | | Done (local; CI runs on push) |
| A2 | Test the browser driver with real accounts | P0 | `drivers/browser/` | | Not started |
| A3 | Verify how image/video generation is triggered | P0 | `drivers/browser/driver.py` | | Not started |
| A4 | Verify session renewal | P0 | `upstream/muse.py` | | Not started |
| A5 | Verify the Docker image builds and runs | P1 | `Dockerfile` | | Not started |
| A6 | Enable GitHub Actions CI | P1 | `.github/workflows/ci.yml` | | Done (workflow file in main) |
| B1 | Direct HTTP protocol driver | P1 | `drivers/http/` | | Not started |
| B2 | Reuse conversation threads to cut first-token latency | P2 | `drivers/browser/` | | Done |
| B3 | Quota lookup | P2 | `MuseDriver.quota` | | Partial (mock and browser driver done; http driver and quota-aware scheduling open) |
| C1 | `/v1/responses` endpoint | P1 | `api/routes/responses.py` | | Done (local; verified with the official OpenAI SDK streaming + non-streaming against the mock driver; real-account check pending) |
| C2 | `/v1/images/edits` endpoint | P1 | `api/routes/images.py` | | Not started |
| C3 | Emulated tool calling | P2 | `core/prompt.py` | | Not started |
| C4 | Streaming heartbeats to avoid client timeouts | P2 | `api/routes/chat.py` | | Done |
| C5 | Parallel image batch (`POST /v1/images/batch`) | P1 | `api/routes/images.py` | | Done, with known bugs (see C5) |
| D1 | Support more cookie import formats | P1 | `api/routes/admin.py` | | Done |
| D2 | Cookie import browser extension | P2 | `web/extension/` | | Done |
| D3 | Web admin console | P2 | `web/` (new) | | Not started |
| D4 | SQLite / Redis storage backends | P3 | `accounts/store.py` | | Not started |
| E1 | Automatic media cleanup | P2 | `core/media.py` | | Done |
| E2 | Multiple API keys and rate limiting | P3 | `api/deps.py` | | Partial (per-key management done; rate limiting open) |
| E3 | Observability (metrics, logs) | P3 | `observability/` (new) | | Not started |

---

## A. Verification and live testing

All v0.1 code is written but has never been run. This group must be done first; otherwise later work has no reliable foundation.

### A1 Install dependencies, get tests and lint passing · P0
- Run `pip install -e '.[dev]'`, `pytest` and `ruff check .`, and fix every failure.
- All tests use the mock driver and make no network calls.
- **Done when**: `pytest` and `ruff check .` both pass locally.

### A2 Test the browser driver with real accounts · P0
- Import cookies from a real muse.ai account, set `MUSE2API_DRIVER=browser`, and verify each of the following:
  - the page reaches the "ready" state (`dom.PAGE_STATE`);
  - writing into the input box and clicking the send button work (`dom.fill_input`, `dom.CLICK_SEND`);
  - assistant replies are read correctly, with no duplicated or missing characters in the stream (`dom.CHAT_STATE`);
  - end-of-reply detection is accurate: it neither cuts replies short nor waits too long;
  - an expired cookie raises `UpstreamAuthError`, and running out of quota raises `UpstreamQuotaError`.
- The DOM selectors have not been checked against the real page yet and may be wrong or outdated; update `drivers/browser/dom.py` to match the actual page.
- Verify that multi-account isolation via `Target.createBrowserContext` works.
- **Done when**: two or more accounts reliably complete streaming and non-streaming chats, and the findings are written up under `docs/`.

### A3 Verify how image/video generation is triggered · P0
- Generation is currently triggered by prefixing the prompt with "Generate an image / a video" (`BrowserDriver._media_prompt`). Confirm that muse.ai reliably generates media when asked this way.
- If the web app has a dedicated image/video entry point (a button, a mode switch, ...), use that instead.
- Confirm that aspect ratio (`16:9`, ...) and video duration are actually honoured.
- Confirm the attachment selector for results (`dom.ATTACHMENT`) and the download logic (`dom.fetch_as_base64`).
- **Done when**: text-to-image and text-to-video with a first frame both reliably produce files.

### A4 Verify session renewal · P0
- Verify that calling `/api/session` really returns fresh cookies and extends the lifetime of `hatch_vml`.
- Verify the parameters and effect of `/api/hatch/vm/wake`.
- Determine a sensible renewal interval and update the default of `MUSE2API_KEEPALIVE_INTERVAL`.
- **Done when**: with keepalive enabled, an account stays usable for three days or more.

### A5 Verify the Docker image builds and runs · P1
- `docker compose up -d --build` succeeds, and the browser driver can start Chromium inside the container.
- Check whether Chromium's sandbox flags need adjusting when the container runs as a non-root user.

### A6 Enable GitHub Actions CI · P1
- The repository already contains `.github/workflows/ci.yml` (lint and tests on Python 3.10 / 3.12).
- Pushing this file with a token requires the `workflow` scope; pushing over SSH does not.
- **Done when**: PRs run CI automatically and show the result.

---

## B. Drivers

### B1 Direct HTTP protocol driver · P1
Talk to muse.ai's backend directly, without a browser. This removes Chromium and significantly reduces latency and memory usage.
1. Capture and analyse the web app's traffic when sending a message (endpoints, handshake, framing, auth headers) and document it in `docs/protocol.md`.
2. Implement a transport client under `drivers/http/` that opens a session using the account's cookies.
3. Implement `chat_stream` by converting upstream incremental events into text deltas.
4. Implement image and video generation and attachment download.
5. Use recorded real responses as test fixtures; CI must not contact the real service.
- A more detailed step-by-step breakdown is in the docstring at the top of `drivers/http/driver.py`.
- **Done when**: chat works with `MUSE2API_DRIVER=http` and passes the same API tests as the browser driver.

### B2 Reuse conversation threads to cut first-token latency · P2
Done. A follow-up whose `messages` continue the conversation already on the page stays on that tab and only the new user text is sent. Pass `user` to keep one person on one account (`affinity`, the default). A different history, a different `user`, a stuck page, or a long thread opens a fresh page.

### B3 Quota lookup · P2
- Implement `MuseDriver.quota` to read the account's plan, weekly usage and remaining quota.
- Show quota in `/admin/accounts`, and let scheduling prefer accounts with plenty of quota left.
- Also declare `quota=True` in `DriverCapabilities` and add a fake implementation to `MockDriver`.
- **Partially done (2026-10-04)**: `MockDriver` declares `quota=True` and returns a deterministic fake snapshot; `GET /admin/accounts/{id}/quota` persists the snapshot into account meta (visible in `GET /admin/accounts`). Real browser/http driver quota lookup still open.
- **Browser driver done (2026-10-24)**: `BrowserDriver.quota` reads Settings → Usage on an idle tab (en / zh-CN / zh-TW labels), cached 30 min (`MUSE2API_QUOTA_CACHE_S`); `?refresh=1` bypasses the cache; the dashboard shows it per account. http driver and quota-aware scheduling still open.

---

## C. Protocol

### C1 `/v1/responses` endpoint · P1
- Support the OpenAI Responses API (used by default by newer clients such as Codex).
- Convert `input` and `instructions` and pass them to `flatten_messages`, reusing `Gateway.chat_stream`.
- Streaming must emit Responses API events (`response.created`, `response.output_text.delta`, `response.completed`, ...).
- **Done when**: the official OpenAI SDK's `client.responses.create()` works both streaming and non-streaming.

### C2 `/v1/images/edits` endpoint · P1
- Parse the multipart form (`image` / `image[]`, `prompt`, `size`, `response_format`).
- Put the uploaded images into `ImageRequest.reference_images` and reuse the response shaping from `generate_images`.
- **Done when**: the official SDK's `client.images.edit()` works.

### C3 Emulated tool calling · P2
- muse.ai has no native function calling. The idea is to describe the available tools and an output format in the prompt, parse tool calls out of the reply, and convert them to OpenAI's `tool_calls` format.
- muse.ai may refuse to follow the requested format, so verify feasibility first and ship it behind a config flag that is off by default.

### C4 Streaming heartbeats to avoid client timeouts · P2
- Streaming requests wait for the first chunk before responding, which can take up to 45 seconds (`first_token_timeout`). Some clients and reverse proxies time out in the meantime.
- Approach: optionally return 200 immediately and send SSE comment lines (`: keepalive`) as heartbeats while waiting. The trade-off is that errors can then no longer be reported as HTTP status codes.

### C5 Parallel image batch · P1
- `POST /v1/images/batch` takes `{"jobs": [ImageGenerationRequest, ...]}` (max `MUSE2API_IMAGE_BATCH_MAX_JOBS`, 10) and returns `{"tasks": [...]}`; `"async": true` returns one task polled at `GET /v1/images/generations/{task_id}`.
- Jobs run in parallel with `asyncio.gather`, each pinned to one account (`AccountPool.acquire(only=...)`) and waiting there for a free slot, so the split holds and no account exceeds its cap. Jobs are apportioned by capacity: with caps 5/5 a 10-job batch is 5/5, with caps 2/5 it is 3/7.
- Per-account cap: `MUSE2API_ACCOUNT_MAX_CONCURRENCY` (default 5) with an optional `meta.max_concurrency` override via `POST/PATCH /admin/accounts`.
- Browser driver: one tab (own window, own CDP target) per slot, so parallel jobs never share a page or a chat.
- **Verified (mock driver, `tests/test_image_batch.py`)**: even split, capacity apportionment, per-account cap respected, one failing job does not abort the batch, async task path, reference-image limit.

**Known bugs (live muse.ai run, 2 accounts, 2026-11) — batch is usable but not production-trustworthy:**
1. **Every job in one batch can return the same image.** muse.ai's agent answers a repeated prompt from the conversation it already has, so look-alike prompts in one batch can come back identical. The batch path does start a fresh thread per tab, but nothing verifies that the returned media is new; a per-job nonce appended to the prompt (and dropped from `revised_prompt`) would be the cheap fix.
2. **A repeated prompt can return an old result from another session.** Thread reuse (B2, hot page) serves the cached conversation when the same hint/prompt comes back, so a job may get the previous image instead of generating again.
3. **Frequent 502/503 on parallel load.** Under 5 concurrent jobs on one account muse.ai intermittently dropped the websocket (`no close frame received or sent`) or returned an empty turn (`muse returned no media: empty reply`), and some jobs then took 250-600 s. Failure rate observed: 0/2 and 0/4 at cap 2+5, 1/10 to 5/10 at cap 5+5. Safe setting measured: **2 concurrent jobs per account**; a slower account needs its own lower cap (`meta.max_concurrency`).
4. `muse rejected the prompt: HTTP None None` appears when the gateway handshake dies mid-prompt; the error text loses the status code and the job fails without retrying.

**Decision (2026-11)**: muse.ai image quality was not good enough for the skin generation this was built for, so work on muse as an image backend stopped here. The endpoint stays for other uses; the four bugs above are the known state.

---

## D. Accounts and administration

### D1 Support more cookie import formats · P1
- `/admin/accounts` currently only accepts `{"cookies": {"name": "value"}}`.
- Add support for a raw `Cookie: a=1; b=2` request header string and for JSON arrays exported by extensions such as EditThisCookie (which include expiry times).
- Support importing multiple accounts in one request.

### D2 Cookie import browser extension · P2
- Create an `extension/` directory with a Chrome / Edge extension.
- With one click in a browser that is logged in to muse.ai, it reads all cookies (including HttpOnly cookies that page scripts cannot see, with their expiry times) and pushes them to `/admin/accounts`.
- Requires handling CORS on the server side.
- **Done (2026-10-24)**: MV3 popup in `src/muse2api/web/extension/`, served zipped at `GET /admin/extension.zip` and from the dashboard. It posts with the admin key from the extension context, so no CORS change was needed.

### D3 Web admin console · P2
- Create a `web/` directory, built on the existing `/admin/*` endpoints.
- Features: service status, account list (state / cooldown / errors / quota), importing and editing accounts, task list, media library, and an interactive API tester.
- Any tech stack is fine. Prefer a build output that FastAPI can serve as static files, so deployment gains no extra steps.

### D4 SQLite / Redis storage backends · P3
- Implement the `AccountStore` protocol in `accounts/store.py`, selectable through configuration.
- A Redis backend prepares for multi-instance deployments (the per-account concurrency counters would then also need to be shared across processes).

---

## E. Operations

### E1 Automatic media cleanup · P2
- Generated images and videos stay in `data/media/` forever; there is no cleanup.
- Add retention-time or size-limit settings and clean up periodically in the background.

### E2 Multiple API keys and rate limiting · P3
- There is currently a single API key and a single admin key.
- Support multiple keys (each with its own rate limit and usage statistics), managed through the admin API.
- **Partially done**: per-key management is done (`POST/GET/PATCH/DELETE /admin/keys`, plus `/admin/keys/usage`). Per-key rate limiting still open.

**Out-of-board note (2026-10-19)**: an SSRF guard for server-side image fetches (`core/media.py`, commit `a7759d4`) was implemented outside this numbering. It is *not* this E2 task, so the numbering is unchanged; this note exists to avoid confusion.

### E3 Observability · P3
- Expose Prometheus metrics: request count, latency, first-token latency, per-account success/failure counts, queue wait time.
- Structured request logs with a unique ID per request for troubleshooting.

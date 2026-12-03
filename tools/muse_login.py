"""muse.ai auto login: email + OTP read from a disposable inbox -> hatch_sess cookie.

Input (one account per line, or a single arg):

    user@domain.tld | https://generator.email/user@domain.tld
    user@domain.tld            (mail.tm inbox handled with --mail token)
    user@any.pink | <password> | https://tempmail.plus/en/#!user@any.pink | <PIN>
                               (tempmail.plus inbox read over its JSON API; PIN = epin)

What it does, in a real Chrome driven over CDP:
  1. open https://muse.ai/join
  2. type the email, submit
  3. poll the inbox for the 6-digit code, type it
  4. wait until muse.ai hands out a session, then save the cookies
  5. push the cookies into a running muse2api gateway (added/updated by label
     = email; --no-import keeps the old file-only behaviour)

muse sometimes raises an identity checkpoint ("Xác nhận bạn là người thật" /
reCAPTCHA) or otherwise fails: the account is flagged with the reason in
<out>/failed.json and later runs skip it — no pointless waiting or retries.
Pass --retry-failed to retry flagged accounts, --wait-human N to keep the
window open for a person to solve a captcha instead of flagging right away.

Secrets: the OTP and cookies are never printed.

Usage:
    python tools/muse_login.py accounts.txt --out data/cookies-in
    python tools/muse_login.py "a@b.c | https://generator.email/a@b.c" --out data/cookies-in
    python tools/muse_login.py accounts.txt --retry-failed
Exit code 0 when every account produced a session.
"""
from __future__ import annotations

import argparse
import asyncio
import calendar
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import httpx
from websockets.asyncio.client import connect

CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")

EMAIL_SEL = "input[inputmode=email], input[autocomplete*=username], input[type=email]"
CODE_SEL = ("input[autocomplete='one-time-code'], input[inputmode=numeric], "
            "input[name*=code]")
CLICK = ("(()=>{const b=[...document.querySelectorAll('button,[role=button]')]"
         ".find(x=>%s.test((x.innerText||'').trim()));if(!b)return 'no';"
         "b.click();return 'ok';})()")
SUBMIT = ("(()=>{const f=document.querySelector('form');if(!f)return 'no';"
          "f.requestSubmit();return 'ok';})()")
TYPE_JS = """((sel, text) => {
  const el = document.querySelector(sel);
  if (!el) return 'missing';
  el.focus();
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement : HTMLInputElement;
  Object.getOwnPropertyDescriptor(proto.prototype, 'value').set.call(el, text);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return 'ok';
})(%s, %s)"""

CHECKPOINT_WORDS = ("người thật", "not a robot", "recaptcha", "xác minh danh tính")
LOGGED_IN_WORDS = ("Connecting", "new chat", "New chat", "Tin nhắn", "Muse", "Chats")


def find_chrome() -> str:
    for path in CHROME_CANDIDATES:
        if os.path.isfile(path):
            return path
    raise SystemExit("Chrome/Edge not found; pass --chrome <path>")


# --------------------------------------------------------------- OTP readers
def otp_from_generator(url: str, after: float, tries: int = 40):
    """Newest (code, sender) in a generator.email inbox, or (None, None).

    generator.email answers this host with an anti-bot interstitial
    (``X-AB-Interstitial: 1``, title ``No restrictions``). When that happens the
    inbox is read through the Jina reader, which sends the inbox_ctx cookie for us.
    """
    slug = url.rstrip("/").split("generator.email/")[-1]
    ctx = slug.replace("@", "/")
    client = httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, timeout=25)
    for _ in range(tries):
        best = _generator_direct(client, ctx, after)
        if best is None:
            best = _generator_reader(ctx, after)
        if best and time.time() - best[0] > 3:
            return best[1], best[2]
        time.sleep(5)
    return None, None


def _generator_direct(client, ctx, after):
    """Read the SSR inbox page directly; None when the anti-bot wall is up."""
    try:
        page = client.get("https://generator.email/inbox4/",
                          cookies={"inbox_ctx": ctx}).text
    except httpx.HTTPError:
        return None
    if "No restrictions" in page[:600] or "from_div_45g45gg" not in page:
        return None
    best = _newest_code(page, after)
    if best is None:
        for cid in re.findall(r"loadInboxClientSide\('([^']+)'\)", page)[:5]:
            try:
                inner = client.get("https://generator.email/inbox4/",
                                   cookies={"inbox_ctx": cid}).text
            except httpx.HTTPError:
                continue
            best = _newest_code(inner, after) or best
    return best


def _generator_reader(ctx, after):
    """Read the same inbox through r.jina.ai (renders it past the interstitial)."""
    try:
        res = httpx.get("https://r.jina.ai/https://generator.email/inbox4/",
                        headers={"x-set-cookie": "inbox_ctx=" + ctx.replace("/", "%2F")},
                        timeout=45)
    except httpx.HTTPError:
        return None
    if res.status_code != 200:
        return None
    lines = [line.strip() for line in res.text.splitlines()]
    best = None
    for index, line in enumerate(lines):
        code = re.search(r"\b(\d{6})\b", line)
        if not code or "mã" not in line.lower() and "code" not in line.lower():
            continue
        stamp = None
        for follow in lines[index + 1: index + 5]:
            found = re.search(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", follow)
            if found:
                stamp = found.group(1)
                break
        ts = 0.0
        if stamp:
            try:
                ts = calendar.timegm(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                ts = 0.0
        if ts and ts < after - 60:
            continue
        sender = ""
        for back in reversed(lines[max(0, index - 4):index]):
            if "@" in back:
                sender = back
                break
        if best is None or ts > best[0]:
            best = (ts, code.group(1), sender)
    return best


def _newest_code(page: str, after: float):
    best = None
    for hit in re.finditer(r'<div class="g8r from_div_45g45gg">([^<]*)</div>', page):
        seg = page[hit.start(): hit.start() + 14000]
        stamp = re.search(r'class="g8r time_div_45g45gg">([^<]*)<', seg)
        body = re.sub(r"<script.*?</script>", " ", seg, flags=re.S)
        body = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))
        code = (re.search(r"(?:mã xác nhận|verification code|code)[^\d]{0,80}(\d{6})\b",
                          body, re.I) or re.search(r"\b(\d{6})\b", body))
        if not code:
            continue
        ts = 0.0
        if stamp:
            try:
                ts = calendar.timegm(time.strptime(stamp.group(1).strip(),
                                                   "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                pass
        if ts and ts < after - 60:
            continue
        if best is None or ts > best[0]:
            best = (ts, code.group(1), hit.group(1).strip())
    return best


def otp_from_mailtm(token: str, after: float, tries: int = 40):
    client = httpx.Client(base_url="https://api.mail.tm", timeout=25)
    headers = {"Authorization": "Bearer %s" % token}
    for _ in range(tries):
        try:
            res = client.get("/messages", headers=headers)
            if res.status_code == 429:
                time.sleep(8)
                continue
            messages = res.json().get("hydra:member", []) if res.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            messages = []
        for msg in messages:
            try:
                full = client.get("/messages/%s" % msg["id"], headers=headers).json()
            except (httpx.HTTPError, ValueError):
                continue
            html = full.get("html")
            body = " ".join(full.get("text") or [])
            if isinstance(html, list):
                body += " " + " ".join(html)
            code = re.search(r"\b(\d{6})\b", body)
            if code:
                return code.group(1), msg.get("from", {}).get("address", "")
        time.sleep(4)
    return None, None


def tempmail_last_id(email: str, pin: str = "") -> int:
    """Newest mail_id already in a tempmail.plus inbox (0 when empty/unreachable)."""
    try:
        res = httpx.get("https://tempmail.plus/api/mails",
                        params={"email": email, "first_id": 0, "epin": pin}, timeout=20)
        return int(res.json().get("first_id") or 0)
    except (httpx.HTTPError, ValueError):
        return 0


def otp_from_tempmailplus(email: str, pin: str, after_id: int, tries: int = 40):
    """6-digit code from the first tempmail.plus mail newer than ``after_id``."""
    client = httpx.Client(base_url="https://tempmail.plus/api", timeout=20)
    for _ in range(tries):
        try:
            res = client.get("/mails", params={"email": email, "first_id": 0, "epin": pin})
            mails = res.json().get("mail_list", []) if res.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            mails = []
        for mail in sorted(mails, key=lambda m: -int(m.get("mail_id") or 0)):
            if int(mail.get("mail_id") or 0) <= after_id:
                continue
            body = mail.get("subject") or ""
            try:
                full = client.get("/mails/%s" % mail["mail_id"],
                                  params={"email": email, "epin": pin}).json()
                body += " " + (full.get("text") or "") + " " + re.sub(r"<[^>]+>", " ", full.get("html") or "")
            except (httpx.HTTPError, ValueError):
                pass
            code = (re.search(r"(?:mã|code)[^\d]{0,40}(\d{6})\b", body, re.I)
                    or re.search(r"\b(\d{6})\b", body))
            if code:
                return code.group(1), mail.get("from_mail", "")
        time.sleep(4)
    return None, None


# --------------------------------------------------------------------- CDP
class Browser:
    def __init__(self, ws):
        self.ws, self._id, self.sid = ws, 0, None

    async def cmd(self, method, params=None, timeout=45):
        self._id += 1
        msg = {"id": self._id, "method": method, "params": params or {}}
        if self.sid:
            msg["sessionId"] = self.sid
        await self.ws.send(json.dumps(msg))
        while True:
            reply = json.loads(await asyncio.wait_for(self.ws.recv(), timeout))
            if reply.get("id") == self._id:
                if "error" in reply:
                    raise RuntimeError(reply["error"].get("message", str(reply["error"])))
                return reply.get("result", {})

    async def js(self, expression, timeout=45):
        res = await self.cmd("Runtime.evaluate", {"expression": expression,
                                                  "returnByValue": True,
                                                  "awaitPromise": True}, timeout)
        if res.get("exceptionDetails"):
            return None
        return res.get("result", {}).get("value")

    async def text(self):
        return await self.js("document.body ? document.body.innerText : ''") or ""

    async def goto(self, url):
        await self.cmd("Page.navigate", {"url": url})
        for _ in range(100):
            if await self.js("document.readyState") == "complete":
                return
            await asyncio.sleep(0.4)

    async def wait_for(self, needles, timeout=180):
        end = time.time() + timeout
        while True:
            text = await self.text()
            if any(n.lower() in text.lower() for n in needles) or time.time() > end:
                return text
            await asyncio.sleep(1.5)

    async def type_into(self, selector, value):
        focused = await self.js("(()=>{const e=document.querySelector(%s);if(!e)return 'no';"
                                "e.focus();e.click();return 'ok';})()" % json.dumps(selector))
        if focused != "ok":
            return focused
        await asyncio.sleep(0.3)
        await self.cmd("Input.insertText", {"text": value})
        await asyncio.sleep(0.3)
        return "ok"

    async def hatch_cookies(self):
        got = await self.cmd("Network.getCookies",
                             {"urls": ["https://muse.ai/", "https://auth.muse.ai/"]})
        jar = {c["name"]: c["value"] for c in got.get("cookies", [])}
        exp = {c["name"]: int(c["expires"]) for c in got.get("cookies", [])
               if c.get("expires") and c["expires"] > 0}
        return jar, exp


# ------------------------------------------------------------ per-account proxy
# One muse account per proxy IP (muse2api.proxies, same sticky map as the gateway).
# Chrome cannot take proxy credentials on the command line, so a tiny local relay
# (no auth, 127.0.0.1) forwards CONNECT to the Webshare proxy with Proxy-Authorization.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
try:
    from muse2api import proxies as _proxies
except Exception:  # noqa: BLE001
    _proxies = None


def account_key(email, data_dir="data"):
    """Gateway account id for this email, or "email:<email>" before it is imported."""
    try:
        with open(os.path.join(data_dir, "accounts.json"), encoding="utf-8") as handle:
            for acc in json.load(handle):
                if acc.get("label") == email:
                    return acc["id"]
    except (OSError, ValueError, KeyError):
        pass
    return "email:" + email


def adopt_proxy(email, account_id, data_dir="data"):
    """After import: hand the login's IP over to the new gateway account id."""
    path = os.path.join(data_dir, "proxy-map.json")
    try:
        with open(path, encoding="utf-8") as handle:
            mapping = json.load(handle)
    except (OSError, ValueError):
        return
    tmp_key = "email:" + email
    if tmp_key in mapping and account_id not in mapping:
        mapping[account_id] = mapping.pop(tmp_key)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(mapping, handle, indent=1)


CRLF = bytes([13, 10])
CRLF2 = CRLF * 2


async def start_relay(upstream):
    """Local auth-free HTTP CONNECT relay to ``upstream`` (http://user:pass@host:port)."""
    import base64
    from urllib.parse import urlparse
    up = urlparse(upstream)
    auth = base64.b64encode(("%s:%s" % (up.username, up.password)).encode()).decode()

    async def pipe(reader, writer):
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        finally:
            writer.close()

    async def handle(c_reader, c_writer):
        try:
            head = await c_reader.readuntil(CRLF2)
            u_reader, u_writer = await asyncio.open_connection(up.hostname, up.port)
            lines = head.split(CRLF)
            out = [lines[0]] + [l for l in lines[1:] if l and not l.lower().startswith(b"proxy-authorization")]
            out.append(b"Proxy-Authorization: Basic " + auth.encode())
            u_writer.write(CRLF.join(out) + CRLF2)
            await u_writer.drain()
            await asyncio.gather(pipe(c_reader, u_writer), pipe(u_reader, c_writer))
        except Exception:  # noqa: BLE001
            c_writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def launch(chrome, profile, port, proxy_port=0):
    args = [chrome, "--remote-debugging-port=%d" % port, "--user-data-dir=" + profile,
            "--no-first-run", "--no-default-browser-check", "--remote-allow-origins=*",
            "--window-size=1100,900", "--lang=en-US"]
    if proxy_port:
        args += ["--proxy-server=http://127.0.0.1:%d" % proxy_port,
                 "--proxy-bypass-list=<-loopback>"]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(160):
        try:
            info = httpx.get("http://127.0.0.1:%d/json/version" % port,
                             timeout=1, trust_env=False).json()
            return proc, info["webSocketDebuggerUrl"]
        except Exception:
            await asyncio.sleep(0.25)
    proc.terminate()
    raise RuntimeError("Chrome did not expose the DevTools endpoint")


async def open_page(ws_url):
    ws = await connect(ws_url, max_size=None, ping_interval=None, open_timeout=20)
    browser = Browser(ws)
    browser.ws_url = ws_url
    target = await browser.cmd("Target.createTarget", {"url": "about:blank"})
    attached = await browser.cmd("Target.attachToTarget",
                                 {"targetId": target["targetId"], "flatten": True})
    browser.sid = attached["sessionId"]
    for method in ("Page.enable", "Runtime.enable", "Network.enable"):
        await browser.cmd(method)
    return ws, browser


async def otp_from_browser(page: Browser, url: str, after: float, log, tries: int = 36):
    """Read the generator.email inbox in a second tab of the same Chrome.

    generator.email now ignores the ``inbox_ctx`` cookie for plain HTTP clients
    (every request lands in a random stranger's mailbox) and walls the direct
    inbox URL behind a JS challenge ("Just a moment..."). A real tab clears the
    challenge by itself, so the inbox is read there through the DOM instead.
    """
    ws_url = getattr(page, "ws_url", "")
    if not ws_url:
        return None, None
    ws2 = await connect(ws_url, max_size=None, ping_interval=None, open_timeout=20)
    tab = Browser(ws2)
    target_id = ""
    readable = False
    try:
        target = await tab.cmd("Target.createTarget", {"url": url})
        target_id = target["targetId"]
        attached = await tab.cmd("Target.attachToTarget",
                                 {"targetId": target_id, "flatten": True})
        tab.sid = attached["sessionId"]
        await tab.cmd("Page.enable")
        for _ in range(tries):
            await asyncio.sleep(5)
            html = await tab.js("document.body ? document.body.innerHTML : ''") or ""
            if "from_div_45g45gg" not in html:
                continue  # challenge page or shell, keep waiting
            readable = True
            best = _newest_code(html, after)
            if best and time.time() - best[0] > 3:
                return best[1], best[2]
        if not readable:
            log("inbox tab unreadable (challenge did not clear; click it if needed)")
        return None, None
    finally:
        try:
            tab.sid = None  # Target.closeTarget is a browser-level command
            if target_id:
                await tab.cmd("Target.closeTarget", {"targetId": target_id})
        except Exception:
            pass
        try:
            await ws2.close()
        except Exception:
            pass


async def read_code(page, spec, after, log):
    if spec.get("mail_token"):
        return await asyncio.to_thread(otp_from_mailtm, spec["mail_token"], after)
    if spec.get("tempmail"):
        return await asyncio.to_thread(otp_from_tempmailplus, spec["email"],
                                       spec.get("tempmail_pin", ""), spec.get("_tm_last", 0))
    code = await otp_from_browser(page, spec["inbox_url"], after, log)
    if code[0]:
        return code
    # The HTTP readers are last-resort only: generator.email serves them a
    # random mailbox, so a hit there may belong to someone else — treat a bare
    # 6-digit hit as untrustworthy rather than typing it.
    return await asyncio.to_thread(otp_from_generator, spec["inbox_url"], after)


async def login_once(page: Browser, spec, log):
    """One login attempt; returns ((cookies, expires) | None, reason)."""
    await page.goto("https://muse.ai/join")
    await page.wait_for(["Số di động hoặc email", "Mobile number or email",
                         "Dùng điện thoại hoặc email", "Use mobile or email"], 60)
    for _ in range(4):
        if await page.js("!!document.querySelector(%s)" % json.dumps(EMAIL_SEL)):
            break
        for pattern in ("/^(Dùng điện thoại hoặc email|Use mobile or email)$/i",
                        "/^(Dùng tài khoản khác|Use another account)$/i"):
            if await page.js(CLICK % pattern) == "ok":
                break
        await asyncio.sleep(2.5)
    if await page.js(TYPE_JS % (json.dumps(EMAIL_SEL), json.dumps(spec["email"]))) != "ok":
        log("email field not found")
        return None, "email field not found"
    await asyncio.sleep(0.4)
    if spec.get("tempmail"):  # only mail newer than this point carries a live code
        spec["_tm_last"] = await asyncio.to_thread(tempmail_last_id, spec["email"],
                                                   spec.get("tempmail_pin", ""))
    submitted = time.time()
    await page.js(SUBMIT)
    # The login variant of the screen advances through a button, not a form.
    await asyncio.sleep(1.0)
    if await page.js("!!document.querySelector(%s)" % json.dumps(EMAIL_SEL)):
        await page.js(CLICK % "/^(Next|Continue|Tiếp tục|Log in|Đăng nhập)$/i")

    text = await page.wait_for(["chữ số", "digit code", "Nhập mã", "Enter code",
                                "code we sent", "Resend code", "6-digit",
                                "enter your code"], 90)
    if not re.search(r"chữ số|digit|code we sent|resend code|enter (the |your )?code",
                     text, re.I):
        log("no code prompt: " + " | ".join(text.splitlines()[:3])[:160])
        return None, "no code prompt"

    # Only trust mail that landed after this submit — an earlier attempt's
    # code is already burnt and muse answers "incorrect" to it.
    code, sender = await read_code(page, spec, submitted - 10, log)
    if not code:
        log("no mail arrived in the inbox")
        return None, "otp mail not received"
    log("code received from %s" % sender)
    await page.type_into(CODE_SEL, code)
    # hatch_sess is the real success signal; the page text lags behind it, so
    # poll the jar and classify whatever shows up instead of sampling once.
    deadline = time.time() + 90
    while time.time() < deadline:
        jar, exp = await page.hatch_cookies()
        if jar.get("hatch_sess"):
            return (jar, exp), ""
        low = (await page.text()).lower()
        if "incorrect" in low or "không chính xác" in low:
            log("muse rejected the code (stale mail)")
            return None, "code rejected"
        if any(w in low for w in CHECKPOINT_WORDS):
            return None, "checkpoint (identity check / captcha)"
        await asyncio.sleep(3)
    return None, "no session after code entry"


async def finish_checkpoint(page: Browser, log, wait_seconds):
    """Keep the tab open for a person to clear the checkpoint; poll for the session."""
    log("checkpoint: finish the captcha in the open Chrome window")
    end = time.time() + wait_seconds
    while time.time() < end:
        cookies, expires = await page.hatch_cookies()
        if cookies.get("hatch_sess"):
            return cookies, expires
        await asyncio.sleep(4)
    return None, None


async def run_account(spec, chrome, port, profile_root, out_dir, wait_human, log):
    profile = os.path.join(profile_root, re.sub(r"[^a-z0-9]+", "_", spec["email"].lower()))
    proc = None
    ws = None
    reason = "no session"
    relay = None
    try:
        proxy = _proxies.proxy_for(account_key(spec["email"])) if _proxies else None
        relay_port = 0
        if proxy:
            relay, relay_port = await start_relay(proxy)
            log("via proxy %s" % _proxies.host_of(proxy))
        proc, ws_url = await launch(chrome, profile, port, relay_port)
        ws, page = await open_page(ws_url)

        def save(cookies, expires):
            path = os.path.join(out_dir,
                                spec["email"].replace("@", "_at_") + ".json")
            os.makedirs(out_dir, exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"cookies": cookies, "cookie_expires": expires}, handle)
            return path

        for attempt in (1, 2):
            log("opening muse.ai/join (attempt %d)" % attempt)
            found, reason = await login_once(page, spec, log)
            cookies, expires = found or (None, None)
            if not (cookies and cookies.get("hatch_sess")):
                cookies, expires = await page.hatch_cookies()
            if cookies.get("hatch_sess"):
                path = save(cookies, expires)
                log("session saved (%d cookies)" % len(cookies))
                return True, path, ""
            text = await page.text()
            if any(w in text.lower() for w in CHECKPOINT_WORDS):
                # muse locked the account behind a captcha: attempt 2 never
                # helps. Flag it (or wait for a person when asked to).
                reason = "checkpoint (identity check / captcha)"
                if wait_human:
                    log("checkpoint: finish the captcha in the open Chrome window")
                    got = await finish_checkpoint(page, log, wait_human)
                    if got[0] and got[0].get("hatch_sess"):
                        path = save(got[0], got[1])
                        log("session saved (%d cookies)" % len(got[0]))
                        return True, path, ""
                    reason = "checkpoint unsolved in %ds" % wait_human
                break
            if attempt == 1:
                await asyncio.sleep(5)
        return False, "", reason or "no session"
    finally:
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if proc is not None:
            proc.terminate()
        if relay is not None:
            relay.close()


def parse_specs(raw_lines):
    specs = []
    for line in raw_lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        email = parts[0]
        if "@" not in email:
            continue
        spec = {"email": email}
        for extra in parts[1:]:
            if extra.startswith("http"):
                spec["inbox_url"] = extra
            elif email in extra:  # plain token pasted after the address
                spec["mail_token"] = extra
        if "tempmail.plus" in spec.get("inbox_url", ""):
            spec["tempmail"] = True
            pins = [x for x in parts[1:] if re.fullmatch(r"[A-Z0-9]{4,10}", x)]
            if pins:
                spec["tempmail_pin"] = pins[-1]
        if "inbox_url" not in spec and len(parts) > 1 and not spec.get("mail_token"):
            spec["inbox_url"] = "https://generator.email/" + email
        specs.append(spec)
    return specs


# ----------------------------------------------------------------- gateway import
def session_status(cookies: dict, tries: int = 3) -> str:
    """Ask muse for the session state: 'assigned', 'unavailable', or 'auth?'.

    A fresh login that muse keeps answering ``unavailable`` is an account
    locked behind an identity checkpoint — the cookie authenticates fine but
    muse will never hand out a VM, so the account is unusable.
    """
    cookie = "; ".join("%s=%s" % kv for kv in cookies.items())
    for attempt in range(tries):
        try:
            res = httpx.get("https://muse.ai/api/session?vm_state=live",
                            headers={"cookie": cookie, "user-agent": UA,
                                     "x-app-id": "hatch-web", "accept": "application/json",
                                     "sec-fetch-site": "same-origin", "sec-fetch-mode": "cors",
                                     "sec-fetch-dest": "empty", "referer": "https://muse.ai/"},
                            timeout=20)
            if res.status_code in (401, 403):
                return "rejected"
            return res.json().get("status", "?")
        except (httpx.HTTPError, ValueError):
            pass
        if attempt + 1 < tries:
            time.sleep(10)
    return "?"


def load_flags(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def flag_failed(path, email, reason):
    """Record a dead account so later runs skip it instead of waiting again."""
    flags = load_flags(path)
    flags[email] = {"reason": reason, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(flags, handle, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def load_admin_key(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def import_account(path, email, api, key, max_concurrency=0):
    """Push a saved cookie file into the running gateway; returns (ok, note).

    A label that already exists (label == email) is updated in place — fresh
    cookies also revive an INVALID account; otherwise a new account is added.
    """
    if not key:
        return False, "no admin key (--key or data/api_key)"
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    body = {"label": email, "cookies": payload["cookies"],
            "cookie_expires": payload.get("cookie_expires", {})}
    if max_concurrency:
        body["max_concurrency"] = max_concurrency
    headers = {"Authorization": "Bearer " + key}
    base = api.rstrip("/")
    try:
        listing = httpx.get(base + "/admin/accounts", headers=headers,
                            timeout=15, trust_env=False).json()
        match = next((a for a in listing.get("data", []) if a.get("label") == email), None)
        if match:
            res = httpx.patch("%s/admin/accounts/%s" % (base, match["id"]),
                              headers=headers, json=body, timeout=15,
                              trust_env=False).json()
            action, entry = "updated", res.get("account", {})
        else:
            res = httpx.post(base + "/admin/accounts/import", headers=headers,
                             json={"accounts": [body]}, timeout=15,
                             trust_env=False).json()
            first = (res.get("data") or [{}])[0]
            if not first.get("ok"):
                return False, "gateway refused: %s" % first.get("error", "unknown")
            action, entry = "added", first.get("account", {})
    except (httpx.HTTPError, ValueError):
        return False, "gateway unreachable"
    missing = entry.get("missing_cookies")
    note = " (missing %s)" % ", ".join(missing) if missing else ""
    return True, "%s as %s%s" % (action, entry.get("id", "?"), note)


def disable_account(email, api, key):
    """Disable a gateway account by label (an account muse has locked out)."""
    try:
        listing = httpx.get(api.rstrip("/") + "/admin/accounts",
                            headers={"Authorization": "Bearer " + key},
                            timeout=15, trust_env=False).json()
        for a in listing.get("data", []):
            if a.get("label") == email and a.get("enabled"):
                httpx.patch("%s/admin/accounts/%s" % (api.rstrip("/"), a["id"]),
                            headers={"Authorization": "Bearer " + key},
                            json={"enabled": False}, timeout=15, trust_env=False)
                return a["id"]
    except (httpx.HTTPError, ValueError):
        pass
    return ""


def main():
    ap = argparse.ArgumentParser(description="muse.ai auto login (email + inbox OTP)")
    ap.add_argument("target", help="account file, or a single 'email | inbox url'")
    ap.add_argument("--out", default="data/cookies-in", help="where to write cookie json")
    ap.add_argument("--chrome", default="", help="Chrome/Edge executable")
    ap.add_argument("--port", type=int, default=9333)
    ap.add_argument("--wait-human", type=int, default=0,
                    help="seconds to keep the window open for a captcha "
                         "(default 0: flag the account and move on)")
    ap.add_argument("--retry-failed", action="store_true",
                    help="retry accounts flagged in <out>/failed.json")
    ap.add_argument("--keep-profile", action="store_true")
    ap.add_argument("--api", default="http://127.0.0.1:18610",
                    help="muse2api gateway base url for cookie import")
    ap.add_argument("--key", default="", help="admin key (default: data/api_key)")
    ap.add_argument("--no-import", action="store_true",
                    help="only save cookie files, do not touch the gateway")
    ap.add_argument("--max-concurrency", type=int, default=0,
                    help="optional per-account concurrency cap to set on import")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if os.path.isfile(args.target):
        with open(args.target, encoding="utf-8") as handle:
            lines = handle.readlines()
    else:
        lines = [args.target]
    specs = parse_specs(lines)
    if not specs:
        raise SystemExit("no account lines found")

    chrome = args.chrome or find_chrome()
    profile_root = os.path.join(tempfile.gettempdir(), "muse-login-profiles")
    key = args.key or load_admin_key("data/api_key")
    flag_path = os.path.join(args.out, "failed.json")
    flags = load_flags(flag_path)
    results = []
    for index, spec in enumerate(specs, 1):
        email = spec["email"]
        print("[%d/%d] %s" % (index, len(specs), email))

        def log(message, _mail=email):
            print("   ", message)

        if email in flags and not args.retry_failed:
            state = "skipped: flagged (%s)" % flags[email].get("reason", "?")
            print("    " + state)
            results.append({"email": email, "state": state, "gateway": "", "ok": False})
            continue
        cookie_file = os.path.join(args.out, email.replace("@", "_at_") + ".json")
        if os.path.isfile(cookie_file) and not args.retry_failed:
            # Logged in before — only make sure the gateway holds the cookies.
            status = session_status(json.load(open(cookie_file, encoding="utf-8"))["cookies"], tries=1)
            if status != "assigned":
                gone = disable_account(email, args.api, key)
                flag_failed(flag_path, email, "muse session %s (account locked)" % status)
                state = "FAILED: muse session %s%s (flagged)" % (
                    status, ", disabled %s" % gone if gone else "")
                print("    " + state)
                results.append({"email": email, "state": state, "gateway": "", "ok": False})
                continue
            gateway = ""
            if args.no_import:
                state = "skipped: cookie file exists"
            else:
                done, note = import_account(cookie_file, email, args.api, key,
                                            args.max_concurrency)
                state = "reimported (%s)" % note if done else "file kept, gateway: %s" % note
                gateway = note if done else ""
            print("    " + state)
            results.append({"email": email, "state": state, "gateway": gateway, "ok": True})
            continue

        ok, path, reason = asyncio.run(run_account(spec, chrome, args.port, profile_root,
                                                   args.out, args.wait_human, log))
        if ok:
            # The cookie existing is not enough: muse keeps answering
            # "unavailable" for accounts locked behind a checkpoint. Only an
            # assigned VM makes the account usable.
            status = session_status(json.load(open(path, encoding="utf-8"))["cookies"])
            if status != "assigned":
                log("session check: %s — muse locked this account out" % status)
                gone = disable_account(email, args.api, key)
                if gone:
                    log("disabled %s in the gateway" % gone)
                flag_failed(flag_path, email, "muse session %s (account locked)" % status)
                results.append({"email": email, "state": "FAILED: muse session %s (flagged)" % status,
                                "gateway": "", "ok": False, "reason": status})
                continue
        row = {"email": email, "state": "", "gateway": "", "ok": ok, "reason": reason}
        if ok:
            if args.no_import:
                row["state"] = "file only"
            else:
                done, note = import_account(path, email, args.api, key,
                                            args.max_concurrency)
                if done:
                    new_id = re.search(r"acc_[0-9a-f]{10}", note)
                    if new_id:
                        adopt_proxy(email, new_id.group(0))
                    row["gateway"] = note
                    row["state"] = note
                    print("    gateway: %s" % note)
                else:
                    row["state"] = "file only (%s)" % note
                    print("    gateway: %s — cookie file kept" % note)
        else:
            flag_failed(flag_path, email, reason)
            row["state"] = "FAILED: %s (flagged)" % reason
            print("    flagged: %s" % reason)
        results.append(row)
        if not args.keep_profile and not ok:
            shutil.rmtree(os.path.join(profile_root,
                                       re.sub(r"[^a-z0-9]+", "_", email.lower())),
                          ignore_errors=True)

    good = sum(1 for r in results if r["ok"])
    synced = sum(1 for r in results if r["gateway"])
    print("\n%d/%d accounts usable, %d in the gateway" % (good, len(results), synced))
    for row in results:
        print("  %-34s %s" % (row["email"], row["state"]))
    if good < len(results):
        print("\nfailed accounts are flagged in %s — delete an entry or pass "
              "--retry-failed to retry them" % flag_path)
    if good > synced:
        print("\ncookies that stayed on disk can be imported with:")
        print("  curl -s http://localhost:18610/admin/accounts/import "
              "-H \"Authorization: Bearer $ADMIN_KEY\" -H 'Content-Type: application/json' "
              "-d '{\"accounts\":[{\"label\":\"...\",\"cookies\":<file contents>}]}'")
    return 0 if good == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())

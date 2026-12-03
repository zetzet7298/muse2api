"""Per-account sticky proxy: one muse account per proxy IP (Human 2026-12-03).

Proxy list: the shared Webshare static list in ``~/.hy3d/proxy.json`` (``"static"``:
``host:port:user:pass``; hy3d-api keeps it in sync with the shared key store
``~/.webshare/keys.json``). Other providers (ElevenLabs, hy3d) may use the same IPs;
only muse accounts are kept 1:1.

Assignment is stored in ``<data_dir>/proxy-map.json`` (``{account_id: "host:port" | "direct"}``),
so an account keeps its IP across restarts. A new account takes the first IP no other muse
account holds; when every IP is taken it falls back to the PC IP (``direct``). An account that
sits on ``direct`` moves to a proxy as soon as one is free. A dead proxy is swapped for a free
one (``avoid``) and the new choice is saved.

Env: ``MUSE2API_ACCOUNT_PROXY=0`` turns it off, ``MUSE2API_PROXY_FILE`` overrides the list.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger(__name__)

PROXY_FILE = Path(os.environ.get("MUSE2API_PROXY_FILE")
                  or Path.home() / ".hy3d" / "proxy.json")
_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get("MUSE2API_ACCOUNT_PROXY", "1").lower() not in ("0", "false", "no", "off")


def _url(spec: str) -> str:
    host, port, *auth = spec.replace("http://", "").split(":")
    return f"http://{':'.join(auth) + '@' if auth else ''}{host}:{port}"


def host_of(url: str | None) -> str:
    return url.rsplit("@", 1)[-1].replace("http://", "") if url else "direct"


def pool() -> dict[str, str]:
    """{"host:port": proxy url} in file order."""
    if not enabled():
        return {}
    try:
        specs = json.loads(PROXY_FILE.read_text(encoding="utf-8")).get("static", [])
    except (OSError, ValueError):
        return {}
    out = {}
    for spec in specs:
        url = _url(spec)
        out[host_of(url)] = url
    return out


def _map_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "proxy-map.json"


def load_map(data_dir: Path | str) -> dict[str, str]:
    try:
        return json.loads(_map_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def proxy_for(account_id: str, data_dir: Path | str = "data", avoid: set[str] | None = None) -> str | None:
    """Proxy URL for this account (None = PC IP). ``avoid``: hosts that just failed."""
    by = pool()
    if not by:
        return None
    bad = set(avoid or ())
    with _lock:
        cur_map = load_map(data_dir)
        cur = cur_map.get(account_id)
        if cur in by and cur not in bad:
            return by[cur]
        taken = {h for a, h in cur_map.items() if a != account_id}
        free = [h for h in by if h not in taken and h not in bad]
        pick = free[0] if free else "direct"
        if pick != cur:
            cur_map[account_id] = pick
            path = _map_path(data_dir)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cur_map, indent=1), encoding="utf-8")
            os.replace(tmp, path)
            log.info("account %s -> proxy %s%s", account_id, pick,
                     f" (was {cur})" if cur else "")
        return by.get(pick)


def assign_all(account_ids: list[str], data_dir: Path | str = "data") -> dict[str, str]:
    """Assign in the given order (oldest account first); returns {account_id: host|direct}."""
    return {a: host_of(proxy_for(a, data_dir)) for a in account_ids}

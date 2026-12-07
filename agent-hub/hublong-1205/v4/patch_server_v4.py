#!/usr/bin/env python3
"""HUBLEAK1206 v4 patch for server.py: dual-token rotation, admin rotate endpoint, access-log redaction.
Idempotent. Usage: python3 patch_server_v4.py ~/agent-mcp-hub/server.py"""
import sys
p = sys.argv[1]
s = open(p).read()
if "HUBV4_ROTATION" in s:
    print("server.py already has v4"); sys.exit(0)
anchor = 'if __name__ == "__main__":'
assert s.count(anchor) == 1, "main guard not found exactly once"
block = r'''
# ---- HUBV4_ROTATION (HUBLEAK1206, owner: Claude thread "Let Codex run long builds on LL Hub") ----
# Tokens: ~/.config/agent-mcp-hub/secret.token (primary) + secret.token.next (staged). Both are accepted,
# re-read on file change, so rotation needs no restart. POST /api/admin/token (Bearer PRIMARY in header only):
#   {"action":"stage","token":"..."} writes secret.token.next; {"action":"promote"} makes it primary (old one dies);
#   {"action":"status"} says which files exist. Values are never returned or logged.
import json as _v4json, logging as _v4log, os as _v4os, re as _v4re
from pathlib import Path as _V4Path
_V4DIR = _V4Path.home() / ".config" / "agent-mcp-hub"
_V4PRI, _V4NXT = _V4DIR / "secret.token", _V4DIR / "secret.token.next"
_v4cache = {"key": None, "toks": ()}

def _v4_read(p):
    try:
        return p.read_text().strip()
    except FileNotFoundError:
        return ""

def _v4_tokens():
    key = tuple((f.stat().st_mtime_ns if f.exists() else 0) for f in (_V4PRI, _V4NXT))
    if key != _v4cache["key"]:
        _v4cache["toks"] = tuple(t for t in (_v4_read(_V4PRI), _v4_read(_V4NXT)) if t)
        _v4cache["key"] = key
    return _v4cache["toks"]

def _v4_valid(self, candidate):
    if not candidate:
        return False
    c = candidate.strip()
    ok = False
    for t in _v4_tokens():
        ok = secrets.compare_digest(c, t) or ok
    return ok

HubAuthMiddleware._valid_token = _v4_valid
HubAuthMiddleware.cookie_sig = property(
    lambda self: make_cookie_value(_v4_tokens()[0]) if _v4_tokens() else "x",
    lambda self, v: None,
)

_V4_RX = [(_v4re.compile(r"/t/[^/\s\"?]+"), "/t/<redacted>"),
          (_v4re.compile(r"(?i)([?&](?:token|key|auth|access_token|secret|api_key|sig)=)[^&\s\"]+"), r"\1<redacted>")]

def _v4_scrub(text):
    for rx, rep in _V4_RX:
        text = rx.sub(rep, text)
    for t in _v4_tokens():
        text = text.replace(t, "<redacted>")
    return text

class _V4AccessFilter(_v4log.Filter):
    def filter(self, record):
        try:
            if record.args:
                record.args = tuple(_v4_scrub(a) if isinstance(a, str) else a for a in record.args)
            if isinstance(record.msg, str):
                record.msg = _v4_scrub(record.msg)
        except Exception:
            pass
        return True

_V4_FILTER = _V4AccessFilter()

def _v4_install_filter():
    for name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
        lg = _v4log.getLogger(name)
        if _V4_FILTER not in lg.filters:
            lg.addFilter(_V4_FILTER)
        for h in lg.handlers:
            if _V4_FILTER not in h.filters:
                h.addFilter(_V4_FILTER)

_v4_install_filter()
_v4_orig_call = HubAuthMiddleware.__call__

async def _v4_json(send, code, obj):
    body = _v4json.dumps(obj).encode()
    await send({"type": "http.response.start", "status": code, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})

async def _v4_call(self, scope, receive, send):
    _v4_install_filter()
    if scope.get("type") == "http" and scope.get("path") == "/api/admin/token":
        hdr = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        auth = hdr.get("authorization", "")
        pri = _v4_read(_V4PRI)
        if scope.get("method") != "POST" or not auth.lower().startswith("bearer ") or not pri \
                or not secrets.compare_digest(auth[7:].strip(), pri):
            await _v4_json(send, 403, {"error": "primary bearer token required in header"}); return
        raw = b""
        while True:
            m = await receive()
            raw += m.get("body", b"")
            if not m.get("more_body"):
                break
        try:
            req = _v4json.loads(raw or b"{}")
        except Exception:
            await _v4_json(send, 400, {"error": "bad json"}); return
        act = req.get("action")
        if act == "stage":
            tok = str(req.get("token", "")).strip()
            if not _v4re.fullmatch(r"[A-Za-z0-9_-]{40,128}", tok):
                await _v4_json(send, 400, {"error": "token must be 40-128 url-safe chars"}); return
            tmp = _V4NXT.with_suffix(".tmp")
            tmp.write_text(tok + "\n"); _v4os.chmod(tmp, 0o600); _v4os.replace(tmp, _V4NXT)
            await _v4_json(send, 200, {"ok": True, "staged": True}); return
        if act == "promote":
            if not _V4NXT.exists():
                await _v4_json(send, 409, {"error": "nothing staged"}); return
            _v4os.chmod(_V4NXT, 0o600); _v4os.replace(_V4NXT, _V4PRI)
            await _v4_json(send, 200, {"ok": True, "promoted": True}); return
        if act == "status":
            await _v4_json(send, 200, {"primary": _V4PRI.exists(), "staged": _V4NXT.exists(), "accepted": len(_v4_tokens())}); return
        await _v4_json(send, 400, {"error": "action must be stage, promote or status"}); return
    await _v4_orig_call(self, scope, receive, send)

HubAuthMiddleware.__call__ = _v4_call
# ---- end HUBV4_ROTATION ----

'''
s = s.replace(anchor, block + anchor)
open(p, "w").write(s)
print("server.py patched with v4 rotation + log redaction")

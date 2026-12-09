"""Owner-run v9 deployment. Only the user running deploy.sh restarts launchd."""
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import config
from hub_db import HubDB, utc_from_epoch, utc_now

PKG = Path(__file__).resolve().parent
HUB = Path.home() / "agent-mcp-hub"
CLI = HUB / "pkg-v7/manage_webhooks.py"
NAME = "claude-code-cloud"
URL = "https://nikvklykfhxaltzamtpw.supabase.co/functions/v1/ll-hub-webhook"
MESSAGE = dict(sender="codex", recipient=NAME, channel="general", status_tag="request",
               body="HUBWEBHOOK1209 live test, tag HUBWHTEST1209: no reply needed")
BASE = {"config.py": "7c1c0f0b2bf7790dc3e387c4db75739745e4d871fa196409c869d90ef310a5b3",
        "hub_db.py": "06af0f5dfb4686dc47752c4fa095c647ecf92f6a00c40315817ece863e7944cd"}
MANIFEST = ".deploy-manifest.json"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(), mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def verify():
    manifest = json.loads((HUB / MANIFEST).read_bytes())
    for name, expected in manifest.items():
        if Path(name).name != name or digest(HUB / name) != expected:
            raise RuntimeError("live manifest drift")
    current = {name: manifest.get(name) for name in BASE}
    desired = {name: digest(PKG / name) for name in BASE}
    if current not in (BASE, desired):
        raise RuntimeError("unexpected live baseline")
    if digest(CLI) != "985374d41c73c5fcbe1dd06f52bc57d99e99e9eb353065671fd9017ac7985245":
        raise RuntimeError("owner CLI changed")
    return manifest | desired


def restart():
    subprocess.run(["/bin/launchctl", "kickstart", "-k",
                    f"gui/{os.getuid()}/com.louis.agent-mcp-hub"], check=True)


def request(path, token, data=None):
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", 8787, timeout=3)) as conn:
        conn.request("GET" if data is None else "POST", path,
                     None if data is None else json.dumps(data),
                     {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"local hub HTTP {response.status}")
        return json.loads(response.read())


def health(token):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if request("/health", token).get("status") == "ok" and isinstance(
                    request("/api/messages?limit=1", token), list):
                return
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            pass
        time.sleep(1)
    raise RuntimeError("authenticated health check failed")


def cli(*args):
    # The owner CLI imports config/hub_db from the installed hub.
    result = subprocess.run([sys.executable, "-E", "-B", str(CLI), *args],
                            capture_output=True, check=True)
    return json.loads(result.stdout)


def secret_file():
    path = config.HUB_WEBHOOK_SECRETS_PATH
    if path.is_symlink():
        raise RuntimeError("unexpected secrets symlink")
    contents = json.loads(path.read_bytes()) if path.exists() else {}
    if not isinstance(contents, dict):
        raise RuntimeError("invalid secrets file")
    return path, contents


def write_secret(entry, was_absent=False):
    path, entries = secret_file()
    if entry is None:
        entries.pop(NAME, None)
    else:
        entries[NAME] = entry
    if was_absent and not entries:
        path.unlink(missing_ok=True)
    else:
        atomic(path, json.dumps(entries, indent=2).encode() + b"\n", 0o600)


def restore_subscription(db, prior):
    with db._conn() as con:
        if prior is None:
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("DELETE FROM webhook_subscriptions WHERE name=?", (NAME,))
        else:
            columns = [col for col in prior.keys() if col != "id"]
            setters = ", ".join(col + "=?" for col in columns)
            con.execute(f"UPDATE webhook_subscriptions SET {setters} WHERE id=?",
                        [prior[col] for col in columns] + [prior["id"]])


def smoke(db, token, sub_id):
    with db._conn() as con:
        where = " AND ".join(key + "=?" for key in MESSAGE)
        existing = con.execute(f"SELECT * FROM messages WHERE {where} ORDER BY id DESC LIMIT 1",
                               tuple(MESSAGE.values())).fetchone()
    if existing is None:
        msg_id = request("/api/messages", token, MESSAGE)["id"]
    else:
        msg_id = existing["id"]
        # Reuse the exact message after a rollback removed its subscription/outbox.
        with db._conn() as con:
            row = con.execute("SELECT status FROM webhook_deliveries WHERE sub_id=? AND message_id=?",
                              (sub_id, msg_id)).fetchone()
            if row is None:
                con.execute("""INSERT INTO webhook_deliveries
                    (sub_id,message_id,status,next_attempt_at,created_at) VALUES (?,?,'pending',?,?)""",
                            (sub_id, msg_id, utc_from_epoch(time.time() + 30), utc_now()))
            elif row["status"] in {"failed", "dropped"}:
                con.execute("""UPDATE webhook_deliveries
                    SET status='pending', attempts=0, next_attempt_at=?, last_http_status=NULL,
                        last_error=NULL, batch_id=NULL, sent_at=NULL
                    WHERE sub_id=? AND message_id=? AND status IN ('failed','dropped')""",
                            (utc_from_epoch(time.time() + 30), sub_id, msg_id))
    deadline = time.monotonic() + 90
    while True:
        with db._conn() as con:
            row = con.execute("""SELECT status,last_http_status FROM webhook_deliveries
                WHERE sub_id=? AND message_id=?""", (sub_id, msg_id)).fetchone()
        if row and row["status"] in {"sent", "failed", "dropped"}:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(1, remaining))
    for recent in cli("deliveries", "--sub", NAME, "--limit", "3"):
        print(recent["status"], recent["last_http_status"], flush=True)
    if not row or row["status"] != "sent" or not 200 <= (row["last_http_status"] or 0) < 300:
        raise RuntimeError("tagged delivery unconfirmed")


def deploy():
    manifest = verify()
    subprocess.run([sys.executable, "-E", "-B", str(PKG / "test_v9.py")],
                   stdout=subprocess.DEVNULL, check=True)
    if not config.TOKEN_PATH.is_file() or not config.TOKEN_PATH.read_bytes().strip():
        raise RuntimeError("existing primary token required")
    token = config.get_or_create_token()
    if token != config.TOKEN_PATH.read_text().strip():
        raise RuntimeError("config token differs from hub primary")
    health(token)
    db = HubDB()
    if not db.is_webhooks_enabled():
        raise RuntimeError("webhooks disabled")
    path, entries = secret_file()
    was_absent = not path.exists()
    prior_secret = entries.get(NAME)
    with db._conn() as con:
        prior = con.execute("SELECT * FROM webhook_subscriptions WHERE name=?", (NAME,)).fetchone()
    backup = Path(tempfile.mkdtemp(prefix="backup-hublong-v9-", dir=HUB))
    for name in (*BASE, MANIFEST):
        shutil.copy2(HUB / name, backup / name)
    print("Backup", backup, flush=True)
    secret_changed = sub_changed = False
    try:
        for name in BASE:
            atomic(HUB / name, (PKG / name).read_bytes(), 0o444)
        atomic(HUB / MANIFEST, json.dumps(manifest, indent=1).encode(), 0o444)
        verify()
        restart()
        health(token)
        secret_changed = True
        write_secret({"auth_header": "X-LL-Hub-Client: claude-code-cloud", "hmac_secret": token})
        sub_changed = True
        sub = cli("add", "--name", NAME, "--url", URL, "--secret-ref", NAME, "--recipients", NAME,
                  "--mention-terms", NAME, "--exclude-senders", "hub,claude-code-cloud",
                  "--exclude-tags", "started,HUBSPAWN", "--debounce-urgent", "30",
                  "--debounce-other", "120", "--max-per-hour", "30")
        smoke(db, token, sub["id"])
    except BaseException:
        # Attempt every independent recovery step even when another one fails.
        failures = []
        def recover(label, fn, *args):
            try:
                fn(*args)
            except Exception:
                failures.append(label)
        if sub_changed:
            recover("subscription", restore_subscription, db, prior)
        if secret_changed:
            recover("secret", write_secret, prior_secret, was_absent)
        for name in (*BASE, MANIFEST):
            recover(name, atomic, HUB / name, (backup / name).read_bytes(), 0o444)
        recover("restart", restart)
        recover("health", health, token)
        print("Rollback:", ", ".join(failures) + " failed" if failures else "healthy", flush=True)
        raise


if __name__ == "__main__":
    try:
        with open(HUB / ".deploy-v9.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deploy()
    except Exception as error:
        # Third-party exception text may contain response bodies. Print safe errors only.
        print(str(error) if type(error) is RuntimeError else type(error).__name__, file=sys.stderr)
        sys.exit(1)

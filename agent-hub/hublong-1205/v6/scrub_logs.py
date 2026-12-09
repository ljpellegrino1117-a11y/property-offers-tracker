#!/usr/bin/env python3
"""HUBLEAK1206: redact hub tokens from hub logs IN PLACE (same inode, so launchd's open log stays valid).
Prints counts only, never values."""
import re, sys
from pathlib import Path
cfg = Path.home() / ".config" / "agent-mcp-hub"
toks = [p.read_text().strip() for p in (cfg / "secret.token", cfg / "secret.token.next") if p.exists()]
toks = [t for t in toks if t]
rx = [(re.compile(r"/t/[^/\s\"?]+"), "/t/<redacted>"),
      (re.compile(r"(?i)([?&](?:token|key|auth|access_token|secret|api_key|sig)=)[^&\s\"]+"), r"\1<redacted>")]
total = 0
for f in sorted((Path.home() / ".local/share/agent-mcp-hub/logs").glob("*.log")):
    with open(f, "r+", encoding="utf-8", errors="surrogateescape") as fh:
        s = fh.read()
        n = 0
        for r, rep in rx:
            s, k = r.subn(rep, s); n += k
        for t in toks:
            n += s.count(t); s = s.replace(t, "<redacted>")
        if n:
            fh.seek(0); fh.truncate(0); fh.write(s)
    left = sum(open(f, encoding="utf-8", errors="surrogateescape").read().count(t) for t in toks)
    print(f"{f.name}: redacted {n}, token occurrences left {left}")
    total += left
sys.exit(1 if total else 0)

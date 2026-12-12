#!/usr/bin/env python3
"""Regenerate the public Property Offer Tracker snapshot (index.html) from a
raw `listproperties` export of the property-offer-tracker artifact, sanitize
it for public display, audit it, and optionally push it to the public GitHub
repo (Pages source: main branch, root).

Usage:
  python3 publish_snapshot.py <raw-listproperties.json> [--push]

The raw export is the JSON returned by the artifact action `listproperties`
(the full {"data": {...}} tool output or just the data object). It is NEVER
published: only the sanitized index.html leaves this machine.

Sanitization (Louis's display rule + public-page privacy):
  - Whitelist fields only. Dropped: agentName, agentPhone (personal contact
    details), lastContact, nextStep, standing, listingNote, cocSummary
    (internal narrative / process labels), offerCeiling (negotiating limit),
    uw* underwriting-input JSON, internal ids.
  - listingUrl query strings are stripped (one board URL embeds an MLS
    number in a uniqueListingId parameter).
  - Deadline rows keep propertyLabel/title/dueDate/status/workstream only;
    detail and owner are dropped.
  - A final regex audit fails the build if any phone number, email address,
    MLS number, file path, or message/run id pattern survives in the HTML.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
OWNER = "luxury-lodging"
REPO = "property-offers-tracker"
PAGES_URL = f"https://{OWNER}.github.io/{REPO}/"
GH_API = Path.home() / "workspace/custom-connectors/custom.legacy-github/bin/gh-api"

STATUS_ORDER = ["offer_out", "under_contract", "decision_needed", "evaluating", "passed"]
STATUS_LABEL = {
    "offer_out": "Offers out",
    "under_contract": "Under contract",
    "decision_needed": "Decision needed",
    "evaluating": "Evaluating",
    "passed": "Passed / closed",
}
DL_LABEL = {"open": "Open", "gap": "Needs attention", "done": "Done"}
ALLOWED_PROPERTY_KEYS = frozenset({
    "address", "city", "status", "rank", "askPrice", "offerPrice",
    "unitsBeds", "bestUse", "cocInPlace", "cocMarket", "cocLuxury",
    "returnsNote", "rents", "taxes", "earnest", "sellerCredit",
    "terms", "expiresAt", "closeDate", "listingUrl",
})
ALLOWED_DEADLINE_KEYS = frozenset({
    "propertyLabel", "title", "dueDate", "status", "workstream",
})
AUDIT_RULES = [
    ("phone", re.compile(r"\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}")),
    ("email", re.compile(r"[\w.\-]+@[\w.\-]+\.[A-Za-z]{2,}")),
    ("MLS", re.compile(r"\bMLS\b|\buniqueListingId\b")),
    ("file path", re.compile(r"/home/hatch|~/workspace|\.md\b|\.json\b")),
    ("internal id", re.compile(r"\b1a[0-9a-f]{10,}\b|\bmsg [0-9a-f\-]{8,}\b|routine_runs|cron")),
]

PHONE_RE = AUDIT_RULES[0][1]
EMAIL_RE = AUDIT_RULES[1][1]
MLS_RE = AUDIT_RULES[2][1]
PATH_RE = AUDIT_RULES[3][1]
ID_RE = AUDIT_RULES[4][1]


def fail(msg: str) -> None:
    print(f"AUDIT FAILED: {msg}", file=sys.stderr)
    sys.exit(1)


def clean_url(url: str | None) -> str | None:
    if not url:
        return None
    return url.split("?")[0]


def money(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValueError(f"money value must be a finite number or None, got {v!r}")
    return f"${v:,.0f}"


def fmt_date(iso: str | None, with_time: bool = False) -> str | None:
    if not iso:
        return None
    # Date-only values (dueDate, closeDate) are calendar dates, not instants.
    # Converting them from midnight UTC to ET showed every one a day early.
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:T00:00(?::00(?:\.0+)?)?(?:Z|[+-]00:?00)?)?", iso.strip())
    if m and not with_time:
        d = datetime.strptime(m.group(1), "%Y-%m-%d")
        return d.strftime("%b %-d, %Y")
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    et = dt.astimezone(ZoneInfo("America/New_York"))
    if with_time:
        return et.strftime("%b %-d, %Y · %-I:%M %p ET")
    return et.strftime("%b %-d, %Y")


def validate_export(data: dict) -> None:
    if not isinstance(data, dict):
        raise ValueError("export payload must be a dict")
    props = data.get("properties")
    if not isinstance(props, list):
        raise ValueError("export payload must contain a 'properties' list")
    for idx, prop in enumerate(props):
        if not isinstance(prop, dict):
            raise ValueError(f"properties[{idx}] must be a dict")
    deadlines = data.get("deadlines")
    if deadlines is not None:
        if not isinstance(deadlines, list):
            raise ValueError("'deadlines' must be a list when present")
        for idx, dl in enumerate(deadlines):
            if not isinstance(dl, dict):
                raise ValueError(f"deadlines[{idx}] must be a dict")
    last_refresh = data.get("lastRefreshAt")
    if last_refresh is not None and not isinstance(last_refresh, str):
        raise ValueError("'lastRefreshAt' must be a string when present")


def validate_board(board: dict) -> None:
    if not isinstance(board, dict):
        raise ValueError("board must be a dict")
    props = board.get("properties")
    deadlines = board.get("deadlines")
    if not isinstance(props, list) or not isinstance(deadlines, list):
        raise ValueError("board must contain 'properties' and 'deadlines' lists")
    for idx, prop in enumerate(props):
        if not isinstance(prop, dict):
            raise ValueError(f"board.properties[{idx}] must be a dict")
        extra_keys = set(prop.keys()) - ALLOWED_PROPERTY_KEYS
        if extra_keys:
            raise ValueError(f"board.properties[{idx}] contains non-whitelisted keys: {sorted(extra_keys)}")
        status = prop.get("status")
        if status not in STATUS_ORDER:
            raise ValueError(f"board.properties[{idx}].status must be one of {STATUS_ORDER}, got {status!r}")
        for price_key in ("askPrice", "offerPrice"):
            val = prop.get(price_key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val)):
                raise ValueError(f"board.properties[{idx}].{price_key} must be a finite number or None, got {val!r}")
        url = prop.get("listingUrl")
        if url is not None:
            if not isinstance(url, str) or not url.startswith(("http://", "https://")) or "?" in url:
                raise ValueError(f"board.properties[{idx}].listingUrl must be an http(s) URL without query params")
    for idx, dl in enumerate(deadlines):
        if not isinstance(dl, dict):
            raise ValueError(f"board.deadlines[{idx}] must be a dict")
        extra_keys = set(dl.keys()) - ALLOWED_DEADLINE_KEYS
        if extra_keys:
            raise ValueError(f"board.deadlines[{idx}] contains non-whitelisted keys: {sorted(extra_keys)}")
        due = dl.get("dueDate")
        if due is not None and not isinstance(due, str):
            raise ValueError(f"board.deadlines[{idx}].dueDate must be a string or None")
        dl_status = dl.get("status")
        if dl_status is not None and not isinstance(dl_status, str):
            raise ValueError(f"board.deadlines[{idx}].status must be a string or None")


def sanitize(data: dict) -> dict:
    validate_export(data)
    props = []
    for p in data.get("properties", []):
        props.append({
            "address": p.get("address"),
            "city": p.get("city"),
            "status": p.get("status"),
            "rank": p.get("rank"),
            "askPrice": p.get("askPrice"),
            "offerPrice": p.get("offerPrice"),
            "unitsBeds": p.get("unitsBeds"),
            "bestUse": p.get("bestUse"),
            "cocInPlace": p.get("cocInPlace"),
            "cocMarket": p.get("cocMarket"),
            "cocLuxury": p.get("cocLuxury"),
            "returnsNote": p.get("returnsNote"),
            "rents": p.get("rents"),
            "taxes": p.get("taxes"),
            "earnest": p.get("earnest"),
            "sellerCredit": p.get("sellerCredit"),
            "terms": p.get("terms"),
            "expiresAt": p.get("expiresAt"),
            "closeDate": p.get("closeDate"),
            "listingUrl": clean_url(p.get("listingUrl")),
        })
    dls = []
    for d in data.get("deadlines") or []:
        dls.append({
            "propertyLabel": d.get("propertyLabel"),
            "title": d.get("title"),
            "dueDate": d.get("dueDate"),
            "status": d.get("status"),
            "workstream": d.get("workstream"),
        })
    return {"properties": props, "deadlines": dls,
            "lastRefreshAt": data.get("lastRefreshAt")}


def find_audit_violations(page: str) -> list[str]:
    violations = []
    for name, rx in AUDIT_RULES:
        m = rx.search(page)
        if m:
            snippet = page[max(0, m.start() - 40):m.end() + 40]
            violations.append(f"{name} pattern survived in output: ...{snippet!r}...")
    return violations


def audit(page: str) -> None:
    violations = find_audit_violations(page)
    if violations:
        fail(violations[0])


def esc(v) -> str:
    return html.escape(str(v)) if v is not None else ""


def card(p: dict) -> str:
    rows = []
    ask, offer = money(p["askPrice"]), money(p["offerPrice"])
    if ask:
        rows.append(f"<div class='row'><span>Ask</span><b>{ask}</b></div>")
    if offer:
        rows.append(f"<div class='row'><span>Our offer</span><b>{offer}</b></div>")
    if p["unitsBeds"]:
        rows.append(f"<div class='row'><span>Units / beds</span><b>{esc(p['unitsBeds'])}</b></div>")
    exp = fmt_date(p["expiresAt"], with_time=True)
    if exp:
        label = "Offer expires" if p["status"] == "offer_out" else "Key date"
        rows.append(f"<div class='row'><span>{label}</span><b>{esc(exp)}</b></div>")
    cd = fmt_date(p["closeDate"])
    if cd:
        rows.append(f"<div class='row'><span>Closing</span><b>{esc(cd)}</b></div>")
    coc = []
    if p["cocInPlace"]:
        coc.append(f"<div class='coc'><span>In-place rent</span><p>{esc(p['cocInPlace'])}</p></div>")
    if p["cocMarket"]:
        coc.append(f"<div class='coc'><span>Market rent</span><p>{esc(p['cocMarket'])}</p></div>")
    if p["cocLuxury"]:
        coc.append(f"<div class='coc'><span>Luxury Lodging (STR)</span><p>{esc(p['cocLuxury'])}</p></div>")
    coc_html = f"<div class='cocgrid'>{''.join(coc)}</div>" if coc else ""
    extra = []
    for label, key in [("Rents", "rents"), ("Taxes", "taxes"), ("Earnest", "earnest"),
                       ("Seller credit", "sellerCredit"), ("Terms", "terms"),
                       ("Best use", "bestUse")]:
        if p[key]:
            extra.append(f"<p class='note'><b>{label}:</b> {esc(p[key])}</p>")
    if p["returnsNote"]:
        extra.append(f"<p class='note'><b>Returns:</b> {esc(p['returnsNote'])}</p>")
    link = ""
    if p["listingUrl"]:
        link = f"<p class='note'><a href='{esc(p['listingUrl'])}' rel='noopener'>Public listing</a></p>"
    rank = f" <span class='rank'>#{esc(p['rank'])}</span>" if p["rank"] else ""
    return (f"<article class='card'><h3>{esc(p['address'])}{rank}</h3>"
            f"<p class='city'>{esc(p['city'] or '')}</p>{''.join(rows)}{coc_html}"
            f"{''.join(extra)}{link}</article>")


def render(board: dict, generated_at: datetime | None = None) -> str:
    validate_board(board)
    props = board["properties"]
    counts = {s: sum(1 for p in props if p["status"] == s) for s in STATUS_ORDER}
    if sum(counts.values()) != len(props):
        raise AssertionError("rendered status counts must equal total property count")
    counts_line = " · ".join(
        f"{counts[s]} {STATUS_LABEL[s].lower()}" for s in STATUS_ORDER if counts[s])
    sections = []
    for s in STATUS_ORDER:
        group = [p for p in props if p["status"] == s]
        if not group:
            continue
        sections.append(
            f"<h2>{STATUS_LABEL[s]} ({counts[s]})</h2><div class='grid'>"
            + "".join(card(p) for p in group) + "</div>")
    open_dls = [d for d in board["deadlines"] if d["status"] != "done"]
    dl_rows = []
    for d in sorted(open_dls, key=lambda x: x["dueDate"] or "9999"):
        dl_rows.append(
            f"<tr><td>{esc(fmt_date(d['dueDate']) or '')}</td>"
            f"<td>{esc(d['propertyLabel'] or '')}</td><td>{esc(d['title'] or '')}</td>"
            f"<td>{esc(d['workstream'] or '')}</td>"
            f"<td>{esc(DL_LABEL.get(d['status'], d['status']))}</td></tr>")
    dl_html = ""
    if dl_rows:
        dl_html = ("<h2>Under-contract deadlines</h2><table><thead><tr><th>Due</th>"
                   "<th>Property</th><th>Item</th><th>Workstream</th><th>Status</th>"
                   "</tr></thead><tbody>" + "".join(dl_rows) + "</tbody></table>")
    refreshed = fmt_date(board.get("lastRefreshAt"), with_time=True) or ""
    et_tz = ZoneInfo("America/New_York")
    if generated_at is None:
        now_dt = datetime.now(et_tz)
    elif generated_at.tzinfo is None:
        now_dt = generated_at.replace(tzinfo=et_tz)
    else:
        now_dt = generated_at.astimezone(et_tz)
    now_et = now_dt.strftime("%b %-d, %Y · %-I:%M %p ET")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Property Offer Tracker</title>
<style>
body{{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;margin:0;background:#f6f7f9;color:#1c2430}}
header{{background:#12314e;color:#fff;padding:22px 20px}}
header h1{{margin:0 0 6px;font-size:22px}} header p{{margin:2px 0;opacity:.85;font-size:14px}}
main{{max-width:1180px;margin:0 auto;padding:18px 16px 40px}}
h2{{font-size:17px;margin:26px 0 12px;color:#12314e}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px}}
.card{{background:#fff;border:1px solid #dde3ea;border-radius:10px;padding:14px 16px}}
.card h3{{margin:0;font-size:16px}} .rank{{color:#8a94a6;font-weight:600}}
.city{{margin:2px 0 10px;font-size:13px;color:#5b6678}}
.row{{display:flex;justify-content:space-between;border-top:1px solid #eef1f5;padding:6px 0;font-size:14px}}
.row span{{color:#5b6678}} .cocgrid{{margin-top:10px;display:grid;gap:8px}}
.coc{{background:#f0f4f8;border-radius:8px;padding:8px 10px}} .coc span{{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:#46617e}}
.coc p{{margin:3px 0 0;font-size:13.5px}}
.note{{font-size:13.5px;margin:8px 0 0}} a{{color:#1663b8}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #dde3ea;border-radius:10px;overflow:hidden;font-size:14px}}
th,td{{text-align:left;padding:8px 10px;border-top:1px solid #eef1f5}} th{{background:#eef2f7;border-top:none}}
footer{{color:#5b6678;font-size:13px;text-align:center;padding:18px}}
</style></head><body>
<header><h1>Property Offer Tracker</h1>
<p>{esc(counts_line)} · {len(props)} properties total</p>
<p>Board data refreshed {esc(refreshed)} · Public snapshot generated {esc(now_et)}</p></header>
<main>{''.join(sections)}{dl_html}</main>
<footer>Illinois New Realty Holdings — acquisition pipeline snapshot. Figures are underwriting estimates, not guarantees.</footer>
</body></html>"""


def push(page: str) -> None:
    payload = {"index.html": page}
    for name, content in payload.items():
        body = {"message": f"Refresh tracker snapshot {datetime.now(ZoneInfo('America/New_York')).strftime('%Y-%m-%d %H:%M ET')}",
                "content": base64.b64encode(content.encode()).decode()}
        # include sha when the file already exists
        env = dict(os.environ, PYTHONPATH="/opt/muse/skills/custom-connector-setup/bin")
        chk = subprocess.run([sys.executable, str(GH_API), "GET",
                              f"repos/{OWNER}/{REPO}/contents/{name}"],
                             capture_output=True, text=True, env=env)
        if chk.returncode == 0:
            try:
                body["sha"] = json.loads(chk.stdout)["sha"]
            except (json.JSONDecodeError, KeyError, TypeError):
                pass
        tmp = HERE / ".push-body.json"
        try:
            tmp.write_text(json.dumps(body))
            out = subprocess.run([sys.executable, str(GH_API), "PUT",
                                  f"repos/{OWNER}/{REPO}/contents/{name}",
                                  "--data", f"@{tmp}"], capture_output=True, text=True, env=env)
        finally:
            tmp.unlink(missing_ok=True)
        if out.returncode != 0:
            fail(f"push of {name} failed: {out.stdout} {out.stderr}")


def _write_atomic(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".index-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate the public tracker snapshot.")
    parser.add_argument("export", type=Path, help="Path to the listproperties JSON export")
    parser.add_argument("--push", action="store_true", help="Publish the audited snapshot")
    args = parser.parse_args()
    raw = json.loads(args.export.read_text())
    data = raw.get("data", raw) if isinstance(raw, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("properties"), list):
        parser.error("expected a listproperties export with a properties array")
    board = sanitize(data)
    page = render(board)
    audit(page)
    out_path = HERE / "index.html"
    _write_atomic(out_path, page)
    print(f"index.html written ({len(page)} bytes), audit passed")
    if args.push:
        push(page)
        print(f"pushed to GitHub ({PAGES_URL})")


if __name__ == "__main__":
    main()

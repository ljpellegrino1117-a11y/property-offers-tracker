#!/usr/bin/env python3
"""Static analysis, public-repo hygiene, deploy-boundary, and doc-contract checks.

Python stdlib only. Scopes active checks to the tracker codebase, scripts,
tests, docs, CI, and public HTML snapshots (excluding legacy archive directories).
"""
from __future__ import annotations

import ast
import html.parser
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import publish_snapshot  # noqa: E402

SKIP_DIRS = {".git", "__pycache__", "agent-hub"}
TEXT_SUFFIXES = {".py", ".md", ".yml", ".yaml", ".json", ".html", ".txt"}
TEXT_FILENAMES = {"Dockerfile", "Caddyfile", ".dockerignore", ".gitignore"}

DISALLOWED_CALLS = {"__import__", "eval", "exec"}

# Constructed cleanly so this module never triggers secret scanners on itself.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("GitHub classic token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Anthropic/OpenAI key", re.compile(r"\bsk-(?:ant|proj)-[A-Za-z0-9_-]{10,}\b")),
    ("Tailscale domain", re.compile(r"\b[a-z0-9-]+\.tail[0-9a-f]+\.ts\.net\b", re.IGNORECASE)),
    ("private RFC1918 IP", re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    ("local user home path", re.compile(r"(?:/Users/|/home/)[A-Za-z0-9._-]+/")),
]

EMAIL_RE = re.compile(r"[\w.\-]+@[\w.\-]+\.[A-Za-z]{2,}")
REF_PATH_RE = re.compile(
    r"`((?:publish_snapshot\.py|README\.md|AGENTS\.md|Dockerfile|Caddyfile|\.dockerignore|index\.html"
    r"|(?:scripts|tests|docs|\.github)/[A-Za-z0-9_./-]+))`"
)

ALLOWED_IMPORTS_BY_AREA: dict[str, set[str]] = {
    "root": set(),
    "scripts": {"publish_snapshot", "scripts"},
    "tests": {"publish_snapshot", "scripts", "tests"},
}


def _file_area(rel_path: Path) -> str:
    parts = rel_path.parts
    if len(parts) == 1:
        return "root"
    return parts[0]


def _iter_active_python_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(repo_root.rglob("*.py")):
        rel = path.relative_to(repo_root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        files.append(path)
    return files


def _iter_active_text_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(repo_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.suffix in TEXT_SUFFIXES or path.name in TEXT_FILENAMES:
            files.append(path)
    return files


def _collect_referenced_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", node.value):
                names.add(tok)
    return names


def check_python_source(source: str, rel_path: str, area: str) -> list[str]:
    errors: list[str] = []
    lines = source.splitlines()
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        return [f"{rel_path}:{exc.lineno}: syntax error: {exc.msg}"]

    allowed_local = ALLOWED_IMPORTS_BY_AREA.get(area, set())
    stdlib = sys.stdlib_module_names
    imported_bindings: list[tuple[str, int]] = []
    private_defs: list[tuple[str, int]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in stdlib and top not in allowed_local:
                    errors.append(
                        f"{rel_path}:{node.lineno}: disallowed import {alias.name!r} in area {area!r}"
                    )
                bound = alias.asname or top
                imported_bindings.append((bound, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".")[0] if mod else ""
            if node.level == 0 and top and top != "__future__" and top not in stdlib and top not in allowed_local:
                errors.append(
                    f"{rel_path}:{node.lineno}: disallowed from-import {mod!r} in area {area!r}"
                )
            for alias in node.names:
                if alias.name == "*":
                    errors.append(f"{rel_path}:{node.lineno}: wildcard import is disallowed")
                elif top != "__future__":
                    bound = alias.asname or alias.name
                    imported_bindings.append((bound, node.lineno))
        elif isinstance(node, ast.ExceptHandler):
            line = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
            if node.type is None:
                errors.append(f"{rel_path}:{node.lineno}: bare 'except:' is disallowed")
            elif (
                isinstance(node.type, ast.Name)
                and node.type.id == "Exception"
                and "noqa: broad-except" not in line
            ):
                errors.append(
                    f"{rel_path}:{node.lineno}: broad 'except Exception' requires narrowing or '# noqa: broad-except'"
                )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in DISALLOWED_CALLS:
                errors.append(f"{rel_path}:{node.lineno}: disallowed dynamic call {node.func.id}()")
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    errors.append(f"{rel_path}:{node.lineno}: shell=True is disallowed")

    for top_node in tree.body:
        if isinstance(top_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if top_node.name.startswith("_") and not top_node.name.startswith("__"):
                private_defs.append((top_node.name, top_node.lineno))

    referenced = _collect_referenced_names(tree)
    for bound, lineno in imported_bindings:
        if bound not in referenced:
            errors.append(f"{rel_path}:{lineno}: unused import {bound!r}")
    for fn_name, lineno in private_defs:
        if fn_name not in referenced:
            errors.append(f"{rel_path}:{lineno}: unused private helper {fn_name!r}")

    return errors


def check_public_hygiene(text: str, rel_path: str) -> list[str]:
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        # Allow publish_snapshot.py's own regex definition matching local paths.
        if rel_path == "publish_snapshot.py" and ("AUDIT_RULES" in line or "file path" in line):
            continue
        # Allow static_check.py's own regex definitions.
        if rel_path == "scripts/static_check.py" and "re.compile(" in line:
            continue
        for label, rx in SECRET_PATTERNS:
            if rx.search(line):
                errors.append(f"{rel_path}:{lineno}: public-repo hygiene violation ({label})")
        if not rel_path.endswith(".html") and rel_path != "publish_snapshot.py":
            if EMAIL_RE.search(line):
                errors.append(f"{rel_path}:{lineno}: email address found in public repo file")
    return errors


class _SnapshotParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: set[str] = set()
        self.script_count = 0
        self.card_count = 0
        self.hrefs: list[str] = []
        self._in_h2 = False
        self._h2_buf: list[str] = []
        self.h2_texts: list[str] = []
        self._in_header = False
        self._header_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag)
        attr_map = dict(attrs)
        if tag == "script":
            self.script_count += 1
        elif tag == "article" and attr_map.get("class") == "card":
            self.card_count += 1
        elif tag == "a" and attr_map.get("href") is not None:
            self.hrefs.append(attr_map["href"] or "")
        elif tag == "h2":
            self._in_h2 = True
            self._h2_buf = []
        elif tag == "header":
            self._in_header = True
            self._header_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "h2" and self._in_h2:
            self._in_h2 = False
            self.h2_texts.append("".join(self._h2_buf))
        elif tag == "header" and self._in_header:
            self._in_header = False

    def handle_data(self, data: str) -> None:
        if self._in_h2:
            self._h2_buf.append(data)
        if self._in_header:
            self._header_buf.append(data)

    @property
    def header_text(self) -> str:
        return " ".join(self._header_buf)


def check_html_snapshot(html_text: str, rel_path: str) -> list[str]:
    errors: list[str] = []
    for violation in publish_snapshot.find_audit_violations(html_text):
        errors.append(f"{rel_path}: {violation}")

    parser = _SnapshotParser()
    parser.feed(html_text)
    parser.close()

    for required_tag in ("title", "header", "main", "footer"):
        if required_tag not in parser.tags:
            errors.append(f"{rel_path}: missing required <{required_tag}> element")
    if parser.script_count > 0:
        errors.append(f"{rel_path}: unexpected <script> tag found ({parser.script_count})")
    for href in parser.hrefs:
        if not href.startswith(("http://", "https://")):
            errors.append(f"{rel_path}: non-http(s) link href {href!r}")
        if "?" in href:
            errors.append(f"{rel_path}: query string survived in link href {href!r}")

    total_match = re.search(r"(\d+)\s+properties total", parser.header_text)
    if not total_match:
        errors.append(f"{rel_path}: header missing '<N> properties total' summary")
    else:
        header_total = int(total_match.group(1))
        if header_total != parser.card_count:
            errors.append(
                f"{rel_path}: header total ({header_total}) != rendered cards ({parser.card_count})"
            )
        section_counts = [
            int(m.group(1))
            for text in parser.h2_texts
            if (m := re.search(r"\((\d+)\)$", text.strip()))
        ]
        if sum(section_counts) != parser.card_count:
            errors.append(
                f"{rel_path}: sum of section counts ({sum(section_counts)}) != rendered cards ({parser.card_count})"
            )
    return errors


def check_deploy_boundary(repo_root: Path) -> list[str]:
    errors: list[str] = []
    dockerignore = repo_root / ".dockerignore"
    dockerfile = repo_root / "Dockerfile"
    caddyfile = repo_root / "Caddyfile"

    if not dockerignore.exists():
        errors.append(".dockerignore is missing")
    else:
        di_lines = [ln.strip() for ln in dockerignore.read_text().splitlines() if ln.strip() and not ln.strip().startswith("#")]
        expected_di = ["*", "!Dockerfile", "!Caddyfile", "!index.html"]
        if di_lines != expected_di:
            errors.append(f".dockerignore must strictly allowlist {expected_di}, got {di_lines}")

    if not dockerfile.exists():
        errors.append("Dockerfile is missing")
    else:
        df_text = dockerfile.read_text()
        if not re.search(r"^FROM\s+caddy:[^\s]+@sha256:[0-9a-f]{64}$", df_text, re.MULTILINE):
            errors.append("Dockerfile must pin Caddy image by @sha256 digest")
        if "caddy validate" not in df_text:
            errors.append("Dockerfile must validate Caddyfile during build")
        copies = re.findall(r"^COPY\s+(\S+)\s+(\S+)$", df_text, re.MULTILINE)
        if copies != [("Caddyfile", "/etc/caddy/Caddyfile"), ("index.html", "/srv/index.html")]:
            errors.append(f"Dockerfile COPY boundary changed unexpectedly: {copies}")

    if not caddyfile.exists():
        errors.append("Caddyfile is missing")
    else:
        cf_text = caddyfile.read_text()
        for token in ("admin off", "auto_https off", "root * /srv"):
            if token not in cf_text:
                errors.append(f"Caddyfile missing required directive {token!r}")

    return errors


def check_docs_contracts(repo_root: Path) -> list[str]:
    errors: list[str] = []
    agents_md = repo_root / "AGENTS.md"
    audit_md = repo_root / "docs" / "poteto-audit.md"
    readme_md = repo_root / "README.md"

    if not agents_md.exists():
        errors.append("AGENTS.md is missing")
    else:
        agents_text = agents_md.read_text()
        lines = agents_text.splitlines()
        if not lines:
            errors.append("AGENTS.md is empty")
        elif len(lines) > 120:
            errors.append(f"AGENTS.md exceeds 120-line conciseness budget ({len(lines)} lines)")
        if "scripts/check.py" not in agents_text:
            errors.append("AGENTS.md must reference the verification command 'scripts/check.py'")

    if not audit_md.exists():
        errors.append("docs/poteto-audit.md is missing")
    else:
        audit_text = audit_md.read_text()
        for sec in range(1, 8):
            if not re.search(rf"\b{sec}\.\s+", audit_text):
                errors.append(f"docs/poteto-audit.md missing section {sec}")

    for doc in (agents_md, readme_md, audit_md):
        if not doc.exists():
            continue
        rel_doc = str(doc.relative_to(repo_root))
        for match in REF_PATH_RE.finditer(doc.read_text()):
            target = match.group(1)
            if not (repo_root / target).exists():
                errors.append(f"{rel_doc}: references non-existent repo path `{target}`")

    return errors


def check_unused_exports(repo_root: Path) -> list[str]:
    """Ensure every non-entrypoint public function/class in active code is referenced."""
    py_files = _iter_active_python_files(repo_root)
    parsed: list[tuple[Path, ast.Module, set[str]]] = []
    for path in py_files:
        rel = path.relative_to(repo_root)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
        parsed.append((rel, tree, _collect_referenced_names(tree)))

    all_refs: set[str] = set()
    for _, _, refs in parsed:
        all_refs.update(refs)

    errors: list[str] = []
    for rel, tree, _ in parsed:
        if _file_area(rel) == "tests":
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name.startswith("_") or node.name == "main":
                    continue
                if node.name not in all_refs:
                    errors.append(f"{rel}:{node.lineno}: unused public export {node.name!r}")
    return errors


def run_all_checks(repo_root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []

    for py_file in _iter_active_python_files(repo_root):
        rel = py_file.relative_to(repo_root)
        errors.extend(check_python_source(py_file.read_text(encoding="utf-8"), str(rel), _file_area(rel)))

    if not errors:
        errors.extend(check_unused_exports(repo_root))

    for txt_file in _iter_active_text_files(repo_root):
        rel = str(txt_file.relative_to(repo_root))
        errors.extend(check_public_hygiene(txt_file.read_text(encoding="utf-8"), rel))

    index_html = repo_root / "index.html"
    if index_html.exists():
        errors.extend(check_html_snapshot(index_html.read_text(encoding="utf-8"), "index.html"))
    else:
        errors.append("index.html is missing")

    snapshots_dir = repo_root / "snapshots"
    if snapshots_dir.is_dir():
        for snap in sorted(snapshots_dir.glob("*.html")):
            rel = str(snap.relative_to(repo_root))
            errors.extend(check_html_snapshot(snap.read_text(encoding="utf-8"), rel))

    errors.extend(check_deploy_boundary(repo_root))
    errors.extend(check_docs_contracts(repo_root))
    return errors


def main() -> int:
    errors = run_all_checks(REPO_ROOT)
    if errors:
        print(f"STATIC CHECK FAILED ({len(errors)} issue(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print("static_check: PASS (AST lint, import boundaries, hygiene, HTML audit, deploy & doc contracts)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

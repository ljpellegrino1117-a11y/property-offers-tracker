# Software Engineering Audit (7-Section Review)

Audit of the `property-offers-tracker` public snapshot repository across all seven
engineering pillars, ranked by risk and payoff.

## Risk & Payoff Ranking

| Priority | Section | Key Gap Identified | Payoff | Status |
| --- | --- | --- | --- | --- |
| P0 | 3. Testing | Zero automated tests for sanitization, audit regexes, date/money formatting, or CLI safety | High — prevents silent PII leaks and date/render regressions | Implemented |
| P0 | 6. Feedback loop | No single local verification command and no GitHub Actions CI gate | High — catches regressions on every PR and push to `main` | Implemented |
| P1 | 2. Static analysis | No AST lint, import-boundary check, unused-code check, or public-repo secret/PII scan | High — enforces stdlib-only hygiene and prevents accidental leaks | Implemented |
| P1 | 5. Runtime | No boundary assertions on export/board schemas, URL schemes, money finiteness, or atomic writes | High — fails fast on corrupt exports before touching `index.html` | Implemented |
| P2 | 1. Codebase shape | Missing `.gitignore`; inline `__import__`/`import os` and unguarded temp-file cleanup in `publish_snapshot.py`; non-injectable clock in `render()` | Medium — enables deterministic testing and clean diffs | Implemented |
| P2 | 7. Agent judgment | No concise `AGENTS.md` or automated contract check guarding deploy/doc invariants | Medium — codifies privacy and deploy judgment rules | Implemented |
| P3 | 4. Formal methods | Stateless static HTML generator with no concurrency or distributed state machine | Low — TLA+/Z3 overkill; replaced by executable invariants + property tests | Skipped (lightweight invariants applied) |

## Section-by-Section Summary

### 1. Codebase shape
- Added `.gitignore` to keep bytecode and temporary push payloads out of git.
- Cleaned up top-level imports (`base64`, `os`, `math`, `tempfile`), narrowed exception handling, and added `try/finally` temp-file cleanup in `publish_snapshot.py` without changing deploy targets.
- Added optional `generated_at` parameter to `render()` for deterministic snapshot testing while preserving default CLI behavior.
- Isolated legacy archive files under `agent-hub/` via import-boundary enforcement rather than deleting historical records.

### 2. Static analysis
- Added `scripts/static_check.py` (Python stdlib only) checking:
  - AST lint (syntax, bare/broad `except`, disallowed dynamic `eval`/`exec`/`__import__`, `shell=True`, wildcard imports).
  - Strict import boundaries (`publish_snapshot.py` stdlib-only; `scripts/` and `tests/` never import external packages or legacy archives).
  - Unused imports and unused private helpers.
  - Public-repo secret/PII hygiene across active repo files plus full audit and HTML structure checks on `index.html` and `snapshots/`.

### 3. Testing
- Added fast, hermetic stdlib `unittest` suite under `tests/`:
  - Unit and contract tests (`tests/test_unit_and_contracts.py`) covering `money`, `clean_url`, `fmt_date` (including date-only timezone regression), `esc`, `sanitize`, `find_audit_violations`, `audit`, `validate_export`, and `validate_board`.
  - Deterministic seeded property-based tests (`tests/test_properties.py`) covering money formatting, calendar date preservation, whitelist leakage freedom, and rendered card/deadline conservation invariants.
  - Golden HTML fixture test and subprocess end-to-end CLI tests (`tests/test_e2e_and_golden.py`) using 100% synthetic data, plus verification of checked-in HTML snapshots.
  - Self-tests for the static analyzer and hygiene scanner (`tests/test_static_check.py`).

### 4. Formal methods
- **Skipped (TLA+, Alloy, Z3):** `publish_snapshot.py` is a single-process, stateless static HTML generator with no concurrent state transitions, locks, or transactional ledger math. Formal model checking would add high maintenance cost with negligible risk reduction.
- **Applied lightweight alternative:** Formalized key structural invariants (strict whitelist key sets, property-count conservation across status buckets, open-deadline partition & sort order, finite money inputs) as runtime assertions plus deterministic property tests.

### 5. Runtime
- Added `validate_export()` and `validate_board()` boundary checks in `publish_snapshot.py`.
- Guarded `money()` against `bool`, non-numeric, and non-finite (`NaN`/`inf`) values without altering valid numeric formatting.
- Enforced `http://` / `https://` scheme and query-stripping invariants on `listingUrl` to prevent unsafe `href` injection.
- Made `index.html` writes atomic (`_write_atomic`) and strictly post-audit so failed runs never corrupt the checked-in snapshot.

### 6. Feedback loop
- Added single fast local gate `scripts/check.py` running static checks and the full test suite in ~1 second with zero external dependencies.
- Added `.github/workflows/ci.yml` running `python3 scripts/check.py` on pushes to `main` and all pull requests with least-privilege `contents: read` permissions.

### 7. Agent judgment
- Added concise, public-safe `AGENTS.md` focused strictly on judgment boundaries automated tools cannot infer (privacy discipline, money formatting stability, deploy surface protection, stdlib-only rule).
- Automated contract checks in `scripts/static_check.py` verify `AGENTS.md` conciseness, `docs/poteto-audit.md` completeness, valid repo path references in docs, and strict `.dockerignore`/`Dockerfile`/`Caddyfile` serving boundaries.

## Intentionally Skipped Items
- **Formal verification (TLA+/Z3):** Not justified for a stateless ~400-line static HTML generator.
- **Mutation testing:** Skipped in this first pass because the repo had zero prior test suite; revisit only if the generator grows complex branching logic.
- **Third-party linters (`ruff`, `mypy`, `pytest`):** Skipped to keep the repo zero-dependency and instantly runnable on stock Python 3.9+ locally and in CI.

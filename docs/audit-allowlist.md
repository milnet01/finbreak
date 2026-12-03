# finbreak — Audit allowlist

> **Status:** Empty until first confirmed false positive.
> **Bar for entry:** high — every entry requires written
> reasoning. Future audits re-verify the suppression is still
> warranted.
> **Scope:** project-specific. Each project develops its own
> list. There is no global allowlist.

This file is the **closed-loop memory** for `check-code` and
`review-code` false positives. Without it, the same false
positive gets surfaced and dismissed every audit run, burning
tokens and tempting "skip without thinking" reflexes.

> **Naming note — the same rule has now been applied to three
> renames.** The review skill went `/indie-review` →
> `/code-quality-review` (2026-08-05) → `review-code` (2026-08-18),
> and the static-analysis skill went `/audit` → `check-code`
> (2026-08-15). None of the old names exists any more.
>
> **The rule, settled 2026-08-05 and unchanged since:** prose in this
> file says the CURRENT name, so a session running today's skill finds
> the memory it is looking for. **Existing entries keep their original
> source tokens** — `indie-review:R-N`, `code-quality-review:R-N` —
> because those are recorded provenance for a finding that really was
> raised by the skill under that name, and rewriting history to match
> a rename would make the record less true, not more.
>
> So the token set here is deliberately mixed, and a future session
> must not "tidy" it. **Write new entries with `review-code:R-N`.**

`check-code` and `review-code` read this file **before**
triaging findings, so already-confirmed false positives are
discarded without re-evaluating; `close-findings` is what adds
to it.


## How entries are added

When `check-code` or `review-code` produces a finding F that
triage classifies as a tool false positive (verified, not just
dismissed), Claude **must**:

1. Add an entry to this file with the rule, location,
   reasoning, date, and confirming phase.
2. Apply a tool-level suppression where the toolchain supports
   it — `# noqa: <RULE>` for ruff, `// NOLINT(<rule>)` for
   clang-tidy, `eslint-disable-next-line <rule>` for ESLint,
   `# pylint: disable=<rule>` for pylint, etc. — and cite this
   allowlist entry by number in the suppression comment.
3. Log the false positive inline in the active phase's
   `docs/journal/<ID>.md`.

If a tool-level suppression isn't possible (e.g. semantic
`review-code` finding with no rule ID), the allowlist entry
alone is enough — triage subagents read it before flagging.


## How entries are revoked

If a previously-allowlisted finding turns out to be a real
issue (e.g. the surrounding code shape changed and the
suppression is now hiding a genuine bug):

1. Update the entry's `Status:` to `revoked YYYY-MM-DD` with
   reasoning.
2. Remove the tool-level suppression in code.
3. Fold the finding into the next fix-pass like any actionable
   issue.

Do not delete revoked entries — the history is the value.


## Format

```markdown
## allowlist-NNN — <rule>:<location> short summary

- **Status:** active | revoked YYYY-MM-DD (<reason>)
- **Tool / rule:** e.g. cppcheck:nullPointer, ruff:B902,
  review-code:R-7
- **Location:** file:line, or finding signature for
  non-line-bound findings
- **Why this is a false positive:** one paragraph. Be specific.
  Future audits may re-verify.
- **Suppression applied:** none | inline (cite suppression
  syntax used)
- **Logged:** YYYY-MM-DD
- **Confirmed by phase:** P##/FP##/etc.
```


## Entries

## allowlist-001 — semgrep:dynamic-urllib-use-detected in the sole allowlisted network module

- **Status:** active
- **Tool / rule:**
  semgrep:python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
- **Location:** `src/finbreak/services/update_fetch.py` — the two
  `urllib.request.urlopen(...)` calls (`fetch_latest_release` and `download`).
- **Why this is a false positive:** the rule warns that a `urllib` call may use
  an attacker-controlled (dynamic) URL. `update_fetch.py` is the **one** module
  the FIBR-0054 design *deliberately* allows to import `urllib` (INV-12 / D9 /
  D12) — the entire network surface of the app. The two URLs are not arbitrary:
  the API URL is built from a hard-coded owner/repo template
  (`_API_URL_TEMPLATE.format(...)`), the download URLs come from the GitHub
  Releases JSON, and **every** call is gated by `_require_https()` (https-only),
  a byte cap + socket timeout (INV-10), and — for the downloaded AppImage — an
  Ed25519 signature verified over the exact bytes against the committed public
  key *before anything is installed* (INV-4). The SSRF concern the rule models is
  structurally answered by the design, not by luck. The companion bandit B310 on
  the same lines is already suppressed for the same reason (`# nosec B310`).
- **Suppression applied:** inline —
  `# nosemgrep: dynamic-urllib-use-detected` appended on both `urlopen` lines
  (alongside the existing `# nosec B310`).
- **Logged:** 2026-07-14
- **Confirmed by phase:** FIBR-0054 (close)


## allowlist-002 — debt-sweep:missing_inv_test fires on this project's hyphen-less test-tag convention

- **Status:** active
- **Tool / rule:** `debt_sweep_scan` (Ants MCP) —
  `test_coverage` / `missing_inv_test`
- **Location:** class-level — 65 of 67 findings across
  `tests/features/*/spec.md` (every feature dir).
- **Why this is a false positive:** the detector greps the literal
  hyphenated token `INV-N` in `test_*.py` **in the same directory**.
  This project tags invariants four other ways, all of which that grep
  misses: (1) inside the test function name with the hyphen dropped —
  `test_INV8a_...`, `test_INV2c_...`, which is the *dominant*
  convention; (2) in section-banner comments — `# Bounds (INV-14)`;
  (3) with sub-letters in inline comments — `# INV-12(a)`; (4) by
  ticket id, where the invariant's title names it —
  `test_FIBR0151_...`. Separately, several specs deliberately
  **relocate** an invariant to a sibling suite and say so in prose
  (`reporting` INV-2 → the settings suite; `statements` INV-13/13a →
  the migration suites; `settings` INV-10 / `theme` INV-13 /
  `transfers` INV-11 / `category_library` INV-11 / `categorisation`
  INV-16 → the shared source-scans). And `db_performance` "INV-5" is
  not a declaration at all — that spec's table is INV-1..4; the string
  is a cross-reference to *FIBR-0005* INV-5 inside INV-3's prose.
  Two independent verification lanes classified all 67 findings: 65
  covered-or-by-design, **2 genuine gaps** (`dialog_lifecycle` INV-4,
  `recurring` INV-2), both closed with real tests in this sweep.
- **Suppression applied:** none available (the detector is
  server-side and has no inline-suppression syntax). Recorded here so
  the next sweep discards the class without re-litigating it. If the
  Ants MCP detector later normalises `INV<N><letter>` in identifiers
  and honours the specs' "covered in X" prose (reported upstream),
  revoke this entry and re-run clean.
- **Logged:** 2026-07-26
- **Confirmed by phase:** DS01 (debt sweep)


## allowlist-003 — ROADMAP bullet headlines record the work as *proposed*, not as *delivered*

- **Status:** active
- **Tool / rule:** `debt-sweep:doc_drift` (and any reviewer reading
  ROADMAP headlines in isolation)
- **Location:** finding signature — a ✅ bullet whose **headline**
  names a symbol that does not exist. Seen at `ROADMAP.md:2011`
  (FIBR-0069, `_signed_balance_from_tokens`) and `ROADMAP.md:2006`
  (FIBR-0068, `_set_combo` "promoted to a shared UI util").
- **Why this is a false positive:** in this project's ants-v1 roadmap
  format the headline records the work **as originally proposed**; the
  `Resolved:` body records what actually shipped, including any
  deviation. In both cited cases the body documents the deviation
  explicitly and correctly. FIBR-0069's body: *"Named `_signed_balance`
  (a single token) rather than the tentative
  `_signed_balance_from_tokens`, since every site passes one token"* —
  and `src/finbreak/importers/standard_bank.py:191` defines
  `_signed_balance`. FIBR-0068's body: *"IMPORTANT distinction
  surfaced, not forced: kept DISTINCT from
  `ImportWizardWidget._set_combo`, which is UNGUARDED by design …
  Merging them would have been a silent behavior change"* — and
  `src/finbreak/ui/_widgets.py:6-9` repeats that rationale in the
  module docstring, with `select_combo_data` at `:27`. Rewriting the
  headlines to match the delivered names would **destroy** the
  proposed-vs-delivered contrast that makes each deviation legible.
  Rule for future sweeps: judge a shipped bullet's accuracy against
  its body, not its headline.
- **Suppression applied:** none — documentary convention, no rule id.
- **Logged:** 2026-07-26
- **Confirmed by phase:** DS01 (debt sweep)


## allowlist-004 — coding.md § 5.2: the FIBR-0219 ambiguity message is untranslated

- **Status:** revoked 2026-11-18 — FIBR-0425 marks these strings for the
  catalog and the screen translates them, so the finding no longer fires.
- **Tool / rule:** `coding.md § 5.2` (every user-facing string in `ui/` goes
  through `tr()` / `QCoreApplication.translate`) — fires for `check-code` and
  `review-code` alike, no tool rule id.
- **Location:** `src/finbreak/ui/_amount.py`, `_ambiguous()` — the
  `"amount is ambiguous: … (grouped) … (decimal) — retype it using the format
  the app displays"` string, plus the `"amount is not a valid number"` reraise in
  `parse_amount_input`.
- **Why this is a false positive:** it is a **parser** rejection message, not UI
  chrome, and it joins an existing family that is untranslated by established
  convention: every `parse_transaction` rejection (`"amount is not a valid
  number"`, `"amount must be non-zero"`, `"amount is too large to store"`,
  `"description must not be empty"`) is plain English today, and
  `ManualEntryDialog._on_add` renders whichever one it catches **verbatim** via
  `self._error.setText(str(exc))`. Translating this one string alone would give
  the same error label a mixed-language voice depending on which rejection fired.
  The deviation is that the precedent is a *services*-layer one while this
  message is authored in `ui/`, which is what § 5.2 governs — recorded here
  knowingly rather than discovered mid-audit. Scoped to these strings only; the
  standard is **not** amended, and translating the parser layer app-wide remains
  a separate item. Full reasoning: `docs/specs/FIBR-0219.md` § 9 decision 3.
- **Suppression applied:** none — no rule id to suppress; this entry is the
  record.
- **Logged:** 2026-08-05
- **Confirmed by phase:** FIBR-0219 (implementation)


## allowlist-005 — cppcheck is auto-detected on this Python project and reports every file as a syntax error

- **Status:** active
- **Tool / rule:** `cppcheck:syntaxError` (via `audit_run`'s auto-detection)
- **Location:** class-level — **every** `.py` file cppcheck is handed. Seen as 6
  findings at SARIF level `error` (rendered `severity: CRITICAL`) over
  `models.py`, `text.py`, `services/month_summary.py`, `ui/home.py`,
  `ui/main_window.py`, `ui/month_summary.py`.
- **Why this is a false positive:** cppcheck is a **C/C++** static analyser and
  finbreak is pure Python. `audit_run`'s tool auto-detection hands it whatever
  paths the sweep is scoped to, and its C++ frontend then fails to tokenise
  Python — every finding is the identical `No pair for character ("). Can't
  process file. File is either invalid or unicode, which is currently not
  supported.` at line 1. The message is a **parser** failure, not an analysis
  result: cppcheck examined nothing, so the finding carries no information about
  the file at all. It also surfaces in `parse_failures[]` / `parse_failures_detail[]`
  on the same envelope, which is the honest signal — the SARIF `error` rows are
  the same event double-counted at CRITICAL severity. Note the shape: **zero
  findings plus zero confidence looks identical to a clean pass**, which is why
  this is recorded rather than ignored.
- **Suppression applied:** none inline (there is no Python-side syntax to
  suppress a C++ analyser). The durable fix is to pass an explicit `tools:` list
  to `audit_run` on this project — cppcheck and clazy should never be in it.
  Recorded here so a sweep that forgets discards the class without re-litigating
  six CRITICALs.
- **Logged:** 2026-08-06
- **Confirmed by phase:** FIBR-0231 (close)


## allowlist-006 — coding.md § 5.2: joining two whole `tr()` sentences, where merging them is impossible or worse

- **Status:** active
- **Tool / rule:** `coding.md § 5.2` ("Don't build display strings with `+` or
  bare f-strings") — fires for `review-code`, no tool rule id. Raised by the
  2026-08-31 sweep as "display strings assembled with `+` — several sites".
- **Location:** `ui/transfers.py` `_confirmed_status`; `ui/categories.py`
  `_on_delete`; `ui/forecast.py` `_source_clause` and `_provenance_text`.
- **Why this is a false positive:** § 5.2's hazard is a translator unable to
  **reorder** the parts of one message. These sites join whole sentences, for two
  reasons that make merging impossible or worse.

  **Qt's numerus takes one count per message.** `tr(source, disambiguation, n)`
  has a single `n`, so a sentence carrying two counts cannot be one call.
  `_confirmed_status`, `_on_delete` and `_source_clause` each pair a `%n` string
  with another count or clause; merging would cost the plural forms.

  **`_provenance_text` composes conditionally.** Its opening sentence has two
  variants and each exclusion sentence is independently present or absent, so a
  merged message would need a variant per combination.

  Scoped to sentence-level joins of complete `tr()` messages, and to nothing else.
  Two other shapes are real § 5.2 defects and were fixed rather than allowlisted:
  a **fragment** appended to a sentence (`import_batch.py`
  `_with_unreadable_rows`), and a `tr()` **word interpolated into an f-string**
  beside a value, which leaves the translator unable to move the label
  (`home.py` `_render_net`, `import_batch.py` `self_index_label`). Searching for
  `tr(...) +` alone does not find the second shape.
- **Suppression applied:** none — no rule id to suppress; this entry is the
  record.
- **Logged:** 2026-09-06
- **Confirmed by phase:** FIBR-0328 (audit tail)


## allowlist-007 — ruff:S101 assert in the test suite

- **Status:** active
- **Tool / rule:** ruff:S101 (run only with `--isolated --select S`; the project selects no S rules)
- **Location:** every `assert` under `tests/` (about 5,900 hits) and `scripts/`
- **Why this is a false positive:** pytest asserts are how this suite checks outcomes, and the rule exists for production code run with `python -O`. The project's ruff config selects no S rules; the hit appears only in check-code's supplementary `--isolated --select E,F,B,S` pass. One class, not a per-site judgement.
- **Suppression applied:** none
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## allowlist-008 — ruff:S608 on SQL built from placeholders, fixed fragments or sqlite_master names

- **Status:** active
- **Tool / rule:** ruff:S608
- **Location:** `src/finbreak/migrations.py` (the v16 step), `repositories/recurring.py`, `repositories/transactions.py` (`_hand_off_sql`, `_split_counts_sql`, the chunked id query), `services/vault_migration.py` (the table row count)
- **Why this is a false positive:** Each interpolated piece is either a run of `?` or `:name` placeholders sized by the caller's list (every value is bound), a module constant (`_FAMILY_B_ROWS_SQL`), or a table name read from `sqlite_master`, which SQLite cannot bind and which the code double-quotes. No caller text reaches the SQL. Read 2026-12-03 at each site. A new S608 hit elsewhere is not covered by this entry.
- **Suppression applied:** inline `# nosec B608` (bandit only; ruff does not read it). FIBR-0559 tidies the markers bandit no longer needs; that does not change this verdict.
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## allowlist-009 — ruff:S310 on the update fetcher's urlopen calls

- **Status:** active
- **Tool / rule:** ruff:S310
- **Location:** `src/finbreak/services/update_fetch.py` — the `urllib.request.urlopen` calls in `_get_json` and `download`
- **Why this is a false positive:** The same sites as allowlist-001, for the same reason: every URL passes `_require_https` first, and `_HttpsOnlyRedirectHandler` re-checks every redirect hop, so no non-https scheme can be opened; the bundled certifi CA set and the Ed25519 check over the downloaded bytes stand behind it.
- **Suppression applied:** inline `# nosec B310` (bandit)
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## allowlist-010 — ruff:S103 and semgrep insecure-file-permissions on the staged AppImage

- **Status:** active
- **Tool / rule:** ruff:S103; semgrep insecure-file-permissions (p/security-audit, p/python)
- **Location:** `src/finbreak/services/update_installer.py` — `os.chmod(new_file, 0o755)` in the AppImage swap
- **Why this is a false positive:** 0o755 is the mode an AppImage needs to launch, and the file replaces a `$APPIMAGE` that was already 0o755. The comment above the call says so.
- **Suppression applied:** inline `# nosec B103` (bandit)
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## allowlist-011 — ruff:S603 on subprocess calls with a fixed argv

- **Status:** active
- **Tool / rule:** ruff:S603
- **Location:** `src/finbreak/services/update_installer.py` — the two `subprocess.Popen` relaunch waiters; `scripts/build-windows-exe.py` — `_pip` and the PyInstaller `subprocess.run`
- **Why this is a false positive:** Every call passes a list argv built by the project (a fixed `/bin/sh` or PowerShell waiter with our own paths; `sys.executable -m pip` and PyInstaller with repository paths), never `shell=True` and never user text.
- **Suppression applied:** inline `# nosec B603` on the update_installer sites; none in the script
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## allowlist-012 — semgrep insecure-file-permissions on the owner-only data folder

- **Status:** active
- **Tool / rule:** semgrep insecure-file-permissions (p/security-audit, p/python)
- **Location:** `src/finbreak/paths.py` — `os.chmod(directory, 0o700)`
- **Why this is a false positive:** 0o700 is the most restrictive useful mode for a folder: owner only. The rule matches any literal `os.chmod` mode; this call tightens permissions, which is the point of it (security-model INV-7).
- **Suppression applied:** none
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## allowlist-013 — semgrep python-logger-credential-disclosure on a password-save warning

- **Status:** active
- **Tool / rule:** semgrep python-logger-credential-disclosure
- **Location:** `src/finbreak/services/batch_import.py` — `log.warning("batch import: a remembered password was not saved (%s)", type(exc).__name__)`
- **Why this is a false positive:** The rule keys on the word "password" in the message. The only value logged is the exception's class name; neither the password nor the exception text is formatted in.
- **Suppression applied:** none
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## allowlist-014 — security rules on test code: subprocess, fixed test passwords, /tmp strings, XML parsing of our own files

- **Status:** active
- **Tool / rule:** ruff:S603, S607, S105, S106, S107, S108, S608, S311, S314; semgrep:use-defused-xml, use-defused-xml-parse, hardcoded-password-default-argument
- **Location:** `tests/` and `tests/fixtures/` (about 135 ruff hits; semgrep at tests/conftest.py, tests/features/i18n/test_catalog_placeholders.py, tests/features/batch_import/test_batch_import.py, tests/features/recovery_key/_recovery_helpers.py)
- **Why this is a false positive:** Test code runs project tools by argv, uses synthetic passwords for throwaway vaults, names fixed /tmp-style paths in assertions, and parses the repository's own tracked `.ts` translation files. None of it ships or reads untrusted input. A hit in `src/` or `scripts/` is not covered.
- **Suppression applied:** none
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## allowlist-015 — typos: domain terms and quoted text

- **Status:** active
- **Tool / rule:** typos (default dictionary)
- **Location:** tree-wide; the words: unparseable, certifi, PN, Flate/flate, SELEC, datas, Nd, parms/Parms, unparented, criticals, UPDAT, Hed, ba, empted, COLUM, caf, DELET, OT, ND, Ue, IZ, makro, VAS, invokable, ded, restor, mis, and "ambiguious" (CPython's own strptime DeprecationWarning, quoted)
- **Why this is a false positive:** Each is a PDF, library, bank-statement or test-fixture term, a deliberate substring (`"restor" in message`), or a verbatim quote of another program's text. Read 2026-12-03; an earlier prose dismissal (`.ants_review_falsepos.jsonl`) found the same. Misspellings found in the same run (verifys, copys) are filed in FIBR-0559, not covered here.
- **Suppression applied:** none
- **Logged:** 2026-12-03
- **Confirmed by phase:** full-review-2026-12-03 (close-findings; check-code.md)

## What does NOT belong here

- **Findings that are real but blocked by a missing feature.**
  Those go in `docs/known-issues.md` with the named dependency.
- **Findings that should be fixed but the user wants to
  defer.** No deferral disposition exists outside of "blocked
  by dependency" — every actionable finding becomes a fix-pass.
- **Findings the user accepts as a permanent trade-off.**
  Those become an ADR in `docs/decisions/`, not a suppression.

The bar is deliberately high. If you're tempted to allowlist
something, ask: "Have I verified, with a specific argument,
that this finding cannot be acted on?" If yes — file. If
"probably not relevant" — file as a fix-pass instead and let
the implementation prove the point.

# finbreak — Design (Phase B)

> **Status:** Approved 2026-06-30.
> **Phase:** B — Design.
> **Output:** architecture diagram, components, data flow,
> cross-cutting concerns, ADRs in `docs/decisions/`.
> **Gate:** user explicitly approves this document and the
> ADRs before Phase C starts.
> **Source of truth for:** *what is*. ADRs are *why we chose
> this*; specs are *contract for one item*.


## Architecture

A layered desktop app. The UI never touches storage directly — every
**vault-touching** flow goes through a service layer, then repositories, which hold
nearly all the SQL. This keeps each layer testable in
isolation (services tested with an in-memory repo; importers tested with sample
files). The `Svc --> Repo` arrow below is representative, not universal: the opt-in
updater (`UpdateService`, FIBR-0054) never touches the vault at all — it reads the
plaintext `window.ini` and the GitHub Releases API (its own drawn edge), so no
repository sits under it. The diagram is a sketch of the layers, not an inventory:
it draws the main services, and `src/finbreak/services/` holds the full set.

```mermaid
flowchart TB
    User([User]) --> UI

    subgraph UI["UI layer (PySide6)"]
        Unlock[Unlock / first-run setup]
        Dash[Dashboard: summary + pie/donut + trends]
        TxTable[Transaction table + filters]
        ImportWiz[Import wizard]
        Rules[Rules manager]
        Accounts[Accounts manager]
        Settings[Settings]
        Export[PDF export dialog]
    end

    UI --> Svc

    subgraph Svc["Service layer (business logic)"]
        Auth[AuthService<br/>master pw → key, lock/unlock, auto-lock]
        Import[ImportService<br/>orchestrate + dedup]
        Cat[CategorizationService<br/>rules engine]
        Transfer[TransferDetectionService<br/>suggest + confirm]
        Report[ReportingService<br/>aggregations]
        PdfOut[PdfExportService<br/>render + encrypt]
        Update[UpdateService<br/>opt-in signed update · no vault/Repo — FIBR-0054]
    end

    subgraph Importers["Importers (pluggable)"]
        Manual[Manual entry]
        Csv[CSV + mapping profile]
        Ofx[OFX]
        PdfIn[PDF + in-memory decrypt]
    end

    Import --> Importers
    Svc --> Repo
    Update -->|opt-in, https| Releases([GitHub Releases API])

    subgraph Repo["Repository layer"]
        AccRepo[Accounts]
        TxRepo[Transactions]
        CatRepo[Categories tree]
        RuleRepo[Rules]
        ProfRepo[Import profiles]
        StmtRepo[Statement periods]
        SetRepo[Settings]
    end

    Repo --> DB[(SQLCipher DB<br/>AES-256, per-OS-user)]

    Crypto[CryptoService<br/>Argon2id KDF, pikepdf] -.-> Auth
    Crypto -.-> PdfIn
    Crypto -.-> PdfOut
```


## Components

One main responsibility per box.

**UI layer (PySide6)** — presents state and captures input; holds no business
logic. Notable screens:

- **Unlock / first-run** — prompts for the master password; on first run, sets
  it and the base currency. Main responsibility: gate access to the data.
- **Dashboard** — income-vs-expenditure summary, category pie/donut, and
  month-to-month trends, for a chosen period and account (or all accounts).
- **Transaction table** — searchable, filterable list; the screen where a user
  re-categorises a transaction or confirms a transfer.
- **Import wizard** — pick file(s) → choose/define a mapping profile (CSV) →
  preview → confirm; prompts for a PDF password when needed.
- **Rules manager** — view/add/edit auto-categorisation rules.
- **Accounts manager** — add/edit accounts and their type (current, savings,
  credit card, personal loan, home loan, investment, other).
- **Category manager** — add/edit/delete categories under the two fixed types
  (Income / Expenditure); the tree is stored self-referentially to hold a
  future sub-category level (FIBR-0006).
- **Settings** — base currency, auto-lock timeout, stored PDF passwords, backup
  export, theme.
- **PDF export dialog** — tick sections (summary / charts / transactions), pick
  period, set the export password.

> **Deferred decision — charts library.** discovery.md flagged the charts
> library (QtCharts vs matplotlib vs pyqtgraph) as a "design-phase decision";
> the design phase intentionally **re-defers** it to the dashboard spec
> (FIBR-0012), where it is chosen and recorded as an ADR (must be
> dark-themeable *and* render into the PDF). The decision only bites when the
> dashboard is built, so it lives with that phase — this is a hand-off, not a
> dropped thread.

**Service layer** — the business logic; one service per concern. These are the
main concerns; `src/finbreak/services/` holds every service:

- **AuthService** — turns the master password into the DB key (via
  CryptoService), unlocks/locks the database, runs the inactivity auto-lock.
  Main responsibility: control access to decrypted data.
- **ImportService** — orchestrates an import: select importer by file type →
  normalise rows to transaction drafts → **de-duplicate** against existing →
  persist → trigger categorisation and transfer detection. Main
  responsibility: get external data in, exactly once.
- **CategorizationService** — applies the rule set to assign categories;
  records manual overrides as the highest-priority signal. Main
  responsibility: classify each transaction.
- **TransferDetectionService** — finds debit/credit pairs across the user's own
  accounts and proposes them as transfers for the user to confirm. Main
  responsibility: identify internal money movement so it can be excluded.
- **ReportingService** — aggregates transactions by category, account, and
  period into the numbers the dashboard and PDF need. Main responsibility:
  turn rows into breakdowns.
- **MonthSummaryService** — prepares one month's like-for-like windows and
  merchant families for the pure `summarise_month` detector, which returns the
  facts behind the dashboard's plain-English summary strip (FIBR-0231). A
  read-only vault-scoped service exactly like ReportingService — no layering
  change. Main responsibility: decide what a month *did*, in figures; the
  sentence itself is assembled in `ui/month_summary.py`, so the service stays
  translation-free.
- **RecurringService** — detects repeating payments and income from the vault's
  transactions and suggests them; the user confirms or dismisses each (FIBR-0142).
  Main responsibility: find recurring items and remember the user's verdicts.
- **AlertService** — composes the dashboard's spending alerts from the recurring
  items and each category's monthly figures (FIBR-0172). Main responsibility: turn
  the detectors' results into the ordered alerts the Home tab shows.
- **PdfExportService** — renders the chosen sections to PDF (Qt engine), then
  encrypts with a password (pikepdf). Main responsibility: produce the locked
  shareable report.
- **CryptoService** — Argon2id key derivation, secret handling, and pikepdf
  encrypt/decrypt. Main responsibility: own all cryptographic operations in one
  auditable place.
- **UpdateService** — the opt-in, off-by-default AppImage updater (FIBR-0054):
  reads its opt-in flag from the plaintext `window.ini`, checks the GitHub Releases
  API, verifies a downloaded release against its Ed25519 signature, and hands off
  the atomic swap + relaunch. Main responsibility: keep the app up to date without
  ever installing an unverified binary.

**Importers (pluggable)** — `ManualEntry`, `CsvImporter` (+ mapping profile),
`OfxImporter`, `PdfImporter` (decrypts in memory first). Each exposes the same
interface: `parse(source) -> ParseResult` — the transaction drafts plus any
per-row parse errors and the statement's coverage period (start/end). Adding a
new format = adding one importer; nothing else changes. (CSV is the first
implementor — see FIBR-0007.)

**Repository layer** — one repository per module in
`src/finbreak/repositories/`: accounts (which also holds the remembered PDF
passwords), transactions, categories, categorisation rules, import profiles,
statement periods, imported files, transfer pairs, recurring verdicts, alert
dismissals, reporting queries and settings. Main responsibility: persistence,
nothing else.

The services' data SQL belongs here. Three places outside it run their own,
besides the schema, vault and backup code:

- `CategoryService.delete_category` issues the `DELETE` itself, because
  `CategoryRepository.delete` commits and would end the delete's transaction
  early;
- `StatementService` reads the statement list;
- `ReportingService` counts the transactions.

**Storage** — a single SQLCipher database file in the per-OS-user data
directory (resolved via `QStandardPaths.AppDataLocation`). AES-256, whole-file
encrypted.


## Data flow

**Dominant path — import to insight:**

1. User unlocks → AuthService derives the key and opens the vault → repositories read and
   write through that one connection.
2. User runs the import wizard and picks a statement file for an account.
3. ImportService selects the importer (by extension/content); a PDF that's
   locked is decrypted in memory first (prompting for / reusing its password).
4. The importer returns normalised drafts (date, amount, description — the
   sign carried in the signed amount — plus the source row number).
5. ImportService **de-duplicates** drafts against existing transactions (match
   on account + date + amount + normalised description; the indexed hash is
   FIBR-0026) → only genuinely new rows are persisted.
6. CategorizationService auto-tags the new rows via the rule set.
7. TransferDetectionService scans for cross-account debit/credit matches and
   raises **suggestions**.
8. The UI shows new transactions and any transfer suggestions; the user
   confirms transfers and corrects categories (manual overrides win).
9. ReportingService recomputes; the Dashboard re-renders (charts, summary,
   trends).

**Export path:** user opens the export dialog → picks period + sections + a
password → PdfExportService renders via the Qt PDF engine → CryptoService/pikepdf
encrypts → a password-locked PDF is written to a user-chosen location.

**Feedback loop:** any edit (manual category, confirmed/rejected transfer, new
rule) writes through a service and a repository. No repository emits a signal: a
tab re-reads the vault when it is shown, and where something else on screen must
change at once, the widget emits a Qt signal that the main window acts on. State
changes flow one way: UI → service → repo.


## Cross-cutting concerns

### Security (the load-bearing concern — this is personal financial data)

The full threat model — assets, trust boundaries, the STRIDE-lite threat
table, and the enforceable security invariants (§ 5) — lives in the canonical
[docs/security-model.md](security-model.md). The summary below is the
architecture-level view; `security-model.md` is authoritative, and every
`implement`-Kind item must satisfy its invariants.

- **Encryption at rest.** The entire database is SQLCipher (AES-256). The file
  is meaningless without the key.
- **Key derivation.** The master password is stretched with **Argon2id**
  (memory-hard) into the DB key. The password and derived key are never
  persisted; the key lives in memory only while unlocked and is cleared on lock.
- **One kind of opt-in outbound access.** The app bundles no networking client
  and makes no outbound calls **except** an opt-in, off-by-default update flow —
  a GitHub Releases API check plus, on the user's request, the signed-asset
  download (stdlib `urllib`, confined to `services/update_fetch.py`; a downloaded
  update installs only if its Ed25519 signature verifies — FIBR-0054).
  (Dependabot/CI run in GitHub's infrastructure, not in the shipped app.)
- **Per-OS-user isolation.** Data lives in the current OS user's app-data
  directory; different logins are naturally separate, each behind its own master
  password.
- **Secrets in the vault.** Optional stored PDF passwords live *inside* the
  encrypted DB — never in plaintext, never outside the vault.
- **Input PDFs decrypted in memory only.** A locked statement is never written
  decrypted to disk.
- **Auto-lock.** After a configurable idle period the key is dropped and the UI
  returns to the unlock screen.
- **No recovery backdoor.** A forgotten master password means unrecoverable
  data (by design). Mitigation: an explicit **encrypted backup export** the user
  can store safely.

### Error handling

Errors surface to the user; nothing is silently swallowed (per coding
standards). Import parse errors are shown per-row in the wizard preview *before*
anything is written — the user sees the preview's counts, e.g. "228 new · 0
duplicate · 12 error", with the failed rows marked, and can
proceed with the good rows or fix the mapping. Storage/crypto failures raise a
clear dialog (e.g. "wrong password"). A wrong PDF password re-prompts rather
than aborting the whole import.

### Observability

A local **rotating log file** in the user data directory (no telemetry; the log
is never transmitted). Logs record operations and errors but **never** transaction
contents
or secrets. The log path is shown in Settings so a user can find it for
support.

### State management

One unlocked DB connection per session, owned by `Vault`. Views re-read it
through the services when they refresh. There is no global mutable
store beyond the DB; "current period" and "current account filter" are view-local
UI state.

### Persistence

- **Location:** `QStandardPaths.AppDataLocation` → `~/.local/share/finbreak/`
  (Linux), `%APPDATA%\finbreak\` (Windows), `~/Library/Application Support/finbreak/`
  (macOS). The name is `finbreak` everywhere — brand, repo, data
  directory, and Python package — set via `QCoreApplication.setApplicationName("finbreak")`.
- **Schema & migrations:** a `schema_version` table; migrations run on both
  vault creation and unlock, forward-only, each in a transaction.
- **Atomicity:** every import/edit is a single DB transaction — a failed import
  leaves no partial rows.
- **Tables (high-level):** `accounts`, `transactions`, `categories` (self-
  referential tree, `parent_id`), `categorization_rules`, `transfer_pairs` (records a
  confirmed or rejected transfer pair — success criterion 3, FIBR-0011), `import_profiles`, `statement_periods`
  (a statement's coverage period per import — success criterion for FIBR-0038),
  `imported_files` (the SHA-256 of each file imported into a statement, so a
  file picked again is recognised — FIBR-0088), `settings`, `schema_version`. The opt-in stored PDF passwords (asset A4 in
  security-model.md) are **not** a separate table — they live in the
  `accounts.statement_pdf_password` column (FIBR-0009), still inside the
  encrypted vault. Exact columns are fixed in each item's spec.

### Concurrency

CSV and OFX parsing and every import's dedup and commit run on the GUI thread —
personal statements parse well within a frame budget (FIBR-0007 D11). Reading a
PDF is the exception: it took many seconds on a large statement, so it runs on
a worker thread, in the single-file import (FIBR-0009 D14) and in a batch
(FIBR-0468). A worker never touches the vault; the
SQLCipher connection stays on the GUI thread. DB writes are serialised through
the repository layer.

### Internationalization (i18n) & localisation

The UI is built **translation-ready and layout-mirror-ready from the first
screen (P02)**, not retrofitted. Wrapping strings and keeping layouts
direction-agnostic while a screen is written costs almost nothing; retrofitting
i18n and right-to-left (RTL) support across a feature-complete UI is a
whole-codebase rewrite. So, as a standing convention:

- **Every user-facing string goes through Qt's translation system** —
  `tr()` / `QCoreApplication.translate()`. No display literal is hardcoded, and
  strings are never assembled by `+` / f-string concatenation (word order
  varies by language); values are substituted through placeholders after
  translation instead. The exact PySide6 idioms live in coding.md § 5.2.
  The Qt-free importers and services raise a refusal as a marked English
  template plus its values, which the screen translates (FIBR-0425).
- **Layouts are direction-agnostic so the whole UI mirrors for RTL locales.**
  Screens are arranged with Qt layout managers rather than fixed positions, so
  they flip automatically with the application's `layoutDirection`, and text
  keeps its direction-aware default instead of forced left/right alignment.
  Direction-implying icons (back / forward arrows) are the one thing Qt won't
  flip on its own, so they are mirrored explicitly (the concrete rule is in
  coding.md § 5.2). This works **only** when the UI avoids hardcoded left/right
  absolutes — hence the from-P02 discipline:
  building it this way once means only the first RTL locale added (Arabic) needs
  layout QA, and further RTL scripts (Hebrew, Urdu) are then translation-only.
- **Numbers, currency, and dates are formatted through `QLocale`**, never
  hand-rolled format strings. This is not cosmetic for a finance app: decimal
  and thousands separators and date conventions differ per locale, so figures
  read naturally in every locale while still showing each account's own
  currency.
- **Translations load at runtime** via `QTranslator` (compiled `.qm`
  catalogs), switchable at runtime from the language picker on the FIBR-0014
  Settings screen — no reinstall; selecting an RTL locale flips
  the layout direction app-wide. A switch rebuilds the main window in the new
  language, because Qt does not re-translate built widgets
  ([FIBR-0017](specs/FIBR-0017-translation-pipeline.md) § 4.4).
- **Non-display** strings — log messages, DB keys, enum values — are *not*
  translated; only what the user reads on screen.

The catalogs ship under `src/finbreak/data/i18n/`: English (base), Spanish,
Simplified Chinese, Hindi, French, and **Arabic**. The packaging step below
bundles the `.qm` files as app resources. The coding-level rules are in
[coding.md § 5.2](standards/coding.md#52-pyside6-qt-for-python); the extraction
and compile pipeline (`lupdate` → `.ts` → `lrelease` → `.qm`) is pinned in
[FIBR-0017](specs/FIBR-0017-translation-pipeline.md).

### Packaging & self-contained delivery

Every released artifact must run on a clean machine with **no prerequisites** —
no system Python, no pip, no pre-installed native libraries. PyInstaller
(Windows/macOS) and AppImage (Linux) bundle the CPython interpreter and every
dependency into the artifact. The build's real work is ensuring the **native** dependencies are
collected, not just the Python ones — the SQLCipher library, the needed Qt
plugins (platform, SQL driver, image formats), and the qpdf library behind
`pikepdf` — because a missing native lib is the classic cause of a bundle that
runs only on the build machine. The compiled `.qm` translation catalogs
(FIBR-0017) are bundled as app data resources so every locale works offline.
AppImages are built on an **old base image** so
the bundled glibc stays compatible with older target distros. The packaging
spec's exit criterion is a launch on a clean VM/container with **no Python
installed**. See ADR-0007.


## Architecture Decision Records

Non-obvious choices are recorded as ADRs in [docs/decisions/](decisions/):

- **ADR-0001** — Record architecture decisions (template).
- **ADR-0002** — PySide6 over PyQt6 (LGPL vs GPL for public distribution).
- **ADR-0003** — SQLCipher + Argon2id, local-only, per-OS-user (security model).
- **ADR-0004** — Qt-native PDF engine over WeasyPrint (cross-platform bundling).
- **ADR-0005** — Generic per-bank CSV mapping profiles over hard-coded parsers.
- **ADR-0006** — Transfer detection is suggest-then-confirm, never auto-applied.
- **ADR-0007** — Self-contained bundled releases (no runtime prerequisites).
- **ADR-0008** — QtCharts for the reporting dashboard charts (bundled, PDF-capable).

Domain terms introduced here (transfer, mapping profile, draft, vault) are
recorded in [docs/glossary.md](glossary.md).


## Sign-off

- [x] Architecture diagram drafted (mermaid renders cleanly).
- [x] Component list captures every box, with main responsibility per box.
- [x] Data flow described.
- [x] Cross-cutting concerns each have a one-paragraph treatment.
- [x] At least one ADR per non-obvious choice written.
- [x] **User has approved this document and the ADRs.** Date: 2026-06-30.

Once approved, proceed to Phase C — write the four
`docs/standards/*.md` files, populate `ROADMAP.md`, and write
specs for the first 1–3 roadmap items.

# finbreak — Glossary

Domain-specific and workflow-specific terms used in code,
docs, and commits. If a term appears in `discovery.md`,
`design.md`, or any spec and a reader six months from now
might be confused, add it here.

The starter entries below came from the retired `app-workflow`
skill, and some name its phase loop; project-specific terms get
added as they arise.

| Term | Definition |
|------|------------|
| **ADR** | Architecture Decision Record — a one-page note explaining a non-obvious design choice, the alternatives considered, and the reasoning. Lives in `docs/decisions/`. |
| **Discovery (Phase A)** | The conversational opening phase: Claude asks one question at a time about the problem, the people who'll use the result, and what "success" looks like. Output: `docs/discovery.md`. |
| **Vertical slice (P02)** | The smallest possible end-to-end feature that touches every layer (input → logic → storage → output → test). The point isn't user value; it's making integration pain surface before more code lands on top. |
| **Mermaid** | A tiny text-based diagram language. GitHub and most markdown viewers render it automatically — no separate tool to install. Used for architecture/flow diagrams in `design.md`. |
| **TDD** | Test-driven development. Write the failing test first, watch it fail for the right reason, then write the smallest code that makes it pass. If the test passes before code is written, the test isn't checking what you thought. |
| **Triage** | The process of sorting findings into three buckets: actionable (folds into a fix-pass), blocked-by-dependency (logs to `known-issues.md`), false-positive (logs to `audit-allowlist.md`). |
| **Lane** | A named subsystem owner (e.g. `build`, `ui`, `tests`, `docs`). Used in roadmap items so parallel subagents can find the right files; per `docs/standards/roadmap-format.md § 3.6.4`. |
| **Kind** | A roadmap-bullet metadata field declaring the work type (`implement`, `fix`, `refactor`, `audit-fix`, `review-fix`, `doc`, `doc-fix`, `test`, `chore`, `release`). Drives which standard governs the work; per `docs/standards/roadmap-format.md § 3.6.3`. |
| **Source** | A roadmap-bullet metadata field naming where the item came from (`audit`, `indie-review`, `debt-sweep`, `user`, `planned`); per `docs/standards/roadmap-format.md § 3.6.3`. |
| **Fix-pass (`FP##`)** | A roadmap item generated automatically after `/audit` + `/indie-review` to track findings as a single batched piece of work that runs through the full 9-step loop. |
| **Convergence checkpoint** | The fix-pass count (default 5) at which Claude pauses to ask whether to keep iterating, accept remaining findings into known-issues, or rethink design. Retired with the phase loop on 2026-09-28 (FIBR-0368). |
| **Debt-sweep (`DS##`)** | A scan for cumulative drift introduced over multiple phases, run by `/debt-sweep`. Default cadence: as part of `/release` before the version bump. |

## Project terms

Sorted alphabetically; added during Phases B–C.

| Term | Definition |
|------|------------|
| **Account** | One of the user's bank accounts, tagged with a **type**: current, savings, credit card, personal loan, home loan, investment, or other. A profile holds many accounts. |
| **AppImage** | A single-file portable Linux application format — download, mark executable, run; no install. One of finbreak's Linux delivery formats. |
| **Auto-lock** | Dropping the in-memory database key after a configurable idle period, returning the app to the unlock screen so an unattended session can't be read. |
| **Base currency** | The currency chosen at first run. Each account has its own currency (FIBR-0087), and a new one takes the base currency unless another is chosen. finbreak does not convert between currencies. |
| **Category tree** | The hierarchy that classifies transactions: Type (Income / Expenditure) → Category → Sub-category (optional). Stored self-referentially; the app offers these three levels (FIBR-0154). |
| **Coverage period** | The date range (start/end) a statement covers, captured per account at import time and stored as a **statement period** row. The reliable input for statement-gap detection. See FIBR-0007 / FIBR-0038. |
| **Dedup (de-duplication)** | Detecting that an imported row already exists (same account + date + amount + normalised description) so re-importing an overlapping statement adds no duplicates. |
| **Draft (transaction draft)** | A normalised, not-yet-saved transaction an importer produces (date, amount, description; the sign is carried in the signed amount, plus its source row number) before dedup and persistence. |
| **Expenditure** | Money flowing out to an external party (a purchase, a bill). Distinct from a **transfer**. |
| **Flatpak / Flathub** | (Retired: Flathub was dropped, FIBR-0159.) Flatpak is a sandboxed Linux app package; Flathub is the cross-distro store that distributes it, reaching distro software centres. |
| **Income** | Money flowing in from an external party (salary, sales). Distinct from a **transfer**. |
| **Mapping profile** | A saved, user-confirmed description of one bank's CSV layout (which column is date / description / amount — a single signed amount column **or** a debit/credit pair, with an optional sign-invert — plus the date format) so future imports of that layout parse automatically. See ADR-0005. |
| **Master password** | The secret the user sets at first run; stretched via Argon2id into a KEK that unwraps the master slot, which yields the data key that decrypts the database. Never stored. Forgetting it is recoverable with the recovery code (FIBR-0019); losing both is not. |
| **Recovery key / recovery code** | A second full-strength credential, shown once at vault creation and never kept by the app: 135 bits printed as 28 Crockford base32 symbols in seven groups of four. It opens the vault exactly as the master password does, by unwrapping its own slot. A used code stays valid. |
| **Data key (DEK)** | The 32 random bytes that actually encrypt the vault — SQLCipher's raw key. Minted at vault creation, never written to disk unwrapped, and unchanged for the vault's life: changing a password re-wraps it rather than re-encrypting anything. |
| **Key-encryption key (KEK)** | What Argon2id produces from a credential and that credential's salt. It decrypts one **slot**, not the vault. One per credential. |
| **Slot** | One entry in the sidecar's `slots` map: a salt, a nonce and a copy of the data key wrapped under that credential's KEK. The master slot always exists; the recovery slot is there unless the user declined or removed it. |
| **OFX** | Open Financial Exchange — a standardised statement file format many banks export, parsed generically (no mapping profile needed). |
| **Transfer** | Money moved between the user's *own* accounts (e.g. a credit-card payment). A third classification beside income and expenditure, excluded from breakdown totals. Detected as suggestions the user confirms — see ADR-0006. |
| **Vault** | Informal name for the encrypted SQLCipher database — the one place all data and any stored secrets live. |

## Conventions

- **Bold the term** in its first use in this file.
- **One-line definition.** If a term needs more, link from the
  glossary entry to an ADR or design-doc subsection.
- **Append-only.** When a term is renamed, add the new term and
  mark the old one as `(retired in vX.Y.Z, see "<new name>")`.
- **Sort alphabetically** after the workflow-vocabulary block
  above. Helps lookup.
- **Link external sources** for terms with a canonical external
  definition (RFC, W3C spec, vendor docs).

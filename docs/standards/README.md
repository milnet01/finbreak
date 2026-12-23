# Project Standards

Seven short, focused standards that govern how this project is
written, named, tested, documented, versioned, and committed. Each
standard is v1 and self-contained; cross-references between them are
explicit.

| Standard | Covers |
|----------|--------|
| [coding.md](coding.md) | Code style, language idioms, error handling, comments, in-code identifier naming, security. Governs `Kind: implement / fix / refactor / audit-fix / review-fix` work. |
| [naming.md](naming.md) | **File & directory** naming — the snake_case (imported) vs kebab-case (everything else) split, ID-named docs, ADR numbering, tool-mandated names. Governs the name of **every** file, whatever the Kind. |
| [dependencies.md](dependencies.md) | **Dependency versions** — latest-stable-by-default (features + security), the below-latest-pin exception, and the break register that tracks re-test triggers. Cross-cutting: governs every dependency, whatever the Kind. |
| [documentation.md](documentation.md) | README / CLAUDE.md / SECURITY.md structure, API contracts, screenshots, markdown style. Governs `Kind: doc / doc-fix` work. |
| [testing.md](testing.md) | TDD policy, test types, spec-first authoring, INV numbering, coverage, anti-patterns. Governs `Kind: test` work + the regression-test follow-through for `fix / audit-fix / review-fix`. |
| [commits.md](commits.md) | The `<ID>: <description>` mandate, hygiene, branching, push policy, release commits. Governs every commit. |
| [versioning.md](versioning.md) | What the version NUMBER means — the six-surface compatibility promise (vault, backup, export, update path, import profiles, launcher command), MAJOR/MINOR/PATCH, the pre-1.0 shift, and the five-condition 1.0 gate. Cross-cutting: governs `Kind: release` and the number every other Kind's change implies. Where the number is *written* is `releases.md` § 1 + `.claude/bump.json`, not here. |

Sub-spec extracted from `documentation.md` for token efficiency:

| Sub-spec | Covers |
|----------|--------|
| [roadmap-format.md](roadmap-format.md) | Detailed `ROADMAP.md` and `CHANGELOG.md` format spec — file-header marker, status / theme emojis, stable IDs (the generic `PROJ-NNNN` pattern — this project uses `FIBR-NNNN`), insertion semantics, `Kind:` / `Source:` taxonomy, current-work signaling, fold-in subsections, anti-patterns. Read when authoring either file or any tooling that consumes them. |

[spec-format-overrides.md](spec-format-overrides.md) is this project's own:
where its specs differ from the machine-global spec format.

## How they fit together

The four Kind-scoped standards plus `ROADMAP.md` form a closed loop
(`naming.md` and `dependencies.md` are cross-cutting — they govern the
name of every file and the version of every dependency produced/pulled in
by any Kind, so they sit outside this Kind→standard mapping):

1. **ROADMAP item** declares an `[ID]`, `Kind:`, and `Source:`
   (per [roadmap-format § 3](roadmap-format.md)).
2. **Implementation** follows the standard for that Kind:
   - `implement` / `fix` / `refactor` → [coding.md](coding.md)
   - `doc` / `doc-fix` → [documentation.md](documentation.md)
   - `test` → [testing.md](testing.md)
   - `chore` / `release` → [commits.md](commits.md) §5
3. **Tests** follow [testing.md](testing.md) — TDD by default.
4. **Commit** uses `<ID>: <description>` per
   [commits.md](commits.md) §1.1.
5. **CHANGELOG** entry under `[Unreleased]` cites the ID per
   [roadmap-format § 4.2](roadmap-format.md).
6. **Release** flips the ROADMAP bullet from 🚧 to ✅, moves the
   `[Unreleased]` entry to a dated section per
   [roadmap-format § 4.3](roadmap-format.md).

Every step has a single owner and a single source of truth — no
rules buried in commit messages, no conventions inferred from
existing code, no "ask the original author".

## Adopting these standards in another project

Copy the eight standard files in this folder (the seven standards
**plus** the `roadmap-format.md` sub-spec, which the closed loop
above depends on — not this `README.md` or
`spec-format-overrides.md`) verbatim into your
project's `docs/standards/`
directory. They're intentionally
project-agnostic: language-specific notes are guidance rather
than mandates, and project-specific rules (specific module
boundaries, specific build commands) live in `CLAUDE.md` at the
repo root.

Any project-specific tweaks to a standard should be added as a
new section at the bottom of the relevant file, prefixed with
`## <Project> overrides`.

## Versioning of these standards

(Not to be confused with [versioning.md](versioning.md), which governs the
*application's* version number.) Each standard carries a v1 marker in its first-line HTML
comment:

```html
<!-- ants-coding-standards: 1 -->
```

Future revisions increment the version number. Backwards-
incompatible changes (renaming a section, removing a Kind value,
adding a required field) require a major version bump. Additive
changes stay on the current version.

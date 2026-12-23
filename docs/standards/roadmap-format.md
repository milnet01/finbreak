<!-- ants-roadmap-format-spec: 1 -->
<!-- OWNED-HERE roadmap-format.md — finbreak's own standard, read instead of the global roadmap-format.md; it grew from the Ants App-Build v1 template and now shares little with the global file. Decided 2026-09-28 (FIBR-0368) -->
# ROADMAP.md & CHANGELOG.md format spec (v1)

> Detailed format spec for the two files the Ants Terminal Roadmap
> dialog parses deterministically. Extracted from
> [`documentation.md`](documentation.md) so the documentation standard
> can stay short for projects that don't use the Ants viewer.
>
> Read this file when authoring a `ROADMAP.md` bullet, a `CHANGELOG.md`
> entry, or any tooling that consumes either format. Skip otherwise.
>
> **Section numbers** start at § 3: this sub-spec was extracted from
> `documentation.md` (§ 1–2 live there) and keeps its original
> numbering so existing `documentation.md § 3 / § 4` cross-references
> stay valid.
>
> **This copy's numbering does NOT track the machine-wide
> `~/.claude/standards/roadmap-format.md`, which has since grown
> sections this one does not carry.** The divergence that bites: there
> § 3.9 is *Archive rotation* and anti-patterns are § 3.11, while here
> § 3.9 is the anti-patterns. `cut-release` cites "`roadmap-format.md`
> § 3.9" three times for rotation, so resolved against this file those
> citations land on the wrong section. **Archive rotation is not
> specified here at all** — read the machine standard for it. It is
> not academic: `ROADMAP.md` is over 7,400 lines and this project has
> no `docs/roadmap/`. **But do not attempt the hand snip:** that
> standard's § 3.12 records: "No store operation performs rotation
> today", so on a store-backed roadmap rotation is unperformable and a
> hand edit is lost at the next render (§3.0). Read the section to
> know what rotation *is*; there is nothing to run yet.
>
> **One CONTENT divergence is deliberate, and it is declared here so it
> is not "corrected" back.** The machine-wide
> `~/.claude/standards/changelog-format.md` writes the dated changelog heading with an em dash, `## [X.Y.Z] —
> YYYY-MM-DD`. This copy says **ASCII hyphen** (§4.1, §4.3), because
> that is what this project's `CHANGELOG.md`, its `.claude/bump.json`
> recipe and that recipe's `post_check` grep all use. The machine
> standard is the one that is wrong here; fixing it is its own change,
> under its own gate.

## 3. ROADMAP.md format spec

A shareable contract for `ROADMAP.md` files. Following this
sub-spec is **required** for any roadmap intended to render
correctly in the Ants Terminal Roadmap dialog or be parsed
deterministically by LLM agents.

The roadmap is the single place to track unshipped work. A
shipped bullet is **not deleted** — it stays where it is as ✅
under a block retitled `shipped (YYYY-MM-DD)` (§3.7 — that
retitle is hand-maintained only; store-backed, the ✅ alone
carries it, §3.0), and a **shipped** one is the user-facing
record of the work that moves to the CHANGELOG. A ✅ that
records work deliberately *not* built is not (§3.0).

### 3.0 Two modes: hand-maintained and store-backed

**Establish which mode a project is in before reading anything
below.** Most of this document describes a `ROADMAP.md` the
author edits; a large minority of its rules are unavailable when
the file is generated, and the difference is not a detail — it
decides whether an edit sticks or is silently thrown away.

- **Hand-maintained** — `ROADMAP.md` *is* the roadmap, edited
  directly. The author chooses each bullet's position, moves it,
  deletes it, and retitles its release heading.
  `.roadmap-counter` is the ID allocator.
- **Store-backed** — `ROADMAP.md` is *rendered* from the Ants
  roadmap DB, and `roadmap_log` is the only writer. **Every hand
  edit to the file is undone by the next render**, which
  re-emits the whole file on any write.

**This project is store-backed.** `CLAUDE.md` § Where state
lives item 2 owns the working rules; this section owns what the
format spec means by the two modes.

**Four operations the rest of this document describes are
unavailable store-backed.** Where any other section of this
document teaches one — including the § 3 preamble above — read
it as hand-maintained unless it says otherwise:

| Operation | Store-backed reality |
|---|---|
| **Positioning a bullet** by priority | `roadmap_log` appends to the end of the named section and takes no positional locator. Position is append order and carries no priority. **Nothing fully replaces it:** §3.8's severity prefix is available on any bullet but *required only inside a §3.8 findings fold-in*, so an ordinary bullet carrying none sorts after the prefixed ones, in document order (§3.5.4 step 4). Measured: zero of this project's 285 bullets carry one, so priority is currently not expressed at all. |
| **Moving or deleting a bullet** | There is no delete op and no positional locator, so either hand edit is reverted and the item comes back. Close an item you will not build by flipping it **✅ with a body note saying why** — ✅ is the only terminal status §3.3 defines, so a closed-unbuilt item joins the shipped census and that note is the only thing distinguishing it. **It is not user-facing work: never write a CHANGELOG line for it**, and never cut it out of the file. |
| **Retitling a heading** — `(target: …)` → `shipped (…)` | The heading is rendered from the store's section title and no `roadmap_log` op renames a section. Shipped-ness is carried by the bullets' ✅ alone. |
| **Allocating an ID** from `.roadmap-counter` | `roadmap_log` allocates from the store and returns the ID in its write envelope. The counter is a cache that **may** lag, and the file does not say whether it has, so counter arithmetic can name an ID that already belongs to another bullet (§3.5.1). |

**Two more run the other way, and a store-backed author needs
both to know whether they have breached.** §3.1's format marker
is **emitted by the render**, so writing it by hand achieves
nothing and omitting it breaches nothing. §3.2's explicit
`<a name>` anchors are **neither emitted nor addable** — no
`roadmap_log` op writes one — so store-backed headings are
reachable only by the viewer's generated `roadmap-toc-N` names,
and §3.2's advice to embed one for a stable cross-reference does
not apply. Measured on this project's 7,567-line render: the
marker is on line 1, and there are zero explicit anchors.

Archive rotation is a third thing this section does not cover —
it is not specified in this copy at all; see the header note
above, which records that no store operation performs it today
either.

### 3.1 File header

A conforming file declares the format version with an HTML
comment in the **first five lines**:

```markdown
<!-- ants-roadmap-format: 1 -->
# MyProject — Roadmap
```

Parsers look for the marker; if absent, they fall back to
best-effort parsing. Conforming files render with a `(format v1)`
badge in the Roadmap dialog footer.

### 3.2 Heading hierarchy

| Level | Use | Example |
|-------|-----|---------|
| `#` | File title (one per file) | `# MyProject — Roadmap` |
| `##` | Release block (post-1.0) **or** phase block (pre-1.0) | `## 0.7.0 — shell integration` / `## P01 — Bootstrap` |
| `###` | Theme group within a release/phase | `### 🎨 Features` |
| `####` | Optional subgroup | `#### Tier 1 — ship-this-week` |

The Roadmap dialog treats `##` as a top-level boundary (release
or phase), `###` as the theme filter, `####` as a fold-out.
Pre-1.0 projects use phase blocks (`## P01 — Bootstrap`) since
there's no real version to anchor to yet; phase blocks promote
naturally to release blocks once the project ships 1.0 (the work
under `P01` becomes the body of `## 1.0.0 — initial release`).

**Headings are addressable.** The viewer auto-generates anchor
names of the form `roadmap-toc-N` based on heading position. For
stable cross-references, embed an explicit anchor:

```markdown
<a name="release-0-7-0"></a>
## 0.7.0 — shell integration (target: 2026-06)
```

Explicit anchors take precedence and survive heading edits.

### 3.3 Status emojis

Every actionable bullet starts with one of four status emojis:

| Emoji | Meaning |
|-------|---------|
| ✅ | Done / shipped |
| 🚧 | In progress (being tackled now) |
| 📋 | Planned (next up) |
| 💭 | Considered (research phase; scope or feasibility uncertain) |

Plain narration bullets without a status emoji are allowed but
won't match any status filter — they render as context-only.

**A line carrying a status emoji but no `[PROJ-NNNN]` is not an
actionable bullet either.** Every status filter and every census
skips it; only emoji **plus** ID counts. This is not a
hypothetical shape — the render emits four of them in this
project's preamble as the status legend (`- 📋 Planned (next up
for this phase)` and three siblings), ahead of the first `##`,
so §3.5.4 step 2's active-block scan never reaches them.

**Status transitions** follow `💭 → 📋 → 🚧 → ✅`. A bullet can
skip 🚧 if the work is small enough to ship in one commit, but
the expectation is "💭 means we don't know yet, 📋 means it's
queued, 🚧 means I'm doing it right now, ✅ means it's shipped."

### 3.4 Theme emojis

Theme emoji prefixes the level-3 (`###`) section heading:

| Emoji | Theme |
|-------|-------|
| 🎨 | Features (user-visible capabilities) |
| ⚡ | Performance |
| 🔌 | Plugins / extensibility |
| 🖥 | Platform (ports, accessibility, OS-specific) |
| 🔒 | Security |
| 🧰 | Dev experience (tooling, tests, build, CI) |
| 📚 | Documentation (user docs, dev docs, READMEs, contracts) |
| 📦 | Packaging & distribution |
| 🐛 | Bug fixes / regressions |
| 🔍 | Audit / review findings fold-in |
| 🧹 | Cleanup / debt — dead code, stale comments, drift, deferred housekeeping |

Projects MAY introduce additional theme emojis; the viewer's
filter panel surfaces any emoji it sees in any `###` heading.

### 3.5 Bullet structure

```markdown
- 📋 [PROJ-0123] **One-line headline ending with a period.** Body
  spanning as many lines as needed; lines wrapped to roughly 70
  columns. Cite `file:line` in backticks when relevant. A
  `Lanes:` line, where present, declares which subsystems own
  the work and follows the body.
  Kind: implement.
  Lanes: SubsystemA, SubsystemB.
```

Required pieces:

- **Status emoji** — first character after `- `.
- **Stable ID** — `[PROJ-NNNN]` immediately after the emoji.
- **Bold headline ending in a period** — stands alone as a
  one-line summary; this is what the dialog filters and the LLM
  agent reads first. **It must occupy a single source line.** A
  wrapped headline renders its continuation at column 0, which
  markdown reads as a new list item, so the bullet splits and the
  parser harvests a truncated headline plus an orphan.
- **`Kind: <kind>.`** — declares the type of work. One of the
  ten values in §3.5.3. **Required on every actionable bullet,
  with no exception and no section-level default**, so the Roadmap
  viewer (and any tooling that consumes the file
  deterministically) can categorise in one pass without
  inferring from the surrounding section heading.

Optional pieces:

- **Body prose** — free-form, after the bold headline.
- **`Lanes: X, Y, Z`** — declares ownership; helps subagents
  find test files.
- **`Source: <source>`** — declares where the item came from.
  Required whenever it is not `planned`; a source-stamped
  section heading does **not** substitute for it (§3.8). See
  §3.5.3.
- **Sub-bullets** — for parametrised work (e.g. "implement for X
  / Y / Z").

**Each of `Kind:`, `Source:` and `Lanes:` starts its own body
line.** That is what the render emits, and a one-pass parser
anchors on the line start; a field trailing prose on a shared
line is harvested by a mid-line scan and missed by every other
reader, so two counts of the same file disagree.

#### 3.5.1 Stable IDs — `[PROJ-NNNN]`

The ID is a project-prefixed monotonic integer:

- **Prefix** — 2–6 ASCII characters, all caps, first character
  a letter; digits allowed after it. One per project. Pick
  something short and grep-friendly. Examples: `ANTS`, `MYPRJ`,
  `ENGINE`, `OBS`, `R5`.
- **Number** — zero-padded to 4 digits minimum (`0001`, `0042`,
  `1234`). Pad wider once a project crosses 9999.
- **Append-only** — once assigned, an ID never changes. It
  survives rewording, moving, status flips, and even being
  deleted (a deleted ID is *retired*; the next new bullet uses
  the next free number, not the deleted one). Moving and
  deleting are hand-maintained-only — see §3.0.

**Who allocates an ID depends on the mode (§3.0).**
Store-backed, `roadmap_log` allocates the next ID from the store
and returns it in the write envelope, and **that is the only
sanctioned allocator** — never read a number out of a file and
write it into a bullet by hand.

`.roadmap-counter` at the project root is a **cache of the
high-water mark, not the allocator**, and three things follow:

- **It is not checked in here.** `.gitignore` has excluded it
  since 2026-07-14 (commit `0b5c995`) on the grounds that it is
  re-derived from `ROADMAP.md` when absent, so a fresh clone has
  no counter at all and nothing is lost.
- **It can lag, and the file never says whether it has.**
  `roadmap_log op:"append"` reconciles it and says
  so in its envelope (`counter_advanced_to`); `op:"append_batch"`
  allocates the same way and does not reconcile it at all. Measured 2026-08-19: the
  file read `288` while `FIBR-0291` was already on the roadmap.
- **So counter arithmetic is not a way to allocate an ID.** A
  session that reads the counter and adds one **may** name an ID
  that already belongs to another bullet — and the damage is
  permanent, because IDs are append-only and a pushed commit
  cannot be rewritten. Finding the counter level proves nothing:
  it says an `append` reconciled it, not that an `append_batch`
  will not un-level it before you write.

Hand-maintained, the counter *is* the high-water mark and the
recipe below is the allocator. Store-backed it allocates a
collision, so check the mode (§3.0) before reaching for it:

```bash
# Hand-maintained mode only (§3.0).
# Store-backed — this project — use roadmap_log.
echo $(($(cat .roadmap-counter) + 1)) > .roadmap-counter
printf "PROJ-%04d\n" $(cat .roadmap-counter)
```

#### 3.5.2 Insertion order vs numbering

This is the rule that everything else hangs on:

> **Execution order is positional. Numbering is identity.**

Items in a section are executed **top-to-bottom**, regardless of
their IDs. The ID identifies the bullet permanently; the
position in the file declares its priority — **hand-maintained
only (§3.0)**. When new items are
inserted (e.g. a `check-code` finding):

1. **Insert at the position they should be tackled.** A
   CRITICAL audit finding goes near the top of the active
   release block (under the Tier-1 heading if one exists). A LOW
   finding goes lower. The author *chooses* the position based
   on priority.

   **Hand-maintained mode only (§3.0).** Store-backed, position
   is append order and carries no priority, which makes step 3
   below the only signal rather than the audit trail it is here.
2. **Assign the next free ID.** Don't shuffle existing IDs to
   keep the section monotonic — that's the anti-pattern this
   sub-spec prevents.
3. **Record the priority in the bold headline**, using §3.8's
   severity prefix — `**CRITICAL — …**`, `**HIGH — …**`,
   `**MEDIUM — …**`, `**LOW — …**`. It rides inside the headline
   the parser already harvests, so it survives a re-render and
   needs no field of its own. **Required inside a §3.8 findings
   fold-in, optional elsewhere**: store-backed it is the only
   priority signal available (§3.0), so an ordinary bullet
   without one is not lowest-priority but unranked — §3.5.4
   step 4 says where it sorts.

This means a section's IDs may be **non-monotonic** in document
order (e.g. `0003, 0017, 0004, 0012`). That is correct and
expected. The agent reads the file top-to-bottom and works the
items in that order — subject to §3.5.4 step 4.

#### 3.5.3 Kinds and Sources

The numbering system itself is uniform — every actionable bullet
gets exactly one ID, regardless of what kind of work it
represents. But different kinds of work have different
follow-through (a documentation fix doesn't need a regression
test; an audit-fix does), and different sources need
traceability (a finding from a user report should remain
attributable years later). Two metadata fields cover this without adding
complexity to the bullet's surface form: `Kind:` on every
bullet, `Source:` wherever it is not `planned`.

**Recognised `Kind:` values:**

| Kind | Meaning | Follow-through |
|------|---------|----------------|
| `implement` | New code for a planned feature | tests + changelog + docs |
| `fix` | Code change to repair a bug | regression test + changelog |
| `audit-fix` | **Old items only.** A fix from an audit; write the natural kind instead | regression test + changelog (cite finding source) |
| `review-fix` | **Old items only.** A fix from a review; write the natural kind instead | regression test + changelog (cite reviewer source) |
| `doc` | New / updated documentation, no code | changelog if user-facing |
| `doc-fix` | Documentation correction (typo, stale ref, drift) | no test, changelog optional |
| `refactor` | Code reshape with no behavior change | tests must still pass; usually no changelog |
| `test` | Test-only change (new spec, new fixture, harness improvement) | no changelog |
| `chore` | Housekeeping (deps, build flags, generated files) | no test, changelog optional |
| `release` | Version bump, packaging files, tag | drives the release skill |

**A review finding takes the kind of work it is, and names the skill that
found it in `Source:`**, such as `review-code-2026-12-23` (user, 2026-12-23). A
bug is `fix`, a security hole `security`. Old items keep the kind they have.

**Required** — every actionable bullet declares its
`Kind:` explicitly, even when the surrounding section makes the
default obvious. Section context is a hint for human readers;
machine consumers (the Roadmap dialog, the App-Build runner,
any tooling that filters / counts / reports by Kind) need the
field on every bullet so the parser stays simple and one-pass.
A backfill pass over the active roadmap is a `Kind: doc-fix`
item.

**A bullet with no `Kind:` is *unclassified*, and a consumer
must neither infer one from the section heading nor default it.**
A conforming file has none; this one does not conform yet (257
`Kind:` lines against 285 bullets), which is what the backfill
above is for. Stating the breach state is what lets two counts
of the same file agree meanwhile.

**Recognised `Source:` values.** Unlike `Kind:`, this list is
**open**: a project MAY add a value of its own on the same
`<origin>-YYYY-MM-DD` shape, so a filter over `Source:` must be
written to pass an unrecognised value through rather than reject
it. (This project already carries `Source: in-session-YYYY-MM-DD`,
which is not in the table below.)

| Source | Meaning |
|--------|---------|
| `planned` | On the roadmap from project design (default; usually omitted) |
| `user-YYYY-MM-DD` | User report on date YYYY-MM-DD |
| `<skill>-YYYY-MM-DD` | A review finding: the skill that found it, and the date it ran. Old items may read `audit-` or `indie-review-` |
| `debt-sweep-YYYY-MM-DD` | `debt-sweep` skill output on date YYYY-MM-DD |
| `doc-review-YYYY-MM-DD` | Documentation review on date YYYY-MM-DD |
| `static-analysis` | ruff / bandit / semgrep ad-hoc (or other language-appropriate analysers) |
| `regression` | Item was previously ✅ but a later change broke it |
| `external-CVE-NNNN-NNNN` | Public CVE / advisory triggering this work |
| `upstream-<dep>` | Driven by a dep / library upstream change |

Most `debt-sweep` findings get fixed inline during the sweep
itself (the skill's "trivial" bucket goes straight into a
`chore: post-X.Y.Z debt sweep` commit) and never reach the
roadmap. Only items the user must rule on (the "behavioural"
bucket) or items deferred as out-of-scope land here. Use
`🧹 Debt-sweep fold-in (YYYY-MM-DD)` as the section heading and
`Source: debt-sweep-YYYY-MM-DD` on the bullet.

A bullet with no `Source:` is `planned` — the overwhelming
majority case, so the format stays terse for it. **`Kind:` has no
matching default.** It is written on every actionable bullet
(§3.3's two non-actionable shapes carry none), because a
parser that infers it from the section heading is no longer
one-pass, and two readers of the same file would disagree about
what a Kind-less bullet counts as.

#### 3.5.4 LLM-agent execution contract

When an LLM agent (Claude Code, Codex, etc.) is told *"work the
roadmap"*, it MUST:

1. Read the file top-to-bottom.
2. Find the **active block** — the first `##` in document
   order containing any 📋 or 🚧 item. This is stated in
   document order rather than by version because §3.2 sanctions
   phase blocks (`## P01 — Bootstrap`) for pre-1.0 projects, and
   those cannot be ordered by version; a `##` section holding no
   status bullets at all (`## How to add an item`) is not a
   block and is skipped.
3. Within the active block, find the first 🚧 or 📋 bullet under
   each `###` theme section, prioritising 🚧. **Store-backed
   (§3.0), take the highest-severity 🚧, else the
   highest-severity 📋** — position there is append order, so a
   CRITICAL item appended last would otherwise never enter the
   selection at all. Where no bullet in the theme carries a
   prefix, which is this project today, take the first in
   document order. **Never start a 💭
   item** — that status means scope or feasibility is still
   uncertain (§3.3), so it is flipped to 📋 by a human before
   anyone builds it.
4. Tackle bullets in document order — *not* in ID order.
   **Store-backed (§3.0), rank step 3's selections by severity
   prefix** (§3.5.2 step 3) — it does not override 🚧-first, and
   a bullet carrying none sorts after the prefixed ones, in
   document order. Where no bullet carries a prefix, which is
   this project today, that reduces to document order.
5. When inserting new bullets (e.g. from an audit), follow
   §3.5.2.

Do **not** "jump around" by ID. Do **not** reorder existing
items to fit a perceived priority — that decision is the human
author's, made through whichever carrier the mode gives them
(§3.0).

### 3.6 Current-work signaling

The Roadmap dialog marks a bullet as "currently being tackled"
using three signals OR'd together:

#### 3.6.1 Primary — 🚧 status emoji

Author flips the bullet's emoji from 📋 to 🚧 when starting, and
from 🚧 to ✅ when shipping. This is the **canonical,
author-controlled** signal — every other mechanism is an
augmenter.

**One bullet, one author.** A repository should have at most a
small handful of 🚧 bullets at any time (typical: 1–3). Many 🚧
bullets is a smell — either work is fragmented or the author has
stopped shipping.

#### 3.6.2 Secondary — `CHANGELOG.md` `[Unreleased]` block

The viewer reads the project's `CHANGELOG.md` for an
`[Unreleased]` section (Keep-a-Changelog convention; see §4).
Bullets in `[Unreleased]` are fuzzy-matched against ROADMAP
bullet headlines (lowercase, hyphens as spaces, punctuation
stripped). Matches get the highlight even if their emoji hasn't
been flipped to 🚧.

This catches the case where the author writes the changelog
entry before updating the roadmap.

#### 3.6.3 Tertiary — recent commit subjects

The last 5 non-merge / non-revert / non-release-bump commit
subjects on the current branch are fuzzy-matched against bullet
headlines. A match adds the highlight.

Useful for "I just committed this; mark it as in-progress before
I write the changelog" workflows.

### 3.7 Release blocks

A release block is a `##` heading naming a version + theme +
target date:

```markdown
## 0.7.0 — shell integration (target: 2026-06)

**Theme:** OSC 133 + trigger system + project-audit dashboard.
```

The `**Theme:**` line is optional but recommended — it gives
the filter dialog one-line context per release.

Released versions move from `(target: YYYY-MM)` to
`shipped (YYYY-MM-DD)`. The viewer treats released blocks as
read-only: items under them are expected to be ✅ and don't
appear in the 📋/🚧/💭 filters.

**Store-backed, this retitle is not available (§3.0)** —
shipped-ness is carried by the bullets' ✅ alone and the heading
stays as rendered, so do not read a block still saying
`(target: …)` as unreleased.

### 3.8 Findings fold-in subsections

When an external review produces new items — `check-code`,
`review-code`, a documentation review, a user bug report,
static-analysis run, an upstream advisory — fold them into a
dedicated `###` subsection inside the active release block, with
date and source stamped on the heading. The pattern is the same
regardless of where the finding came from; only the theme emoji
and heading wording change.

```markdown
### 🐛 Regressions reported post-0.7.55 (user, 2026-04-28)

- 📋 [ANTS-0512] **HIGH — Background-tasks button no longer shows up.**
  …

### 🔍 Audit fold-in (2026-04-28)

- 📋 [ANTS-0518] **CRITICAL — SARIF export not atomic.** …

### 🔍 Indie-review fold-in (2026-04-23)

- 📋 [ANTS-0521] **HIGH — TerminalGrid / TerminalWidget cohesion smell.**
  …

### 📚 Documentation review fold-in (2026-04-15)

- 📋 [ANTS-0530] **MEDIUM — PLUGINS.md OSC 8 surface mismatches code.**
  Doc says `osc-8-handler`, code uses `osc8-handler`.
  Kind: doc-fix.
  Source: doc-review-2026-04-15.
  Lanes: docs.

### 🐛 Static-analysis fold-in (2026-04-12)

- 📋 [ANTS-0535] **MEDIUM — bandit `B608` possible SQL injection.** …

### 🧹 Debt-sweep fold-in (2026-04-28)

Trivial findings were fixed inline during the sweep — see
`chore: post-0.7.55 debt sweep` commit. The bullets below are
the "behavioural" findings the user opted to defer.

- 📋 [ANTS-0540] **MEDIUM — Invariant list grew but spec.md unchanged.**
  `tests/features/vt_throughput/`.
  Kind: test.
  Source: debt-sweep-2026-04-28.
  Lanes: tests.
- 📋 [ANTS-0541] **LOW — `README.md § Plugins` cites a removed verb.**
  It names `ants.fs.read`.
  Kind: doc-fix.
  Source: debt-sweep-2026-04-28.
  Lanes: docs.
```

Conventions for any findings fold-in:

- **Choose the theme emoji from §3.4.** 🐛 for bug-shaped
  findings, 🔍 for audit/review fold-ins as a whole, 📚 for doc
  reviews, 🔒 if security-only, 📦 if packaging.
- **Date-stamp the heading** — `(YYYY-MM-DD)`.
- **Source-stamp the heading** — `(user, …)`, `(audit, …)`,
  `(indie-review, …)`, `(static-analysis, …)`,
  `(doc-review, …)`, `(bandit, …)`, etc.
- **Severity in the headline** — `**CRITICAL — …**`,
  `**HIGH — …**`, `**MEDIUM — …**`, `**LOW — …**`.
- **Position by priority** — Tier-1 / CRITICAL items go above
  existing Tier-2 / HIGH items. **Hand-maintained mode only
  (§3.0)**; store-backed, the severity prefix above is the
  carrier.
- **Write `Kind:` and `Source:` on every bullet** (§3.5.3). The
  source-stamped heading names the origin for human readers, but
  nothing binds it to the bullet's `Source:` field — so a bullet
  omitting the line reads as `Source: planned` to anything
  counting by source.

### 3.9 ROADMAP anti-patterns

- ❌ Status emoji other than ✅ 🚧 📋 💭. Tools won't recognise
  them.
- ❌ Renumbering items when inserting. The whole point of stable
  IDs is to defeat this temptation.
- ❌ Multiple status emojis on one bullet (`✅ 📋 …`).
- ❌ Reordering bullets by ID. Priority is carried by position
  or, store-backed, by the §3.8 severity prefix (§3.0, §3.5.2) —
  numerical order carries it in neither mode.
- ❌ More than ~3 🚧 bullets simultaneously.
- ❌ Mixing `[ ]` / `[x]` task-list syntax with the emoji
  status system.


## 4. CHANGELOG.md format spec

A conforming project keeps a Keep-a-Changelog-style
`CHANGELOG.md` at the repo root. The format is defined at
<https://keepachangelog.com/> and pinned here as a sub-spec.

### 4.1 Structure

```markdown
# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- New feature.

### Fixed
- Bug fix.

## [X.Y.Z] - YYYY-MM-DD

**Theme:** one-line summary of the release.

### Added
…

### Changed
…

### Fixed
…

### Removed
…

### Security
…

## [X.Y.Z-1] - YYYY-MM-DD
…
```

### 4.2 Conventions

- `[Unreleased]` block at the top, **always** — even if empty.
  The ROADMAP viewer reads it for current-work signaling per
  §3.6.2.
- Dated sections in **reverse chronological order**.
- `**Theme:**` line is one sentence; sets the release's
  character.
- Bullets categorical: Added / Changed / Deprecated / Removed /
  Fixed / Security — the six Keep a Changelog 1.1.0 defines, and
  the six `changelog_log` accepts. Don't invent new categories.
- Bullets terse — one line each. Body paragraphs go in commits.
- **Cite ROADMAP IDs** in bullets when applicable: `Added: live
  search filter (ANTS-1042).`. The bidirectional link helps
  readers move between the changelog and the roadmap.

### 4.3 Release flow with ROADMAP integration

When a release ships:

1. `[Unreleased]` block contents move to a new dated section
   `## [X.Y.Z] - YYYY-MM-DD`. **An ASCII hyphen, not an em
   dash** — that is what Keep a Changelog uses, what
   `.claude/bump.json` writes, and what its `post_check` greps
   for, so a hand-authored em dash fails the release gate.
2. Empty `[Unreleased]` section is left at the top (with an
   empty-state hint or just the heading).
3. ROADMAP bullets that were 🚧 flip to ✅.
4. Released ROADMAP block changes from `(target: YYYY-MM)` to
   `shipped (YYYY-MM-DD)`.

**Steps 1 and 2 are mechanical here; steps 3 and 4 are not
automated by anything.** `.claude/bump.json` carries a
`CHANGELOG.md` entry that cuts `[Unreleased]` into the new dated
section, and `cut-release` applies the bump recipe, so 1 and 2
happen as part of the bump. It does **not** flip roadmap bullets. Flip them to ✅ before
invoking it, or it stops and the stop reads like a tool failure.
Step 4 is a heading retitle, unavailable store-backed (§3.0,
§3.7).

**Read `cut-release` Phase 0e, not its § Not its job, for the
changelog half.** That section lists steps 1 and 3 together as
"the author's" and says the skill "makes neither edit" — true of
step 3, and misleading about step 1 on a project like this one.
Phase 0e carries the branch: "**Unless the recipe performs the
cut itself — then 0e passes** … **So read the recipe before
stopping.**" This project's recipe does perform it, so the cut is
a bump step here. **Do not also cut `[Unreleased]` by hand** —
the recipe would then insert a second dated heading.



## Cold-eyes loop log

| Loop | Date | Lanes | Q1 | Q2 | Q3 | Outcome |
|---|---|---|---|---|---|---|
| 1 | 2026-08-19 | 3 × `review-lane`, cold, genre pinned `standard`; packet carried the live counter/store measurements, the skill and command inventory, and the quoted `documentation.md` and `CLAUDE.md` windows | 1 | 8 | 1 | **Ten verified, ten fixed; none dismissed.** First gate ever run on this file (FIBR-0288). **Three defects were found independently by all three lanes**, the strongest signal in the run. **The most consequential is § 3.5.4 step 2**, which told an agent to work "the lowest version `##`" — while § 3.2 sanctions phase blocks for pre-1.0 projects and *every* `##` in this project's roadmap is `## P01`…`## P13`. So the execution contract had no defined starting block on exactly the projects § 3.2 says will use phase blocks: one runner stops, another picks arbitrarily. Restated as the first `##` in document order carrying a 📋 or 🚧, with non-work sections skipped (`## How to add an item` holds 0 status bullets, measured). **The `Kind:` contradiction was four-way and had been live since extraction**: § 3.5 and § 3.5.3 said **Required**, § 3.5.3's own opening called both fields "optional", a paragraph four lines later gave Kind-less bullets a silent `implement` default, § 3.9 said the lines are "usually inherited from the section", and the canonical example at § 3.5 carried no `Kind:` line at all. A validator built from one branch rejects what the other mandates; live data shows the split is real (256 `Kind:` lines against 284 rendered items). Settled toward Required — the store-backed writer demands `kind` on append — by deleting the default and the inheritance line and adding `Kind:` to the canonical bullet. The `Source: planned` default is true and was kept. **The prefix rule breached itself in the same sentence**: "4–6 ASCII letters, all caps" beside the examples `OBS` (3 letters) and `R5` (a letter and a digit), so a validator built from the rule rejects two IDs the standard offers as valid. Rule widened rather than examples dropped. **Two lanes found that this run's own § 3.5.1 fix had orphaned its neighbours** — § 3.5.2 and § 3.5.4 still taught hand-editing `ROADMAP.md` to place a bullet by priority, which on a store-backed project is reverted by the next render; `roadmap_log` appends to the end of a section and takes no positional locator, so position is not authorable there and the `Priority:` line is the only carrier. **One lane alone found step 3 admitted 💭** ("the first non-✅ bullet"), which starts research-phase work whose feasibility the author flagged as unknown; and **one alone found § 3.8's own example carries a wrapped bold headline**, the exact shape user decision FIBR-0281 forbids because the continuation renders at column 0 and splits the bullet. **Three found by the orchestrator:** § 3 said released work "moves out of the roadmap", while § 3.7 and § 4.3 retitle the block and keep the ✅ bullets in place (284 items rendered, ✅ included) — a release runner built from § 3 deletes them; § 4.2 closed the changelog categories to five while § 4 pins Keep a Changelog **1.1.0**, which defines six — `Deprecated` had no sanctioned home although this project's own `CHANGELOG.md` header and the `changelog_log` verb both carry it (verified against the 1.1.0 spec, not from recall); and the document named `/audit` ×3, `/indie-review` ×2 and `/release`, none of which can be invoked since the 2026-08-13/15 promotions. **The one Q3:** the `Kind:` list is explicitly closed and the theme list explicitly open, and `Source:` said neither — while this project already carries 71 bullets with an unlisted `Source: in-session-…`, so a Source filter gets written strict or permissive by guess. Stated open. **Settled as non-findings:** three lanes checked the rewritten § 3.5.1 counter paragraph against the live tree and none found anything false in it. **One packet defect, reported by a lane and accepted:** fact F5's rendered-bullet quote was cut short of the trailing `Kind:` / `Source:` lines, which made "the renderer drops `Kind:`" a reading the packet invited; the lane checked the file rather than trusting it. |
| 2 | 2026-08-19 | 3 × `review-lane`, cold, identical brief, packet rebuilt from disk and its fact F5 repaired | 1 | 6 | 1 | **Eight verified, eight fixed; none dismissed.** **Six of the eight landed on text loop 1 wrote** — the largest class by far, and 4a-min's pattern exactly: every one is in what that loop *added*. **All three lanes found the run's only Q1, and it is loop 1's own**: the § 4.3 fix asserted "`cut-release` automates steps 1–4", and `~/.claude/skills/cut-release/SKILL.md` § Not its job says of steps 1 and 3 "This skill checks both and stops; it makes neither edit". A conformer would leave `[Unreleased]` populated and bullets at 🚧 expecting the tool to act, and read its stop as a tool failure. **This is what 4a step 3 exists to catch and the loop-1 fix pass did not run it** — the claim was written from the skill's name rather than from its text. Corrected against what the tree actually does: steps 1 and 2 *are* mechanical here because `.claude/bump.json` carries a `CHANGELOG.md` entry that cuts `[Unreleased]` into the dated section, while 3 and 4 are automated by nothing. **All three also found that loop 1 invented a field.** Its § 3.5.2 fix said "the `Priority:` line is the only carrier of priority the file has" — and `Priority:` is declared in neither the Required nor the Optional pieces, has no value set, and appears on **0 of the 284 rendered bullets** (the tree's only hit is `packaging/obs/debian/control`, an unrelated Debian field). Fixed by deletion rather than by defining it: § 3.8's severity prefix in the bold headline is a real, used carrier that rides inside the headline the parser already harvests, so the format needs no new field. That also collapsed a two-carrier contradiction one lane found on its own. **The third triple-agreement is 4a-min's classic miss**: loop 1 gave § 3.8's `Kind:`/`Source:` bullet a store-backed carve-out and left the bullet directly above it — "**Position by priority**" — untouched, so § 3.8 still told a conformer to hand-edit `ROADMAP.md` and lose the fold-in at the next render. **Two pre-existing, both real:** the § 3.5 template said a bullet ends "with a `Lanes:` line" while listing `Lanes:` as *optional* and the real render trails `Kind:` then `Source:` — a parser author reading it truncates every bullet's tail; and § 3.5.1's "survives … moving, and even being deleted" is unavailable on a store-backed project, where there is no delete op and no positional locator, so a hand deletion is undone and the item comes back. **The best single finding came from one lane and is a cross-document trap:** the machine-wide `~/.claude/standards/roadmap-format.md` numbers § 3.9 *Archive rotation* and anti-patterns § 3.11, while this copy's § 3.9 **is** the anti-patterns — and `cut-release` cites "`roadmap-format.md` § 3.9" three times for rotation. Resolved against this file those land on the wrong section, and it is not academic: `ROADMAP.md` is 7,436 lines with no `docs/roadmap/`. The header now states that this copy's numbering does not track the machine standard and that archive rotation is not specified here at all. **Settled as a non-finding:** two lanes raised the 256 `Kind:` lines against 284 items; that is a conformance gap in the project's data, which § 3.5.3 already routes to a backfill item, not a defect in the document. |
| 3 | 2026-08-19 | 3 × `review-lane`, cold, identical brief, packet rebuilt from disk | 0 | 6 | 2 | **Eight verified, eight fixed; one dismissed. Cap reached (3 for a standard); the run files its tail and exits.** **This is a VIOLENT cap and the number says so: all eight findings trace to text this run wrote** — five anchored directly in loop 1's or loop 2's additions, and the other three on pre-existing passages that only became contradictions when this run's carve-outs landed beside them. Nothing in the loop suggested a fourth would stop, which is the argument for the deletions below rather than another rewrite. **Not one Q1** — every defect was two passages disagreeing. **One dismissal, and it is the run's most useful negative result.** All three lanes reported that loop 2's § 4.3 fix was false where it says `[Unreleased]` is cut by the bump: `cut-release` § Not its job says of steps 1 and 3 "This skill checks both and stops; it makes neither edit". Opening the skill's **Phase 0e** settles it the other way — "**Unless the recipe performs the cut itself — then 0e passes** … **So read the recipe before stopping**" — and this project's recipe does perform it. The claim stands. **But three cold readers misreading one sentence identically is evidence about the sentence, not about the readers**, so it is fixed as a Q2: the paragraph now cites Phase 0e, scopes the § Not its job quote to step 3, and warns not to hand-cut `[Unreleased]` as well, which one lane traced to a **second** dated heading that `post_check`'s grep would pass. **The largest class is one rule stated in four or five places, with the carve-out reaching only some of them.** Loop 1 and loop 2 gave §§ 3.5.2, 3.5.4 and 3.8 a store-backed carve-out on position-is-priority and left § 3.9's anti-pattern and § 3.5.2's own closing paragraph unqualified — two lanes found it. The same shape hit `Kind:`: loop 1 wrote "Required on every bullet, with no exception" while § 3.5.3 says "every **actionable** bullet" and § 3.3 sanctions narration bullets that carry no status emoji, so a coverage checker built from one flags every narration bullet — found by two lanes, and a **third** statement of the rule was corrected by the post-fix sweep rather than by any lane. And loop 2's § 3.8 rewrite ("nothing binds [the heading] to the bullet's `Source:` field") left § 3.5's "when the section heading doesn't already make that clear" and § 3.5.3's "if declared explicitly" saying the opposite — all three lanes. **Two Q3s, both an obligation with no mechanism.** Loop 2's ordering fix told a store-backed agent to read the severity prefix, and only fold-in bullets carry one — so ordinary bullets had no rule at all; the fallback is now stated. And §§ 3 and 3.7 require a released block to be retitled `shipped (YYYY-MM-DD)` while loop 2's § 4.3 addition says no `roadmap_log` op renames a heading — the document named the obstacle and never said what to do instead; § 3.7 now states that shipped-ness is carried by ✅ alone there. **The best single finding came from one lane and is this run's own collateral at its most dangerous:** loop 2's header note called the § 3.9 archive-rotation divergence "not academic" and cited a 7,436-line `ROADMAP.md`, which invites the hand snip — and the machine standard's § 3.12 says "No store operation performs rotation today", so on a store-backed roadmap that edit is lost at the next render. The note now says so. **Deferred tail: none** — every verified finding was fixed inside the cap. |
| 4 | 2026-08-19 | 3 × `review-lane`, cold, genre pinned `standard`; packet carried the complete `roadmap_log` op enum, live roadmap counts, `bump.json`, `cut-release` Phase 0e, and an explicit unverifiable-region note for the Ants Terminal viewer | 2 | 4 | 2 | **Eight verified, eight fixed; one dismissed. First loop of a NEW run** (trigger FIBR-0293, the structural fix the 2026-08-19 run's violent cap asked for — the store-backed carve-out now stated once in the new § 3.0 instead of seven times). **All three lanes independently found the run's best defect, and it is pre-existing rather than this run's:** § 4.1 and § 4.3 spell the dated changelog heading `## [X.Y.Z] — YYYY-MM-DD` with an EM DASH, while this project's `CHANGELOG.md` (all 21 released sections), `.claude/bump.json`'s `replace` string and that recipe's `post_check` grep (`^## \[$V\] - `) all use an ASCII HYPHEN. So a conformer hand-authoring or hand-repairing a dated section follows the standard and writes a heading the release gate then refuses. **Verifying that fix found its cause and a second defect:** the em dash comes from the machine-wide `~/.claude/standards/changelog-format.md`, which says the same thing — so the fix creates a CONTENT divergence from upstream where only a numbering divergence had been declared. Declared in the header note rather than left silent; the machine standard is the one that is wrong and fixing it is its own change under its own gate, filed rather than carried here. **Two Q3s, both an obligation with no mechanism, and both about what the RENDER does rather than what it refuses.** § 3.1 requires a format-version marker in the first five lines and § 3.2 advises an explicit `<a name>` anchor for stable cross-references; no `roadmap_log` op writes either, so a store-backed author could not tell whether they had breached. Measured: the marker IS emitted (line 1 of the 7,567-line render) and explicit anchors are neither emitted nor addable (zero in the render). § 3.0 now states both, because a section listing only what is UNAVAILABLE leaves the reader to guess about everything the render supplies. **The largest class was this run's own collateral, all of it in § 3.0's new text.** Its escape clause read "Where a **later** section teaches one" — and the § 3 preamble, which states the `shipped (YYYY-MM-DD)` retitle unconditionally, sits ABOVE § 3.0; two lanes found it. Widened to any other section and the preamble qualified in place. **One Q1 no lane found, and it is the previous run's loop-3 fix:** § 3.5.4 step 4 said "Only fold-in bullets carry a prefix (§ 3.8)" — measured, **zero** of 285 bullets carry a severity prefix and this roadmap has no fold-in sections at all, so the sentence was written from § 3.8's shape rather than from the data, and as a permission scope it contradicted § 3.5.2 step 3 (all three lanes). Deleted rather than corrected; nothing now restricts the prefix to fold-ins. The same edit settled one lane's separate finding that step 3's "prioritising 🚧" and step 4's severity order named different winners — severity now ranks WITHIN step 3's selection. **One dismissal, and two of three lanes called it right:** § 3.5.1's "Measured 2026-08-19: the file read `288`" reads against a live `.roadmap-counter` of 293, but the claim is true as a dated measurement and the paragraph already explains the gap (`op:"append"` reconciles, `append_batch` does not). True and inert — recorded, not fixed. |
| 5 | 2026-08-19 | 3 × `review-lane`, cold, identical brief, packet rebuilt from disk with the newly measured prefix / anchor / counter facts added | 0 | 2 | 4 | **Six verified, six fixed. Not one Q1** -- every defect was an obligation with no mechanism, or two passages disagreeing. **All three lanes independently found the run's deepest defect, and it is what centralising the branch into § 3.0 exposed:** § 3.0 called § 3.8's severity prefix the priority carrier store-backed, and the prefix is mandated NOWHERE outside a § 3.8 findings fold-in -- § 3.5's Required pieces omit it, § 3.5.2 step 3 is scoped to insertions, and **zero of 285 rendered bullets carry one** with no fold-in sections in the file at all. So the document promised a priority mechanism that does not exist: an implementer building § 3.5.4 step 4's ranker ships a sorter with nothing to sort on. All three lanes proposed making the prefix REQUIRED; that is refused here and surfaced instead, because mandating it puts 285 bullets in breach at a stroke -- the precise situation loop 1 of the previous run declined to create for `Kind:`. What is fixed is the over-claim: the prefix is optional outside a fold-in, an ordinary bullet without one is unranked, and § 3.0 now records that priority is currently not expressed at all. **4a step 3's refute-the-claim rule caught the fix's own first draft**, which read *required on none* -- § 3.8 does mandate it for fold-in bullets, so the replacement was false in the other direction. Narrowed before it landed. **Two lanes found that the retirement instruction named no status.** § 3.0 said *retire an item by flipping its status* while § 3.3 defines four and none means retired, so one author flips ✅ (joining the shipped census), another parks it 📋 (where § 3.5.4 hands it to an agent to build). Settled by describing what this project does -- ✅ plus a body note -- and stating the census consequence rather than inventing a fifth emoji. **One lane found this run's own loop-1 collateral:** that fix said the prefix ranks *within step 3's selection*, and step 3 selects the FIRST bullet per theme section, so a CRITICAL appended last is never IN the selection its prefix was supposed to rank. Step 3 now takes the highest-severity candidate store-backed; step 4 ranks across sections. **One lane found the § 3.5.2 sentence the whole section hangs on** -- *the position in the file declares its priority* -- carrying no mode flag, while step 1 below it and the closing paragraph both carry one. The FIBR-0293 pattern one more time, in the framing sentence rather than in a rule. **One lane found field placement was never stated and the document's own two examples disagree:** § 3.5's canonical bullet puts `Kind:` and `Lanes:` on their own lines (as the render does), while § 3.8's two example bullets trail them after prose on a shared line. A parser anchored on the line start harvests nothing from the § 3.8 shape. Rule stated in § 3.5; both § 3.8 examples corrected. **One lane found § 3.5.3 names the harm of inferring `Kind:` and never states the consumer's contract on breach** -- live at 257 `Kind:` lines against 285 bullets. A Kind-less bullet is now *unclassified*, never inferred and never defaulted. **One packet defect, found by a lane and accepted:** fact F2 called the four ID-less emoji bullets *narration bullets*; they are the roadmap preamble's status LEGEND. The lane declined to settle it rather than reporting a document finding, which is the right call. |
| 6 | 2026-08-19 | 3 × `review-lane`, cold, identical brief, packet rebuilt from disk with fact F2's legend mislabel repaired and F14 (where the severity prefix IS mandated) added | 1 | 3 | 1 | **Five verified, five fixed; none dismissed. Cap reached (3 for a standard); the run files its tail and exits.** **This is a CALM cap, and the number says so: 2 of the 5 findings land on text this run wrote, against 8 of 8 at the previous run's cap.** The majority were defects the document already held, which is the cap binding because there was more to find than three loops could hold — not the run oscillating. **All three lanes found this run's own loop-2 collateral**, and it is the clearest single result: loop 2 gave § 3.5.4 step 3 a store-backed override reading *take the highest-severity one rather than the first*, which was neither scoped to step 3's own 🚧-first rule nor given a fallback — so in a theme holding an unprefixed 🚧 and a CRITICAL 📋 one agent takes each, and on this project, where **no** bullet carries a prefix, the rule forbade taking the first and named no alternative at all. Now: highest-severity 🚧, else highest-severity 📋, else the first in document order. **Two lanes found the other half of loop 2's retirement fix.** That fix routed a closed-unbuilt item to ✅ and mitigated only the *census* consequence, while the § 3 preamble binds a ✅ bullet to the CHANGELOG as *the user-facing record of the work* — so a release author deriving entries from the ✅ set publishes a line for work deliberately never built. Both ends fixed: § 3.0 forbids the CHANGELOG line, the preamble is narrowed to a **shipped** ✅. **Two lanes found a shape the document has never classified**, and it is emitted by the render on every project: a line carrying a status emoji and no `[PROJ-NNNN]`. § 3.3 defined only *emoji + ID* (actionable) and *no emoji* (narration); the four status-legend lines in this project's preamble are neither, so two censuses of one file differ by four. § 3.3 now names the shape and excludes it, and § 3.5.3's parenthetical — which named narration as the only exempt shape — was corrected by the post-fix sweep rather than by any lane. **Two lanes found § 3.8's own examples breaching § 3.8's own convention**: its rule list requires a severity prefix on a fold-in bullet, and the three *complete* templates (ANTS-0530/0540/0541) — the ones an author copies, being the only ones showing `Kind:`/`Source:`/`Lanes:` — carry none, while the four abbreviated ones do. Prefixes added. **The run's one Q1 came from a single lane and sharpens a loop-2 dismissal rather than reversing it.** Loop 2 dismissed the *dated measurement* as true and inert, correctly. This lane found the *rule* built on it stated absolutely: *counter arithmetic names an ID that already belongs to another bullet*, and **It lags.** as a standing property — while `.roadmap-counter` is level with the highest ID today, so a reader who checks finds the premise false and takes the forbidden route. Narrowed to *may* lag, with the prohibition resting on unknowability: finding the counter level says an `append` reconciled it, not that an `append_batch` will not un-level it before you write. **Settled as non-findings:** § 4.2's *the six `changelog_log` accepts* — that verb's `category` enum is exactly those six, checked against the schema; nine lanes across three loops raised it as an open question because the packet never carried the fact, which is an orchestrator miss rather than a lane one. And § 3.7's `**Theme:**` line plus § 3.8's section prose are writable store-backed via `create_section`'s `intro_body` (two `**Theme:**` lines exist in the render), so they are not a fifth carve-out. **Deferred tail: none** — every verified finding was fixed inside the cap. |

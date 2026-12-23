<!-- ants-spec-format-overrides: 1 -->
# Spec format overrides — finbreak

This project's spec standard is the machine-global
`~/.claude/standards/spec-format.md`, read in place rather than copied. That
file is on the author's machine, not in this repository.

A new spec follows it.

## Older specs keep their layout

Specs written before it use their own headings, in these main families:

- At a glance, Context, Design decisions, Invariants, Deliverables, Out of
  scope, Exit criteria, Dependencies, Verified basis, loop log;
- Problem & intent, Scope, Design, Invariants, Exit criteria, Files, loop log;
- Summary, Design decisions, Deliverables, Invariants, Known limitations, Test
  plan, loop log.

Amend one in its own layout; do not reformat it.

`spec_lint` does not read this file, so it still reports `missing_section` on
an older spec. Those reports are not defects.

## What checks this

Nothing.

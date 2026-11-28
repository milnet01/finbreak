# Feature test contract — statement date-format auto-detect + confirm (FIBR-0146)

Enforces `docs/specs/FIBR-0146.md` (detector + importer: INV-2, INV-3, INV-6,
D1–D3) and its companion `docs/specs/FIBR-0146-wizard-date-step.md` (the wizard
half: INV-1, INV-4, INV-5, D4–D8 — where the wizard layer below is specified).
finbreak stops making a person type
programmer date codes: the import wizard reads the actual dates, **guesses** the
layout, offers a plain-English picker with a **live preview**, and shows a
friendly message when a row can't be read — so a bank whose dates aren't
`%Y-%m-%d` imports cleanly instead of failing every row with raw `strptime`
text (the external Windows tester's 0 new · 0 duplicate · 165 error bug).

Four layers, all pure/headless except the wizard round-trips (pytest-qt
`qtbot`). Every vault uses `tmp_path`; fixtures are tiny in-repo strings — no
real statements, no network (testing.md § 6).

| INV | Assertion |
|-----|-----------|
| INV-1 | **Never a silent wrong-day.** Auto-detect only *pre-selects* a format in the visible picker; the live preview (D6) shows the parsed dates before any write, and detection commits nothing (`test_regression_end_to_end…` imports only on the explicit Import press). When two formats are equally consistent (every day ≤ 12), the picker takes the fixed-order winner **and** flags the ambiguity (`test_ambiguity_nudge_shows_then_clears…`). |
| INV-2 | **Pure, deterministic, clock-free detector.** `detect_date_format` reads only `samples` + `KNOWN_DATE_FORMATS`: same input → same guess regardless of order (`test_determinism…`); the module's `datetime`, poisoned so `now()` and `today()` raise, is never asked for the time (`test_clock_free_far_past_and_far_future`); ties break by the **fixed list order** (`test_ambiguous_all_days_le_12_winner_is_fixed_order`, `test_known_formats_are_ordered…`). No year window — `%Y`/`%y` widths separate 2- and 4-digit years (`test_two_and_four_digit_year_cleanly_separated_no_guard`). |
| INV-3 | **No raw parser internals reach the UI.** A per-row date failure surfaces `could not read the date "<raw>"` (or `the date cell is empty` for a blank cell), never `does not match format` or a `%`-token — asserted for a normal junk cell and a `50%` cell that embeds a literal `%` (`test_csv_bad_date…`, `test_csv_percent_in_junk…`, `test_csv_empty_date_cell…`). The amount/`parse_transaction` messages are unchanged (`test_csv_amount_error_text_unregressed`). A long number in `<raw>` keeps only its last four digits (`test_FIBR0497_a_long_number_in_an_unreadable_cell_is_masked`). |
| INV-4 | **Capability preserved; no saved layout lost.** The picker covers every known layout plus a **"Custom…"** raw-pattern field; a saved exotic format (`%Y.%m.%d`) round-trips through Custom — selected, filled verbatim, **and revealed** — and the produced mapping equals the stored format, never rewritten (`test_custom_roundtrip…`). A matched profile's format is authoritative and clears the ambiguity flag (`test_matched_profile_is_authoritative`). |
| INV-5 | **i18n-clean.** The added strings ("Custom…", the preview label + fallbacks + ambiguity nudge, the banner) go through `tr()`; the combo entry **data** values are the fixed `%`-patterns, not the display example text (`test_added_strings_tr_wrapped_and_data_fixed_tokens`). |
| INV-6 | **No new dependency; existing pipeline untouched.** Detection is stdlib `datetime`/`csv` only and feeds the unchanged `ColumnMapping` → `CsvImporter.parse` → `preview` path — a valid row still parses (`test_csv_valid_row_still_parses_INV6`); the whole `import_`/`ofx`/`pdf`/`standard_bank` suites stay green. The empty-format `strptime("", "")` → 1900-01-01 trap is closed at `_validate_mapping` (`test_validate_mapping_rejects_empty_date_format`, `test_empty_date_format_is_the_1900_trap`). |
| INV-7 | **The statement is read once per load, not once per keystroke** (FIBR-0269). `_date_samples` bounds what it *collects* at 50, but `read_rows` materialises the whole file before that bound can bite, and both halves of a refresh (detect + preview) call it — so eight characters typed into the Custom-format field read the file **nine** times (81 ms a read on a 50k-row CSV, measured 2026-08-14, linear in the row count). Samples are cached per column against the loaded text; a new text drops them. Asserted by **counting reads, not seconds** — a timing assertion is flaky, a call count is not — with a precondition that the counter is wired to the reader the wizard actually calls (`test_FIBR0269_map_step_reads_the_statement_once_per_load`). |
| INV-8 | **A date format with no year is refused, not silently dated 1900** (FIBR-0273). `_validate_mapping` rejected an *empty* format (INV-6's 1900-01-01 trap) but not a year-*less* one: `strptime("20/07", "%d/%m")` succeeds and returns 1900-07-20, so `%d/%m` validated and filed a whole statement in 1900. It now raises `"…has no year in it…"`. Two halves, both asserted. **The refusal is token-scanned, not substring-matched** — `"%%Y"` is a literal percent plus a literal `Y` and is correctly year-less (`test_FIBR0273_validate_mapping_rejects_a_year_less_date_format`), with a precondition test proving the trap is real rather than assumed (`test_FIBR0273_year_less_format_is_the_same_1900_trap`). **And it must not cost capability** (INV-4): `%y`, `%G` and `%x` all read a year, so a check that only knew `%Y` would silently remove three importable layouts — all seven year-bearing formats stay accepted (`test_FIBR0273_year_bearing_formats_still_accepted_INV4`). CPython deprecates year-less parsing and Python 3.15 will raise or pick a different default year, so the same refusal closes today's silent-wrong-year and tomorrow's crash. |
| INV-9 | **The day/month nudge fires only when the tie is actually about day/month** (FIBR-0264). A tie on parse-count was enough to set `ambiguous`, so a **May** statement fired "the day and month might be the other way around" — English spells the abbreviated and full month name identically, so `%d %b %Y` and `%d %B %Y` both parse every row and tie, while reading every row to the *same* date. The nudge described a problem that was not there, on normal monthly input. `ambiguous` now additionally requires the tied candidates to read some row to a **different** date (`test_FIBR0264_named_month_tie_that_reads_identically_is_not_ambiguous`, three columns incl. days ≤ 12 so the fix cannot be confused with D2's day-number precondition). The other half must not regress: a genuinely transposed column stays ambiguous, asserted with a precondition that the two readings really do differ (`test_FIBR0264_a_tie_that_reads_DIFFERENTLY_is_still_ambiguous`). The parse was never affected — both candidates render May identically — so this is a nudge-text fix, not a date fix. |

## Layers

* **Detector** (`detect_date_format`, no Qt): day>12 disambiguation (the tester's
  shape), ISO + slashed-ISO, month-first US, dotted both directions + dotted
  ambiguity, 2-digit ambiguity, named-month variants, no-guard width separation,
  no-match/blank → `None`, one-junk-row tolerance, determinism, clock-free.
* **Importer** (`CsvImporter.parse`): friendly per-row date error, empty-cell
  message, amount-error text unregressed, valid-row anchor.
* **Service** (`ImportService._validate_mapping`): empty/blank date format
  rejected with `choose a date format`; a **year-less** one rejected with "no
  year in it" (INV-8), token-scanned so `%%Y` doesn't pass and `%y`/`%G`/`%x`
  aren't lost; the 1900-01-01 trap documented for both routes.
* **Wizard** (`ImportWizardWidget`, `qtbot`): auto-detect seeds the picker;
  end-to-end day-first import lands rows; live preview reads dates + flips on a
  wrong format; ambiguity nudge shows then clears on a manual pick; the two
  preview fallbacks (blank / junk column); short-column clean branch; preview
  refreshed exactly once per fire (single owner); Custom round-trip; empty-Custom
  rejected on Next; matched-profile authoritative; whole-import banner (D7);
  date-column change re-detects off column 0; `tr()` + fixed-token data (INV-5);
  the loaded text read once per load rather than once per keystroke (INV-7).

# tests/features/dashboard — FIBR-0012 HomeView dashboard

Contract for the dashboard half of P10 (INV-7 / D6 / D9):

- **Empty → getting-started; data → dashboard.** Zero transactions shows
  `home_page_empty`; data shows `home_page_dashboard` (selectors, three tiles,
  both `QChartView`s, no table).
- **Tiles** render income / expenditure / net for the selected period + account,
  transfers excluded. (FIBR-0143 re-homed these into the per-column header totals
  `dashboard_total_{income,expenditure}` and the Net strip `dashboard_net`; the tests
  assert those surfaces.)
- **Donut collapse (D9).** The pure `_donut_wedges` caps the ring at 8 wedges:
  10 categorised + Uncategorised → 6 coloured + Uncategorised + Other, in that
  order; the two synthetic buckets are pinned neutral colours.
- **Empty donut placeholder.** No spending in the period → the chart is hidden and
  the placeholder shown. (FIBR-0143 re-homed this toggle onto each column's pie —
  the tests assert `dashboard_pie_expenditure` hidden + `dashboard_pie_empty_expenditure`
  shown.)
- **Selector persistence.** Changing the period selector persists the new
  `ReportPrefs` (via `PreferencesService.set_report_prefs`) and re-renders; the account
  selector re-renders only (not persisted). A choice that cannot be saved still
  re-renders, and one warning says it will not be remembered (FIBR-0585;
  `test_FIBR0585_a_refused_period_write_still_shows_the_chosen_period` in the
  month_summary suite).
- **Readable floor, then scroll (FIBR-0186).** `dashboard_content` carries a
  *minimum* size (not per-widget fixed sizes, which would clip under larger system
  fonts or display scaling); a window smaller than it scrolls rather than squashing
  the three donut columns. The floor is on the scrolled content only — `HomeView`
  itself still shrinks, so the window is never pinned open. (`test_min_size.py`)

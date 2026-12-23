# Changelog

All notable changes to finbreak are documented in this
file.

The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Sections use the standard categories — **Added** for new
features, **Changed** for changes in existing behavior,
**Deprecated** for soon-to-be-removed features, **Removed**
for now-removed features, **Fixed** for bug fixes, and
**Security** for security-relevant changes.

The `[Unreleased]` block is required at the top, always —
even if empty. The Roadmap dialog reads it for current-work
signaling per
[`docs/standards/roadmap-format.md § 3.6.2`](docs/standards/roadmap-format.md).

## [Unreleased]

### Fixed

- **Red and green amounts are easy to read in the light themes** (FIBR-0596)
  They were very pale in Ledger, Parchment and Mint. Red is also slightly brighter
  in the dark themes. Charts and PDF reports use the same darker colours.
- **The row you point at or select is easier to read** (FIBR-0599)
  Its shading made the text faint along one edge in five of the six themes.
- **Names in tables and Home lists are no longer cut short** (FIBR-0600)
  Columns now open wide enough for their text where there is room. A width you set
  yourself is kept.
- **The names under the Home charts are no longer cut off** (FIBR-0597)
  In a small window only the coloured squares were left. The names now run onto
  more lines when they need to. The chart in the PDF report had the same fault.
- **The charts in the PDF report are laid out properly** (FIBR-0598)
  The heading now sits above its chart, and the months under the bars show their
  year in full.
- **Windows: a virus scanner no longer makes a save fail** (FIBR-0595)
  It can hold a vault, backup or report file for a moment. finbreak now tries
  again for about a second before it reports a problem.

## [1.2.0] - 2026-12-23

**Theme:** Safer backups and restores, and a currency for each account.

**Windows users: please update.** In versions 0.1.23 to 1.1.0, about one
restore in 256 put back a damaged vault. The backup itself was not harmed, and
restoring it again works (FIBR-0594).

### Added

- **Each account has its own currency** (FIBR-0087). You choose it when you
  create the account, such as US dollars for an offshore account. Existing
  accounts keep your vault's currency. finbreak never adds two currencies
  together: where your accounts hold more than one, the dashboard offers "All
  ZAR accounts", "All USD accounts" and so on, and the Forecast tab asks which
  currency to forecast. A currency can be changed only while its account is
  still empty, and a statement moves only to an account in its own currency.

- **You can check your recovery code as you type it** (FIBR-0505)
  The unlock screen hides the code by default. The new eye button shows it, and
  it cannot be copied while it is shown.

### Changed

- **Saving a backup is quicker, most of all on a slow disk** (FIBR-0543)
  finbreak now writes the copy in one go. The one-time vault upgrade uses the same
  step.
- **Home, Recurring and Forecast open faster on a long history** (FIBR-0540)
- **The libraries finbreak is built with are updated** (FIBR-0560)
  This covers the window toolkit, the PDF reader and the encryption library. The
  PDF one carries security fixes.
- **Restoring a backup advises you on the new master password** (FIBR-0505)
  It shows the same advice as when you create a vault. It never refuses a
  password.

- **finbreak asks before a restore deletes an older vault** (FIBR-0576)
  Each restore keeps a safety copy of the vault it replaces, and the next
  restore deletes the copy before it. That older copy can be your original
  vault. finbreak now asks first and names the folder to copy if you want to
  keep it. It asks too when an update kept a copy of your vault (FIBR-0577).

- **finbreak says what it did about a restore that was cut short** (FIBR-0580)
  The unlock screen now tells you which vault is there and which master password
  opens it.

### Fixed

- **Windows: a restored backup always opens** (FIBR-0594)
  About one restore in 256 put back a vault with its last page damaged. The
  backup itself was fine, so restoring it again worked. The same fault could put
  off the one-time upgrade of an older vault until the next unlock.
- **Windows: starting finbreak twice at once opens one window** (FIBR-0590)
  Two copies started at the same moment could both open your vault.
- **The main screen opens with a screen reader running** (FIBR-0591)
  On Windows, an accessibility tool could stop it appearing after sign-in.
- **One absurdly large amount no longer stops a CSV import** (FIBR-0589)
  finbreak lists that row as an error and imports the rest.
- **Clearer messages when a vault or backup is damaged** (FIBR-0587, FIBR-0588)
  A vault or backup cut short is called damaged, not a wrong password. A failed
  vault upgrade no longer tells you to restore a backup when your vault is fine.

- **Counts, chart dates and lists follow your language** (FIBR-0489, FIBR-0507)
  Counts use your language's digits and word forms. The 12-month chart shows
  month names you can read instead of a cut-off "2025-…". Accounts and
  categories sort alphabetically, accents included. Messages that were still in
  English are translated in all five languages.

- **Small fixes to repeating payments and categories** (FIBR-0503)
  A repeating payment is found even if its stored dates mix two formats, and a
  category whose parent is missing no longer stops you choosing the others.

- **Chart labels stay readable when you switch theme** (FIBR-0573)
  Charts on Home and Forecast kept the old theme's label colour until redrawn.

- **Fewer false spending alerts, and clearer reports** (FIBR-0504)
  A month holding only transfers or income no longer counts as a month you spent
  nothing. The PDF report says "Uncategorised" instead of leaving the category
  blank, and the export window shows an "&" in an account name. Dashboard totals
  now add up even if the stored categories are damaged.

- **The Accounts screen shows an account's own currency** (FIBR-0492)
  An account holding a currency code or type finbreak does not offer showed the
  last account's, and Update could save that. Showing account numbers no
  longer unlocks the currency of an account in use.

- **Several screens no longer fail if the vault locks as they refresh**
  (FIBR-0506) Categories, Recurring, Statements and Transfers were affected. A
  category or account that cannot be deleted now says so before asking you to
  confirm.

- **A damaged backup can no longer replace your vault** (FIBR-0587)
  finbreak said "Backup restored", but the vault it had put in place would not
  open. It now checks the backup first, refuses a damaged one and changes
  nothing. The older vault was kept beside it, so it was not lost.

- **Damage and disk trouble are told apart in more places** (FIBR-0588)
  A damaged vault from an older version no longer blames your password, and an
  upgrade that a damaged file stops now says so.

- **A full or failing disk no longer looks like a damaged vault** (FIBR-0581)
  Unlocking then could say the vault was damaged, treat the right password as
  wrong, or show an unexpected error. It now names the disk, or another
  program that is holding the vault.

- **finbreak no longer offers an old copy over a good vault** (FIBR-0583)
  If an upgrade was cut short and the computer then ran short of memory,
  finbreak could mistake that for damage and offer to put the older copy back.
  It now checks the file itself before it calls it damaged.

- **Settings comes back when a password check cannot run** (FIBR-0582)
  Removing the recovery code or changing the hint while short of memory showed
  an unexpected error, and Settings stayed closed. finbreak now says why.

- **Checking or restoring a backup while short of memory says so** (FIBR-0584)
  finbreak said the file was not a backup, or that the password was wrong.

- **The dashboard follows the period you pick, even if it cannot save it** (FIBR-0585)
  It kept the old period's figures under the new name. It now shows the right
  figures and says the choice will not be remembered.

- **Unlocking while the computer is short of memory now says so** (FIBR-0571)
  finbreak could show an unexpected error, say the vault was damaged, or, for a
  vault from an older version, treat the right password as wrong and make you
  wait. It now names the memory and lets you try again at once.

- **The wait after a wrong password is no longer cut short** (FIBR-0551)
  When changing your recovery code or password hint, the time finbreak spent
  checking a wrong password counted towards the wait that follows it. On a slow
  computer there was no wait at all.

- **A file left by a crash no longer damages a restored vault** (FIBR-0578)
  finbreak left SQLite's `-journal` file beside the vault it restored.

- **Starting finbreak twice at once is safe during a repair** (FIBR-0579)
  Both copies could repair the same broken-off restore. The second now steps
  aside first.

- **Password advice is shown in your language** (FIBR-0505)
  The advice about a new master password was always in English.

- **Settings are saved together or not at all** (FIBR-0505)
  If the disk failed half-way through a save, finbreak kept some of the changes
  and said none were saved.

- **The wait after a wrong password behaves on the unlock screen** (FIBR-0505)
  It now holds the recovery code button too, its message goes away when the wait
  ends, and it no longer unlocks the buttons while finbreak is still checking.
  A check refused during the wait is no longer titled "Wrong password".

- **Your old vault survives a restore that goes wrong more than once** (FIBR-0575)
  If a restore broke off and finbreak then also failed to put your old vault
  back when it next started, a later start could replace it with an older copy
  or lose your latest changes. finbreak now keeps every file it needs and
  tries again at each start, and it sets files aside instead of deleting them.
  This also repairs a recovery that version 1.1.0 left half-done. A first restore cut short by a crash is now
  finished at the next start, where finbreak used to refuse to open. A disk
  error during a restore no longer tells you to check your password, and
  finbreak no longer advises deleting a vault file it cannot use.

- **A restore that breaks off part-way puts your old vault back at once** (FIBR-0570)
  If a disk error stopped a restore half-way, finbreak said nothing had
  changed, but your old vault was left only in its safety copy, and Cancel
  offered to create a new vault. The old vault is now put back straight
  away. If the disk will not allow even that, finbreak tells you where the
  safety copy is and closes, and tries again the next time it starts.

- **Backup messages show the normal mouse pointer** (FIBR-0572)
  A failed backup, restore or PDF export showed its message under the "busy"
  pointer. "Backup restored" now also stays in the status bar, instead of
  being replaced at once by "Unlocked".

- **Closing finbreak while it checks for updates always closes it** (FIBR-0574)
  If the check found an update just as you closed the window, the update
  question opened anyway and kept finbreak running until you answered it.

- **Closing finbreak during an update no longer crashes it, and an update always restarts** (FIBR-0567, FIBR-0568)
  If finbreak locked itself during an update download and you started the
  update again, closing the window while the first download was still running
  crashed the app. Locking now stops that first download. An update could also
  install without restarting finbreak, when its folder or file name held
  unusual characters. The new program is now saved fully to disk before it
  replaces the old one, which guards against a power cut leaving half of it.

- **Running short of memory right after a restore no longer risks your old vault** (FIBR-0566)
  If finbreak could not open the vault it had just restored, or tidy up
  after it, the restore window stayed open, and pressing Restore again
  deleted the safety copy of your original vault. The window now closes as
  soon as the restore is done. If the vault cannot be opened yet, finbreak
  says the backup was restored and takes you to the unlock screen. Saving a
  backup without enough memory now says so instead of stopping with an error.

- **Update problems are matched to the right update and the right cause** (FIBR-0550)
  If finbreak locked itself during an update download and you started the
  update again, the first download could install itself, or close the new
  update window. It is now ignored. When an update could not be installed,
  the "Downloading…" window stayed up and blocked the app; it now closes. A disk that fills up as a download is
  saved is reported as a full disk, not a lost connection. A leftover file
  that cannot be deleted no longer hides why an update failed.

- **A backup whose password check needs more memory than is free says so** (FIBR-0565)
  Checking or restoring such a backup stopped with an error. finbreak now
  says memory is short and asks you to close other programs, and nothing on
  disk is changed.

- **Checking a backup with damaged security settings says so** (FIBR-0549)
  A backup whose settings file held an absurdly long number made Verify
  backup stop with an error. It now says the backup's security settings are
  unreadable.

- **Two copies of finbreak saving the key file at once can no longer damage it** (FIBR-0544)
  Each save of the key file, the rollback copy and a saved recovery code now
  goes through its own temporary file, so two saves at the same moment can no
  longer mix their bytes. A temporary file left by a crash is removed by the
  next save, by a finished upgrade and by "Start over".

- **Importing several files behaves when one is declined, stopped or fails** (FIBR-0548, FIBR-0502)
  Skipping a file that needs its columns set, or one stopped by the memory
  limit, no longer makes every later file in the batch hit that limit too.
  The limit now counts the memory a file really takes. A file whose
  transactions were saved is no longer reported "Not imported" when an
  error stops the rest of the batch, and no file is read twice. Creating an
  account from the batch screen now warns, as the single-file import does,
  when later statements will not file themselves into it. Choosing another
  statement in an OFX file that cannot be shown no longer leaves the
  previous statement on screen. The closing-balance warning no longer holds
  up the rest of the app while it is open.

- **Damaged backups, odd security settings and interrupted steps give the right answer** (FIBR-0499)
  Checking or restoring a damaged backup, or one cut short while it was
  read, now gives a message instead of stopping with an error. The check
  screen clears its last verdict when you pick another file or type another
  password. A vault with no recovery code now says so on the recovery route
  instead of counting a wrong attempt. Security settings Argon2id cannot run
  are reported as damaged. And the safety copy of an older vault is no longer
  lost if the disk fills while it is being refreshed.

- **A computer set to Chinese in Singapore opens finbreak in Simplified Chinese** (FIBR-0485)
  It opened in English before. Taiwan and Hong Kong use Traditional
  Chinese, which finbreak does not have yet, so they still open in English.

- **Quitting, locking and Reset layout behave in rare cases** (FIBR-0498, FIBR-0491)
  Quitting while finbreak was checking your password could crash it. Locking
  while you were choosing a new password could make the recovery code offer
  appear at a later unlock. On KDE, Reset layout could stop part-way if a
  temporary file could not be created.

- **A full disk during an update download is named as such** (FIBR-0500)
  finbreak said the connection had dropped. The download time limit now counts
  the time spent connecting, and on Windows a full disk can no longer leave
  the update window stuck.

### Security

- **Secrets are harder to see or leave behind** (FIBR-0497)
  The recovery code box on the unlock screen hides what you type. PDF reports
  and CSV error messages show only the last four digits of long numbers, such
  as account numbers. The password check when you change your recovery code or
  password hint now slows down guessing, as unlocking does. A value copied just
  as finbreak locks is still cleared from the clipboard.

- **Keys and previews are cleared more thoroughly** (FIBR-0496)
  finbreak no longer makes a copy of your key that it cannot wipe. Locking
  now forgets the statement you were previewing.

- **Update notes are shown as text only** (FIBR-0493). An image link in a
  release's notes used to make finbreak read that file when it offered the
  update; on Windows that could be a network share. Images are now left out,
  and text such as `<account>` shows as written instead of vanishing.
- **A Windows update installs from a folder with a curly quote in its name**
  (FIBR-0493). A folder such as `Bob’s files` used to break the installer
  script, so finbreak closed and did not come back.
- **Account names in the Accounts screen's questions and the import wizard's
  "Already imported" question show exactly as typed** (FIBR-0493). A name
  containing text such as `<b>` was drawn as formatting.
- **Every limit on how much of an imported file finbreak reads is now
  enforced** (FIBR-0494). A small PDF built to expand hugely, or to show
  millions of letters, is refused instead of using gigabytes of memory. A CSV
  of more than 100,000 rows is refused, as the security model promised. A
  batch import stops once its waiting files hold 256 MiB. Picking a named pipe
  or a device no longer freezes the app.
- **Specially built PDFs can no longer get past those limits** (FIBR-0545).
  A PDF built to slip around the size checks of the last change, or to draw
  millions of shapes instead of letters, is now refused before it can use up
  memory.
- **A PDF with a specially built font is refused too** (FIBR-0562). A tiny
  font can ask the reader to set up billions of characters, which used to
  freeze finbreak or use up its memory.

## [1.1.0] - 2026-11-18

**Theme:** Localisation.

### Added

- **A Language choice in Settings** (FIBR-0017, FIBR-0129, FIBR-0209).
  finbreak opens in your computer's language when it has a translation for
  it, and in English otherwise. Choosing a language in Settings changes
  every screen at once, with no restart. finbreak comes in Arabic, Chinese
  (Simplified), French, Hindi and Spanish as well as English (FIBR-0473).
  These five were translated by AI, and the list marks each one
  "machine-translated" until a native speaker has checked it. In Arabic the
  screens read right to left.
- **A warning when you pick a statement file you've already imported**
  (FIBR-0088). finbreak says when you imported it, into which account and
  for which period, and asks whether to import it again — before it reads
  the file or asks for a PDF's password. For an OFX file holding several
  accounts' statements, it says how many of them you have imported so far.
  Importing it again adds nothing you already have. A renamed copy is still
  recognised; files imported before this version are not.
- **Hints when you add a transaction by hand** (FIBR-0049). Under Amount:
  money in is a plain number, and money out starts with a minus sign. Under
  Description: what it was for — the shop, the bill, or who paid you.
- **A Bank box on each account** (FIBR-0283). Type the bank an account is at,
  or pick one finbreak suggests. The Accounts screen shows it in its own
  column, and the import account choosers and a PDF report's account names
  show it in brackets after the name, so accounts at two banks are easy to
  tell apart. It is optional: accounts you already have start with no bank.

### Changed

- **Importing a Standard Bank statement checks the account's bank too**
  (FIBR-0284). An account you recorded at a different bank is no longer
  picked just because its number matches. If only another bank's accounts
  carry the number, finbreak says so, picks nothing, and offers to create
  the account with Standard Bank already filled in. Accounts with no bank
  recorded keep matching as before.
- **While you import a statement, the buttons that would leave it are
  greyed out** (FIBR-0072). The other screens and Settings come back when
  the import ends, so the file and the column choices you made cannot be
  thrown away by accident. Lock still works.
- **An unexpected error no longer says finbreak cannot continue**
  (FIBR-0472). Some errors, such as one that stops a batch import, leave
  finbreak working. The message now names the error and says to close and
  reopen finbreak if it stops working.
- **Importing a large PDF statement no longer freezes the window**
  (FIBR-0104, FIBR-0468). The statement is read in the background while
  a "Reading the statement…" bar shows. Importing several files at once
  reads each PDF in the background too.
- **A PDF statement from a bank other than Standard Bank imports faster**
  (FIBR-0470). finbreak used to read the file's pages twice: once to check
  for a Standard Bank statement, and again to find its table. It now reads
  them once.
- **Error messages are ready to be translated** (FIBR-0425, FIBR-0434).
  They read as before in English, with two exceptions. A file finbreak
  cannot open says "couldn't read this file" rather than the system's own
  wording. A large number in a message is grouped, as in 100,000.

### Fixed

- **A failed "Start over" no longer suggests nothing changed** (FIBR-0484).
  The message said "nothing has changed for certain", which reads as a
  promise that the vault is untouched. It can be partly erased, so the
  message now says so.
- **A failed update on Windows no longer deletes finbreak** (FIBR-0469)
  If another program, such as a virus scanner, held the downloaded
  update open, the update could delete the old program and then the
  new one. Now the old program stays in place when the swap fails.
  The installed copy runs the swap, so this protects updates made from
  this version onward.
- **A Standard Bank home-loan repayment now shows as money in**
  (FIBR-0467). A home-loan PDF statement used to import a repayment as
  money out and a fee as money in. So finbreak never offered to link a
  repayment to the payment from your current account, and counted it
  as spending twice. Repayments now import as money in and fees as
  money out. Loan rows already in your vault are corrected once, the
  first time you unlock it after upgrading.
  - Your totals change: a repayment stops counting as spending on the
    loan account, and loan fees and interest now count as spending.
    Once you link a repayment as a transfer, it leaves the totals.
  - A transfer you already linked to a corrected loan row is unlinked,
    because its two sides no longer match. finbreak suggests it again.
  - A repeating loan payment you already decided on shows once more
    under Suggested.
  - The correction finds a home-loan statement by its account's type,
    so it can miss one: for example, one imported into an account not
    typed "Home loan", or with a version before 0.1.18. If a loan
    statement's amounts look the wrong way round after upgrading,
    delete that statement under Statements and import it again.
- **Importing a folder of statements no longer offers to create an
  account it should not** (FIBR-0474). The account chooser on the review
  screen offered "Create a new account…" on every statement that printed
  an account number. That included a partly hidden number, which was
  then saved as the account's number, and a number you already have,
  which made a second account. Now it offers to create one only when no
  account has that number, or only an account at another bank does.
- **Creating an account during a folder import files the other
  statements for it** (FIBR-0482). After you created an account from one
  statement, the others printing the same number still offered to create
  it again, and each would have made another account on that number.
  They now go to the new account.
- **A Standard Bank transaction described like "closing balance
  transfer" no longer stands in for the statement's closing balance**
  (FIBR-0475). finbreak checks each statement against the closing balance
  printed on it, and it read that figure from the first line mentioning a
  closing balance, even a transaction. That could refuse a good statement,
  or let a home-loan statement with missing rows at the end through the
  check. It now ignores transaction lines when looking for the figure.

- **A failed preview of the second statement in an OFX file no longer
  leaves the first one ready to import** (FIBR-0478). The account had
  already switched to the second statement's, so Import would have put
  the first statement's rows there. Import now stays off until a preview
  succeeds.
- **An account name is shown as typed on the import screen** (FIBR-0480).
  A name containing text such as `<b>` was displayed as formatting
  after you created the account during an import. Error messages there
  are shown as plain text too.

### Security

- **A crafted Standard Bank PDF can no longer stall an import with one
  very long line** (FIBR-0476). Two checks re-read such a line once for
  every character in it, so a line of tens of thousands of characters
  kept the import busy for many seconds. Both now read it once. What
  they accept is unchanged.
- **Locking while the import file picker is open no longer reads the
  chosen file** (FIBR-0477). If finbreak locked itself while you were
  choosing a statement, closing the picker still loaded that file into
  the import screen the lock had just cleared. It now stops there.

## [1.0.4] - 2026-11-08

**Theme:** Remembered statement passwords follow the right account, and are saved more safely.

### Changed

- **A remembered statement password works whichever account you pick** (FIBR-0274)
  When a locked PDF's rows went to a different account than the one picked
  first, its remembered password moved there, and next month's import asked
  for it again. The import now tries each remembered password once before
  asking. A password you ask it to remember now replaces an older one on the
  account the rows go to, instead of being dropped.

### Security

- **A statement password you ask to remember is saved only when the import finishes** (FIBR-0465)
  The import used to save it as soon as the PDF opened, to the account picked
  first. It kept that account's old password in memory too, to put back later.
  If the app locked itself mid-import, the new password could be left on the
  wrong account. Now it holds one password and saves it at the end, to the
  account the rows go to. Leaving the import any other way saves nothing.

## [1.0.3] - 2026-11-04

**Theme:** Faster reports and transfers, and locking forgets more.

### Changed

- **A PDF report of one period reads only that period** (FIBR-0459)
  The report used to load every transaction in the vault before keeping the
  period's rows. A one-month report of a many-year vault is now faster.

- **The Transfers tab and statement deletes stay fast as transfers build up** (FIBR-0147)
  The check for "is this transaction already in a confirmed transfer?" read
  the whole list of transfers each time. A new database index answers it
  directly. Your vault upgrades itself the first time this version opens it.

### Fixed

- **Locking now also forgets the Transactions date range** (FIBR-0456)
  The two date pickers above the transaction list start at your first and last
  transaction dates. Locking cleared what they showed but kept the dates in
  memory. They are now reset too.

## [1.0.2] - 2026-10-29

**Theme:** Security updates and a faster app.

### Changed

- **finbreak starts faster on Linux** (FIBR-0099)
  The AppImage no longer unpacks the whole app into a temporary folder
  every time it starts. A start took about 1.5 seconds and now takes
  about 0.8 seconds (measured on the developer's machine).

- **The Transactions tab opens quickly however long your history is** (FIBR-0097)
  The list now draws only the rows on screen. With 20,000 transactions,
  opening the tab took about 1.3 seconds and now takes about 0.1 seconds
  (measured on the developer's machine). The list looks and sorts exactly
  as before.

### Removed

- **The Flatpak build recipe is gone — finbreak will not be listed on Flathub** (FIBR-0452)
  Version 0.1.17 said a Flathub listing would follow. That plan was dropped,
  and the Flatpak recipe has now been removed. On Linux, install finbreak
  from the AppImage or the openSUSE Build Service packages (RPM/deb).

### Security

- **Two bundled libraries are updated to versions with their security fixes** (FIBR-0455)
  Version 1.0.1 shipped pillow 12.3.0, an image library, and certifi
  2026.7.22, the list of trusted website certificates. Security warnings
  were published for both after 1.0.1 came out. This release bundles
  pillow 13.0.0 or later and certifi 2026.10.19 or later. The certifi fix
  matters for the optional update check: it no longer trusts certificates
  from a certificate authority whose keys were stolen. Updates were
  already safe, because finbreak checks each downloaded update against
  its own signing key.

## [1.0.1] - 2026-10-10

**Theme:** Windows updates fixed.

### Fixed

- **On Windows, "Update now" installs the update and reopens finbreak** (FIBR-0444)
  Since 0.1.10, clicking "Update now" on Windows downloaded the update, closed
  finbreak, and then did nothing: the small helper that swaps in the new
  version was shut down by Windows before it could start. It now starts
  correctly. **If you use finbreak on Windows and have 0.1.10 to 1.0.0,
  download this release by hand once** and replace your old `.exe` with it.
  The in-app update cannot fix itself, because the old version runs the
  update. Updates started from this release on use the fixed helper. Your
  data was never touched.
- **Leftover download files from failed Windows updates are removed** (FIBR-0445)
  Each failed update left a file named `finbreak-update-` followed by eight
  letters and digits next to `finbreak.exe`. When finbreak starts, it now
  deletes such files from its own folder once they are over an hour old. It
  touches no other file.
- **Installing finbreak on Fedora no longer reports "Transaction failed"** (FIBR-0443)
  The app always installed and ran, but the package's after-install step
  called commands Fedora 44 no longer has, so the installer said it had
  failed. The step is gone; Fedora and openSUSE refresh the menu and icons
  themselves. The 1.0.0 Fedora package was rebuilt with this fix. Upgrading
  from an earlier Fedora package shows the message one last time, because
  the old package's own uninstall step still runs; the upgrade completes.

## [1.0.0] - 2026-10-08

**Theme:** The 1.0 gate.

### Changed

- **When an OFX file holds several accounts, the chooser names each account's type in words (for example "Savings") instead of the bank's code** (FIBR-0408)

- **Importing several statements with the same layout asks about the columns once, even if you do not name the layout** (FIBR-0389)
  The "Save this layout as…" field is optional, but leaving it blank
  meant every file with the same columns was asked about again. Your
  answer now applies to every file in the same import whose column
  headings are exactly the same. Naming the layout still saves it for
  next time.

- **PDF reports are always exported on a light page** (FIBR-0217)
  The Light/Dark choice in the export dialog is gone and every report
  now prints on a light page. Dark reports had an unreadable page number
  — black on a nearly-black background — and the only ways to fix it
  were to rebuild how pages are laid out, which broke the report twice
  when tried, or to drop page numbers entirely. Light was already the
  default, so most exports look exactly as they did.

### Fixed

- **On a Linux computer missing a few common display libraries, finbreak's window now opens under X11; the AppImage and the Linux packages carry those libraries themselves.** (FIBR-0430)

- **Checking a backup now uses disk space in finbreak's own folder instead of your computer's memory on some Linux systems.** (FIBR-0441)

- **Moving a statement to another account no longer leaves a money transfer with both sides in one account and its amounts missing from your totals.** (FIBR-0438)
  Such a transfer is unlinked during the move, and the status bar says
  how many were.

- **A mistyped time zone in Settings or at first run is now refused with a message, instead of quietly switching to your computer's zone.** (FIBR-0435)

- **Dates with month names, and AM/PM, now follow your computer's language instead of always appearing in English.** (FIBR-0437)

- **Restoring a backup onto a full disk now says there isn't enough disk space, instead of telling you to check the file and the backup password.** (FIBR-0436)

- **Saving a backup can no longer delete a file of yours that happens to share the backup's name plus ".tmp".** (FIBR-0436)

- **Ctrl+Q now quits finbreak from the password screen and the first-run screen, not only once you are unlocked.** (FIBR-0431)

- **A password you ask a batch import to remember is now saved only when that statement is actually imported.** (FIBR-0427)
  Cancelling before the import no longer keeps it, and a statement you
  move to another account saves it only to the account it lands in.

- **A Standard Bank statement row dated just before the statement period no longer pushes that row, and every row after it, into the following year.** (FIBR-0424)
  Each row now takes the year that places it within a month of the
  statement's own dates. A statement whose dates cannot be placed is
  refused, with a pointer to the bank's CSV or OFX export.

- **The offer to restore the copy kept from before an update now says when that copy was taken** (FIBR-0423)
  If a vault upgrade was interrupted, finbreak can offer to bring back
  the copy it kept beforehand. That copy can be weeks old, and the
  offer now shows its date and says that anything added or changed
  since then would be lost, so you can choose a newer backup instead.

- **When a PDF statement's password is wrong, the password window now says so when it asks again** (FIBR-0408)

- **After creating an account during an import, the import screen now shows what it stored, including the warning when the account has no number** (FIBR-0408)


- **finbreak no longer crashes on a computer whose time-zone setting names a zone that doesn't exist; it uses the computer's local time instead** (FIBR-0406)

- **A restore that succeeded is no longer reported as failed when finbreak can't tidy away its temporary folder afterwards** (FIBR-0404)

- **Choosing the vault file itself as a backup's destination now says so, instead of claiming the vault is too large to back up** (FIBR-0404)

- **In languages with their own digits, such as Arabic or Persian, amounts now show the cents in those digits too instead of mixing in Western digits** (FIBR-0398)

- **The dashboard and Forecast tab no longer keep each old chart in memory every time they refresh** (FIBR-0397)

- **If Settings can't be saved (for example on a full disk), finbreak now says so and keeps Settings open instead of crashing** (FIBR-0395)

- **The vault-creation, recovery-code and new-password screens now explain problems in plain, translatable words instead of quoting technical error text** (FIBR-0395)

- **When an update can't be installed, the message now says why in plain words (not enough disk space, or no permission to replace the file) instead of a raw technical error** (FIBR-0394)

- **Restoring a backup now clears the old password hint and any failed-unlock wait, since the restore sets a new master password** (FIBR-0394)

- **After locking and unlocking, finbreak returns you to the tab you were using, not the one it opened on** (FIBR-0394)

- **If finbreak locks itself while the save window is open during a PDF or backup export, the export now stops quietly instead of showing a "choose another location" error over the lock screen** (FIBR-0394)

- **Help → Check for updates started from the locked screen now tells you the result, instead of saying nothing when you are up to date or the check fails** (FIBR-0394)

- **A category name containing characters like < or & is shown exactly as typed in the dashboard and PDF pie charts, never read as formatting** (FIBR-0393)

- **Years in the PDF report and the month summary, and the numbers on chart axes, now use your language's own digits and separators** (FIBR-0393)

- **The Export report window no longer shows empty "Month" and "Year" labels when the chosen period does not use them** (FIBR-0393)

- **The dashboard drill-down no longer counts a spending group twice when a restored or damaged vault holds a transaction filed on a top-level type** (FIBR-0391)

- **Correction to the 0.1.23 notes: there is no dark PDF export** (FIBR-0390)
  The 0.1.23 notes said the trend chart's labels became readable "on
  the dark theme and in a dark PDF export". The PDF report is always
  printed on a light page, so only the on-screen dark themes were
  affected. Nothing changed in the app; this corrects the note.

- **A statement with separate Withdrawal and Deposit columns now previews without adjusting the form** (FIBR-0389)
  The import wizard recognised the two columns but left "Amount style"
  on "Single amount column", so Preview showed a "mapped to more than one
  role" error until you changed it by hand. It now picks the separate
  debit / credit style itself.

- **Two accounts or categories whose names differ only in spacing can no longer both exist** (FIBR-0389)
  "Cafe float" and "Cafe  float" (with a doubled or no-break space)
  look the same on screen, but both were accepted. Extra spaces inside a
  name now count as one when finbreak checks for duplicates. The name is
  still stored exactly as you typed it.

- **Pressing Esc during an update download no longer leads to a surprise restart** (FIBR-0367)
  Esc or the window's close button hid the update window while it was
  downloading, and finbreak then restarted into the new version with no
  warning. The window now stays open until the update installs. Before the
  download starts, Esc or close means "Later".

- **A failed update now says whether the download dropped or the file failed its security check** (FIBR-0367)
  Both used to show the same "could not be installed" message. A download
  that did not finish now says so and suggests trying again. A file that
  fails its signature check now says it was deleted and may have been
  damaged or tampered with.

- **A restore finbreak could not undo now says what happened and not to delete anything** (FIBR-0367)
  If a restore was interrupted and finbreak could not put your previous data
  back (for example, the folder was read-only), it used to say the vault was
  "incomplete or corrupt" and suggest removing files to start over. It now
  says a restore was interrupted, shows the folder holding your previous
  data, asks you not to delete those files, and explains that restarting
  once the folder can be written finishes the repair.

- **Alert text and the password hint are shown exactly as written**
  A merchant name from a bank statement, or a password hint,
  containing something that looked like web formatting (such as
  `<b>`) was drawn as formatting instead of as text. The alerts
  list, its Dismiss tooltip and the unlock screen's hint now always
  show the text as it is. (FIBR-0367)

- **Saving a new recovery code can no longer leave you with a saved code that does not work.** (FIBR-0367)
  "Save to a file" comes before choosing Keep or Decline. Saving and
  then declining left the file holding a code that opens nothing — and
  when replacing a code, that file could be the one holding the code
  that still works. Declining after a save now asks first, and "Keep
  the new code" makes the saved file the working one. The suggested
  file name carries the date, and a save that fails part-way leaves
  the old file as it was.

- **A settings save that fails during setup no longer loses your recovery code** (FIBR-0367)
  If finbreak created your vault but then could not save your date,
  time or amount display choices (for example, a full disk), it said
  the vault could not be created, never showed the recovery code, and
  refused to try again. Now setup finishes, the recovery code is shown,
  and a status-bar note says the display settings fell back to their
  defaults and can be set again in Settings.

- **A security check that cannot run is no longer reported as a wrong password.**
  If the unlock check itself failed, for example because the computer
  was short of memory, finbreak said to check your password and made you
  wait longer after each try. It now says what happened, records it in
  the log, and does not count it against you. (FIBR-0367)

- **A damaged security-settings file found after the password is checked is reported, not a crash.**
  If an interrupted vault upgrade left that file unreadable, the unlock
  screen hit an unhandled error instead of saying what was wrong. It now
  shows the same message as when the file is damaged before unlocking,
  and does not count it as a wrong password. (FIBR-0367)

- **Closing finbreak while a slow update check is still running no longer ends in a crash report.** (FIBR-0367)
  It now waits a few seconds for the check, then closes cleanly
  without it. (Full audit 2026-09-27, row 28.)

- **Opening finbreak twice right after a crash no longer risks two copies running on the same vault.** (FIBR-0367)
  The second launch now waits the moment it takes the first to finish
  starting, then hands over to it. (Full audit 2026-09-27, row 27.)

- **If the system cannot say where finbreak should keep its data, finbreak now says so instead of using the folder it was started from.** (FIBR-0367)
  Before, it could create the vault there and lock that folder's
  permissions down. (Full audit 2026-09-27, row 26.)

- **finbreak no longer risks crashing just after you unlock or create a vault on a busy computer.** (FIBR-0374)
  The password check runs in the background. The screen could close in
  the split second before that background work had fully finished, and
  Qt then stopped the whole app. It now waits out that moment.

- **A damaged recovery-code record no longer locks you out with the right master password** (FIBR-0367)
  If the recovery-code entry in the vault's settings file was damaged in
  certain ways, finbreak refused to open the vault even with the correct
  master password. Now only the recovery code stops working, your password
  opens the vault as normal, and the damaged entry is left as it was.

- **Restoring a backup can no longer delete the safety copy of the vault it replaced** (FIBR-0367)
  When you restore a backup, finbreak keeps a copy of the vault it replaced
  and tidies away older copies. If the computer's clock had been set back,
  or a restore was retried after an interrupted one, the tidy-up could
  delete the copy you would need to undo the restore. It now always keeps
  the copy that restore made, and keeps your original vault when the only
  newer copy is a leftover from the interrupted attempt.

- **A damaged or tampered backup file is refused with a message, never a crash** (FIBR-0367)
  Three kinds of broken backup file could close the restore or verify
  window instead of explaining the problem: a settings value of the wrong
  type, a zip entry marked as password-protected, and a vault with an empty
  version record. Each is now refused with a clear message, and your
  current vault is left untouched.

- **Standard Bank PDF imports no longer lose transactions silently** (FIBR-0367)
  Three things could make a Standard Bank PDF statement import short with
  no warning: a transaction described as, say, "CLOSING BALANCE TRANSFER"
  ended the page early; one mentioning a PO Box was taken for the bank's
  letterhead; and a page whose opening balance did not match the page
  before went unchecked. Those two kinds of transaction now import, and a
  mismatched page refuses the statement so you can use your bank's CSV or
  OFX export instead.

- **An OFX file whose balance is "Infinity" no longer crashes the import** (FIBR-0367)
  A damaged or deliberately odd OFX file giving its closing balance as
  Infinity or NaN could close the import wizard or end a batch import.
  It is now refused with a message, like any other unusable file.

- **A CSV with an unclosed quote no longer loses transactions silently** (FIBR-0367)
  A stray quote mark could make one line of a CSV statement swallow the
  lines after it, so those transactions disappeared without a warning.
  The import preview now flags the row, and a file whose quote is never
  closed at all is refused with a message.

- **Renaming a deeply nested category no longer moves it** (FIBR-0367)
  A category sitting deeper than the three levels finbreak lets you create,
  or a sub-category with its own children, was quietly moved under a Type
  when you only renamed it. "Move under…" now always lists where the
  category already is, so leaving it alone keeps it in place.

- **No false spending-spike alerts while you have few months imported** (FIBR-0367)
  A month with no statements imported counted as a month of zero
  spending, so with only a couple of months in the vault an ordinary
  month looked like a spike. Months with no data are now left out of
  the average.

- **Amounts with an impossible fraction of a cent are refused, not rounded** (FIBR-0367)

- **A cancelled batch import no longer leaves its 'amounts are reversed' tick behind** (FIBR-0367)
  Importing a single file after cancelling a batch could start the
  column-matching page with the batch's settings still set, which
  would flip the sign of every amount.

- **PDF reports show negative amounts the way you chose in Settings** (FIBR-0367)
  Brackets or a minus sign, as on screen; the PDF always used a
  minus sign.

- **Month-end debit orders stay on month-end in the forecast** (FIBR-0367)
  A payment due on the 31st that was last seen in a shorter month
  (Feb 28, Apr 30) was projected a day or more early for every month
  after. The forecast and the missed-payment alert now follow the day
  the payment really aims at.

- **New-transaction and date-filter defaults use your chosen time zone** (FIBR-0367)
  The Add-transaction dialog, the Transactions date filter and the
  import period fallback started on the computer's date instead of the
  date in the time zone set in Settings.

- **Links opened from the Linux AppImage no longer risk failing silently** (FIBR-0364)
  Programs the app starts, such as the helper that opens a web link, now
  run with the system's libraries instead of the ones bundled inside
  finbreak. On some Linux systems those bundled libraries crashed the
  helper before it could open anything.

- **The Forecast tab no longer says you have no confirmed recurring items when you do** (FIBR-0359)
  When confirmed items exist but none falls due before the forecast's end
  date, the tab now says nothing confirmed falls due by that date.

- **A vault settings file hand-edited to an impossible key-strength value now gets a clear refusal at unlock instead of an unhandled error** (FIBR-0341)

- **The Linux AppImage no longer crashes on the first keystroke** (FIBR-0208)
  It carried its own copy of a keyboard library while relying on your
  system for that library's other half, and the mismatched pair could
  segfault as soon as you typed. It now uses your system's copy of both,
  which is what every AppImage is meant to do for this library. The
  crash is reproducible on 0.1.23 and gone on this build. The RPM and
  deb packages still carry the same arrangement and are fixed
  separately.

- **A saved PDF report now always covers the month its filename names.** (FIBR-0342)
  If you had pinned a timezone in Settings that differed from your computer's,
  an exported report could be named for one month and contain another month's
  figures. The filename and the report now resolve their period from the same
  clock — the one you pinned.

- **Recovering from an interrupted restore now survives a power cut.** (FIBR-0314)
  If a restore was interrupted, finbreak puts your original data back the next
  time it starts. That recovery is now flushed to disk, so losing power right
  after it cannot undo it.

- **A copied transaction is now cleared from the clipboard even if the vault locks first.** (FIBR-0316)
  Copy something from the transactions list, then let finbreak lock before
  the clipboard auto-clear was due, and the copied text used to stay on the
  clipboard for good. The clear now survives the lock and still happens.

### Security

- **The updater refuses an older version or another system's file dressed as a new release** (FIBR-0169)
  Someone able to post to the GitHub releases page, but without our
  signing key, could offer an older genuine finbreak as a new version, or
  the Windows file renamed for Linux, and the updater would install it.
  It now also checks the release's signed list of files and installs a
  download only if that list names it for the exact version and system
  being offered.

- **The updater can no longer overwrite another application's AppImage** (FIBR-0367)
  A finbreak installed from a package, or run from source, and started
  from inside another AppImage (such as a terminal or editor) took that
  program's file for its own, and "Update now" would have replaced it.
  The updater now acts only when finbreak itself is the running AppImage.

- **The recovery code can no longer be copied around its clipboard auto-clear.** (FIBR-0367)
  Selecting the code with the mouse or keyboard used to leave it in
  Linux's middle-click paste buffer, which nothing cleared, and Ctrl+C
  copied it without the timed clear. Now the code cannot be selected,
  and Ctrl+C works like the Copy button: the clipboard is wiped after
  the timeout.

- **Locking now clears every screen straight away, not only the tables.**
  The Home figures and charts, the Transfers and Recurring lists, account
  names in drop-downs, the Forecast note and a statement open in the
  import wizard stayed in memory until the locked window was finally
  torn down, which an open dialog could delay. They are now wiped at
  the moment of locking. (FIBR-0367)

- **Statement passwords typed during a batch import are forgotten when it ends** (FIBR-0367)
  A password you typed to open a locked PDF in one batch import stayed in
  memory after the batch was cancelled or finished, and was quietly tried
  on the next batch's files. It is now discarded. A batch of locked PDFs
  also now respects the import size limit after you answer a password.

- **The password hint now refuses your recovery code however you write it — without its last character, spaced out, or split across lines — not only the exact printed form** (FIBR-0308)

## [0.1.23] - 2026-09-07

### Added

- **A recovery code — a second way into your vault if you forget your master password** (FIBR-0019)
  Forgetting your master password used to mean losing everything.
  finbreak now shows you a recovery code once, when your vault is
  created: keep it somewhere safe and it can unlock your vault and let
  you choose a new password. You can decline it, or replace or remove it
  later from Settings. finbreak keeps no copy of the code, so losing
  both it and your password is still unrecoverable. Existing vaults are
  upgraded automatically the next time you unlock them — nothing to do,
  and a copy of the old vault is taken first and only removed once the
  upgrade has been checked. A vault upgraded this way cannot be opened
  by an older finbreak.

- **SECURITY.md and CODE_OF_CONDUCT.md, and a private channel to report a vulnerability** (FIBR-0237)
  There was no private way to report a security bug before this —
  GitHub's private advisory form was disabled on the repository, so
  the only channel was a public issue, which is the wrong place to
  put one. The form is now enabled and `SECURITY.md` points at it,
  alongside what to expect, which versions get fixes (the latest,
  no backports) and how to verify a signed release yourself.
  `CODE_OF_CONDUCT.md` is Contributor Covenant 2.1.

- **CSV import now guesses the column mapping from the file's own headers** (FIBR-0297)
  Importing a spreadsheet for the first time no longer starts with every
  dropdown pointing at the first column. Headers the file already spells
  out — Date, Description, Amount, and common wordings like Transaction
  Date, Details, Narrative, Withdrawal and Deposit — are matched up for
  you, ignoring case and punctuation. Anything not recognised is left for
  you to set, exactly as before, and every guess stays visible and
  changeable before you import.

### Changed

- **Batch import review no longer slows down as files are added** (FIBR-0327)
  Working out each row's File label re-examined the whole batch, so a long
  batch redrew slowly.

- **Schema v14 indexes transfer-candidate detection** (FIBR-0327)
  Finding transfer candidates had no index to work from, so the database built
  a throwaway one over every transaction each time the tab opened. Existing
  vaults upgrade in place on next unlock.

- **The time zone you pick in Settings now decides what "today" means, not just how dates look.** (FIBR-0327)
  Pinning a time zone used to change only how timestamps were displayed.
  What counted as "today" — for this month's spending, the alerts and the
  forecast — came from your computer's own clock. If you pinned
  Johannesburg and travelled, on the first of the month the two disagreed
  and a whole month of totals moved with you. The pin now wins. If you
  leave it on "System default", nothing changes.

### Fixed

- **You can no longer end up with two categories or accounts whose names look identical.** (FIBR-0328)
  Some accented characters can be typed two different ways that look
  exactly the same on screen. The duplicate-name check compared the
  underlying letters rather than what you see, so both were accepted and
  nothing on screen told them apart.

- **Your date format now reaches the Transfers, Recurring, Forecast and Alerts screens.** (FIBR-0328)
  They showed dates as 2026-01-05 whatever you had chosen in Settings,
  while the other screens obeyed you. They now match, they update as soon
  as you save the setting, and the Transfers and Recurring tables still
  sort by real date order rather than by the digits on the left.

- **A screen reader can now name every password and recovery-code box.** (FIBR-0328)
  The master password, the recovery code, the new password and its
  confirmation, and the import wizard's custom date-format box were
  announced as unnamed. Each had only placeholder text, which disappears
  as soon as you type.

- **The import wizard no longer crashes if the vault locks itself while you are partway through.** (FIBR-0327)
  finbreak locks the vault after a spell of inactivity. Several steps of
  the import wizard read the vault without expecting that, so leaving one
  open long enough and then carrying on could close the app instead of
  returning you to the unlock screen.

- **Two copies of finbreak can no longer open the same vault after a crash.** (FIBR-0327)
  If finbreak was killed rather than closed, it leaves a file behind that
  the next launch has to clear away. Two launches started together both
  cleared it and both carried on, so two windows ended up writing one
  encrypted vault. Only one of them now claims it; the other stands down.

- **The account picker no longer arrives with an account already chosen for a statement that has none.** (FIBR-0327)
  A row reading "— pick one —" now opens a picker saying the same, with
  OK held back until you choose. It used to open on whichever account
  came first, so confirming without touching it filed the statement
  against an account nobody picked.

- **The batch import review's Account column can be used without a mouse.** (FIBR-0327)
  Press Return on a statement's Account cell to open the destination
  picker. It answered only to a click before, so a keyboard-only user
  could not give any statement a destination and could not finish a
  batch import at all.

- **Adding or deleting a category no longer leaves the buttons active with nothing selected** (FIBR-0327)
  After adding, renaming or deleting a category the tree was rebuilt and nothing
  was selected — but Add, Update and Delete stayed available, as though the
  category you had been working on were still there. The same fix the Rules tab
  already had.

- **Cancelling a locked-PDF import no longer leaves the password on the wrong account** (FIBR-0321)
  Ticking "Remember this password" stored it straight away, against whichever
  account the file-picker happened to be showing — which is not necessarily the
  one the statement belongs to. If you then cancelled, or picked a different
  file, that password stayed there and the account's own remembered password was
  lost. Both now put things back as they were. An import that finishes still
  moves the password to the account the transactions landed on.

- **Importing several statements with the same layout now asks about the columns once** (FIBR-0319)
  If none of your saved layouts matched, finbreak asked you to describe the
  columns for every file in the batch — thirty spreadsheets from the same bank
  meant thirty identical questions. Now, once you have described the layout and
  given it a name, the rest of the batch uses it. Files with a genuinely
  different layout are still asked about.

- **The import preview shows amounts the way the rest of the app does** (FIBR-0327)
  It had no currency symbol, no thousands separators and ignored the
  negative-amount style -- on the last screen before an import you cannot undo.

- **A blocked recovery from an interrupted restore explains itself** (FIBR-0327)
  If the folder could not be written to, the app failed to start with a
  traceback. It now reports the vault state and leaves the saved copies intact
  so a later attempt still recovers.

- **A typed-in time zone is the one that gets saved** (FIBR-0327)
  Typing a zone the list does not offer showed the new zone in the field and
  quietly kept the old one -- and the pinned zone decides what counts as
  today, so dates near midnight could render on the wrong day.

- **Closing during an update check is safer** (FIBR-0327)
  A check or download still running at close could be cut off mid-flight, or
  finish afterwards and act on a window that had already gone.

- **A startup failure now says what went wrong instead of nothing at all** (FIBR-0327)
  Only one kind of problem was reported. Any other left the app doing nothing
  when you opened it, with no message and nothing to report.

- **Cutting a release refuses an unpushed version bump** (FIBR-0327)
  The tag is created on GitHub, so an unpushed bump tagged the previous
  commit and attached downloads built from a version the tag did not name.

- **A part-published release now reports itself instead of going quiet** (FIBR-0327)
  When an upload failed midway the release scripts stopped before the check
  that would have said which downloads were missing -- which is how v0.1.21
  went out with a signature file whose subject was gone.

- **A dropped download says so instead of raising the tamper alarm** (FIBR-0327)
  A download cut short by the network was reported as a failed signature
  check, which is the warning reserved for a file that has been altered.

- **Self-update works from a folder whose name contains an apostrophe** (FIBR-0327)
  On Linux the app closed and never reopened. Nothing about the running
  version could reveal it -- the fault was in the script that starts the new
  one.

- **Ticking "Date range" on Transactions no longer empties the table** (FIBR-0327)
  The two date boxes started at the year 2000, so the first tick filtered
  everything away with no explanation. They now span the transactions on
  screen, and a range you set survives a refresh.

- **Very large amounts display the digits that are stored** (FIBR-0327)
  Amounts near the app's maximum were rounded on screen, showing different
  digits and cents from the ones held in the vault.

- **Deleting a rule no longer leaves the next one selected** (FIBR-0327)
  The highlighted row survived the delete and now held a different rule, with
  Edit and Delete live against it.

- **Exported PDFs name the month in the app's language** (FIBR-0327)
  The period line was always English, whatever the rest of the report.

- **Account names render as text on the Forecast tab** (FIBR-0327)
  An account named with something that looks like markup was drawn as markup
  rather than shown as typed.

- **The Transfers tab and the dashboard stop reading every transaction** (FIBR-0327)
  Both resolved a handful of ids by loading the whole table, on every Home
  refresh. They now fetch only the rows they name.

- **A failed first run no longer leaves the vault open** (FIBR-0327)
  If the sidecar write failed, the app reported locked while still holding an
  unlocked connection nothing would close.

- **Directory flush at every rename that commits a vault** (FIBR-0327)
  A crash straight after a sidecar write could silently revert a new master
  password or a freshly issued recovery key, and an interrupted v1 to v2
  migration could leave a v1 sidecar over a converted database -- which every
  later unlock reports as a wrong password over an intact vault.

- **A damaged settings file is now reported as a damaged settings file, not as a wrong password.** (FIBR-0327)
  A single corrupted byte in a small unencrypted file beside the vault
  made unlocking fail as though you had typed the wrong password — which
  counts against the lock-out limit and offers to erase and start over, on
  a vault whose data was completely intact. One kind of damage is still
  read as a wrong password: a changed character in the file's random
  security values that is itself a valid one, because the file carries no
  checksum. (Corrected 2026-10-01; FIBR-0388.)

- **Backups written by one version stay restorable by later ones.** (FIBR-0327)
  One internal setting recorded both what a new backup is written with and
  what an old backup is accepted with. Changing it — which a routine
  library update could have forced — would have made every backup already
  on your machine unrestorable, at the moment you needed it. The two are
  now separate, and a restore reads each backup at its own setting.

- **Backup export no longer fails for anyone whose home folder contains an apostrophe.** (FIBR-0327)
  An apostrophe anywhere in the path — an `O'Brien` home folder — broke
  both backup export and the vault upgrade outright, every time, with no
  way around it. Nothing you could do about your own name.

- **Recovering from an interrupted backup restore now puts back the whole database, and no longer offers to create a new vault over a recoverable one.** (FIBR-0318)
  The recovery restored the database and its key file but not the database's
  journal files, losing any recent tail; and a crash at the wrong moment left it
  reading the vault as absent rather than recoverable.

- **An update that cannot be installed now explains itself instead of failing silently.** (FIBR-0318)

- **Choosing Check for updates twice in a row no longer risks a crash on exit.** (FIBR-0318)

- **Quit and Ctrl+Q now save your window layout and shut background work down cleanly.** (FIBR-0318)
  They bypassed the close handler that does both.

- **The app no longer closes when the vault auto-locks while the Statements reassign picker or the Categories move-under list is opening.** (FIBR-0318)

- **Dates in an exported PDF's transactions table now follow your chosen date format.** (FIBR-0318)
  The table showed the stored ISO date while the same document's header used your
  preference.

- **The trend chart's month and value labels are now readable on the dark theme and in a dark PDF export.** (FIBR-0318)
  Its axis text was left on Qt's light-theme default, which is dark on dark.

- **The Forecast chart's value axis now reads in the same units as the figures beside it.** (FIBR-0318)
  It plotted cents, so the axis read 860000 next to a projected balance of
  R 8,600.00.

- **An enormous amount in a spreadsheet cell is reported as one bad row instead of aborting the import.** (FIBR-0318)
  It previously raised an error type the import and manual-entry screens do not
  catch, so the action died silently.

- **An OFX statement carrying a transaction with no date no longer closes the app.** (FIBR-0318)
  The row is now reported alongside the valid ones instead of raising. In a batch
  import it had aborted the whole run rather than one file.

- **Standard Bank import: a truncated statement on an overdrawn account is now refused instead of silently importing short.** (FIBR-0318)
  The completeness check compared balances by magnitude, so a statement whose
  missing rows flipped the sign of the running total could pass it.

- **Two of our own tests failed on a developer machine because of an unrelated git setting** (FIBR-0306)
  Nothing users see — a test-only fix. The miniature repository two
  tests build to check finbreak's own push checks was picking up a
  setting from the developer's machine, which made the tests fail on
  that desktop while passing everywhere else.

### Security

- **Locking the vault now clears more of what was on screen** (FIBR-0322)
  When the vault locks, finbreak empties the tables so decrypted rows do not sit
  in memory waiting for the window to be torn down. Each tab also kept its own
  copy of the rows alongside the table — including account numbers on the
  Accounts tab — and those were not being cleared. They are now.

- **A backup file crafted to attack finbreak can no longer exhaust your machine before you have typed a password.** (FIBR-0327)
  Restoring a backup reads settings out of the file and acts on them
  before any password is checked. Three of those numbers had no upper
  limit, so a file built to be hostile could make finbreak claim unlimited
  memory, or grind indefinitely. They are now checked as the file is read.

- **The release scripts now bind the published Windows build to the tag being released.** (FIBR-0318)
  A transient GitHub API failure could make the script adopt the previous
  release's build, sign it with the real key and publish it as the new version.
  Nothing compared the downloaded file against the tag.

- **Statement closing balances are no longer written to the log.** (FIBR-0318)
  Nothing configures a log handler, so they reached the terminal or the desktop
  journal -- outside the encrypted vault.

## [0.1.22] - 2026-08-19

### Changed

- **The README now explains how to make a desktop shortcut for the Linux AppImage**
  If you pin the AppImage to your panel or add it to your applications
  menu, the shortcut file has to be named
  `io.github.milnet01.finbreak.desktop` — under any other name your
  desktop cannot tell the shortcut and the running window apart, and
  you end up with two finbreak icons side by side. That was not
  written down anywhere before.

### Fixed

- **Imported credit-card statements no longer carry a stray "Continued on next page"** (FIBR-0115)
  On a credit-card statement that runs over more than one page, the
  words "Continued on next page……" printed at each page break were
  being tacked onto the end of the transaction just above them — one
  messy description per page break. They are now left out. Your
  amounts were never affected by this; only the description text.

## [0.1.21] - 2026-08-17

### Fixed

- **A remembered statement password no longer stays on an unrelated account** (FIBR-0249)
  When you tick "remember this password" for a locked PDF statement,
  finbreak has to save it before it knows which account the statement
  belongs to — so it saves it against whichever account was selected at the
  time. If the right account turned out to be a different one, the password
  was left sitting on both. It now moves to the correct account, and if the
  first account had a password of its own, that one is put back untouched.

- **No more "the day and month might be swapped" warning on a May statement** (FIBR-0264)
  Importing a statement dated in May showed a warning that the day and
  month might be the other way around — but the dates were being read
  correctly and there was nothing to check. (May is the one month whose
  short and long names are the same word, which was enough to confuse the
  check.) The warning now appears only when the two possible readings would
  genuinely give different dates.

- **A date format with no year no longer files your whole statement in 1900** (FIBR-0273)
  On the import screen you can type your own date pattern. If that pattern
  had no year in it — "%d/%m" rather than "%d/%m/%Y" — finbreak accepted it
  and dated every single transaction in the year 1900, with no warning. It
  now stops and tells you the year is missing. Patterns that do carry a
  year, including the less common ones, are unaffected.

- **The import screen no longer re-reads the whole statement for every character you type** (FIBR-0269)
  Typing in the date-format box on the import screen made finbreak read the
  entire statement file again for each character — nine full reads to type
  one format. On a very large statement (50,000 rows) that was about
  three-quarters of a second of frozen window; on a normal monthly
  statement you would never have noticed. It now reads the file once when
  you pick it and remembers what it found.

- **The import screen now has a Back button, so "go back and check the column mapping" is advice you can follow** (FIBR-0270)
  When no rows in a statement could be imported, finbreak told you to go
  back and check the column mapping — but there was no way back. There is
  now: a **Back** button on the last import screen returns you to the
  column-mapping form, where you can fix the columns or the date format
  and try again without starting over. It appears only for statements
  that have a mapping form; files that describe their own layout (OFX,
  and Standard Bank PDFs finbreak recognises) never had one to go back
  to, and they get a message that does not mention it. If finbreak
  matched a saved layout for the file and skipped the form entirely,
  Back now opens that form with the saved layout filled in — so a saved
  layout that has gone wrong can finally be corrected instead of failing
  the same way every time.

- **An unreadable amount now says which value it could not read, instead of showing programmer text** (FIBR-0271)
  A statement row whose amount could not be read used to show a line of
  internal Python text in the import preview. It now says `could not
  read the amount "..."`, naming the value on your statement — the same
  way an unreadable date already did — or tells you the cell is empty.

- **Importing a damaged spreadsheet no longer closes the app when you change the Date column** (FIBR-0268)
  If a statement file is damaged part-way down, the import screen now
  shows a message and leaves your date settings alone, instead of the
  app disappearing. Previously this could happen when importing several
  files at once and then adjusting the Date column or the date format.

- **Advice you can actually follow when no row of a PDF or OFX statement can be read** (FIBR-0253)
  When nothing in a statement could be imported, finbreak always told
  you to go back and check the column mapping. Some statements never
  show you that screen — OFX files, and Standard Bank PDFs finbreak
  recognises, both of which describe their own layout — so for those
  the advice pointed at a screen you were never given. They now point
  at the reasons listed against each row underneath, which is where
  the explanation actually is. Spreadsheet (CSV) files and other PDFs
  do get the mapping screen, and they keep the original advice.

- **A file you had already imported no longer hides the rows it couldn't read** (FIBR-0254)
  In the multi-file import table, a statement finbreak had already
  imported said "Already imported — nothing new in this file" while
  the Errors column beside it showed a count — one row telling you
  two different things. The status now names the unreadable rows on
  every outcome that can have them. A single bad row also reads
  "1 row couldn't be read" rather than "1 rows".

- **The Linux app-store (Flatpak) build now starts — it could not open at all** (FIBR-0259)
  The Flatpak build announced in 0.1.20 quit instantly, before any window
  appeared, because it was missing a security library (Kerberos) that the
  Linux app-store runtime does not include. finbreak never used that
  library for anything — it came in attached to a piece of Qt used only to
  stop you opening two copies of the app at once. The library is now
  bundled, and the app opens normally.

  The check that was supposed to catch this has been widened too: it
  loaded every other piece finbreak needs but not that one, so it reported
  a healthy build that could not start.

- **A statement with an unreadable line that moved money is now refused, not imported with wrong totals** (FIBR-0255)
  On a savings statement that prints no closing balance, a line the app
  could not read was quietly dropped and everything else imported — so
  your totals came out wrong by that line's amount, with nothing to tell
  you. The app now refuses the whole statement and says why, pointing you
  at your bank's CSV or OFX export. A printed 0.00 line still imports
  fine, as before: it moves no money, so dropping it changes nothing.

- **The built-in install check now works on a computer with no screen** (FIBR-0261)
  `python -m finbreak --self-test` — the command that checks a broken
  install by loading every piece finbreak needs — crashed instead of
  answering when it was run on a machine with no display, such as a
  server you are logged into remotely. That is exactly the machine you
  would run it on, so it now falls back to drawing nothing and prints
  its result as normal.

## [0.1.20] - 2026-08-07

### Added

- **Import a whole folder of statements in one go** (FIBR-0085)
  Pick several statement files at once — a year of monthly PDFs, a mix of
  CSV, OFX and PDF, whatever you have — and finbreak works through them
  without stopping to ask at each one. Anything it genuinely cannot get
  past, it asks for up front: passwords for locked PDFs, and the column
  layout for a spreadsheet it has not seen before. After that it runs on
  its own.

  Then it shows you one screen listing every file: where each one is
  going, how many transactions are new, how many are duplicates you
  already have, and how many lines it could not read. You set the account
  for anything it could not work out itself, and nothing is written until
  you press Import all. Files it already has are marked "already imported"
  rather than added twice, and a file that fails is reported with the
  reason and skipped — it never stops the rest.

  Picking a single file works exactly as it always did.

- **Statements now file themselves under the right account** (FIBR-0086)
  When you import a statement, finbreak reads the account number printed
  on it and pre-selects the matching account for you, with a line saying
  why it chose that one. If it is an account finbreak has never seen, it
  offers to create it, pre-filled from the statement. You can always
  change the choice, and nothing is imported until you press Import.
  Where it cannot be sure, it does not guess: a statement matching more
  than one account, or carrying no readable number, leaves the choice
  exactly where you set it and says why it could not decide.
  Credit-card statements are deliberately left alone. The number they
  print under "account number" is the account that PAYS the card, not the
  card itself — so reading it would file every card statement under your
  current account.

- **The dashboard now tells you what your month did, in a sentence** (FIBR-0231)
  A short line at the top of Home says in plain words what happened to
  your money — "September cost you R2,340 more than your usual month.
  Most of it was one thing — Vet, R1,900 more than usual." — instead of
  leaving you to work it out from the charts. "Your usual month" is the
  three months before it, compared like for like.

  It is deliberately quiet. When the month is ordinary it says so in a
  few words. When there isn't enough history to know what usual means,
  when the month hasn't happened yet, or when it holds no spending at
  all, it says nothing rather than guessing. Mid-month it says "so far"
  and keeps that qualifier in every sentence, so a partial month never
  reads as a finished one.

  Two things it will not do. It never blames a routine bill for a month
  it did not move: the cause is a merchant's spending above that
  merchant's own normal, so your rent — identical every month — explains
  nothing and is never named. And it never tells you a month was better
  than normal when the arithmetic says otherwise; the "take that out"
  sentence is chosen by what is actually left over, not by which
  direction the month moved.

  Year periods render nothing — that needs a year-over-year comparison,
  which is its own feature.

- **Delete several statements at once, and a Delete all button** (FIBR-0202)
  The Statements tab takes a plural selection too, and a new Delete all clears every recorded import. The warning message states truthfully what the batch will destroy: the obvious way to build it would have said nothing is permanently removed while in fact destroying transactions. Change account still works on one statement at a time, and deleting a single statement reads exactly as it did before.

- **Confirm or reject several suggested transfers at once** (FIBR-0201)
  The Transfers tab's suggested list now takes a plural selection — click rows to tick them in or out, then Confirm or Reject the lot. Trusting eight of twelve suggestions is one click, not eight. If two of the rows you picked share a transaction only one can be confirmed, and the status line now says so rather than quietly reporting a smaller number.

### Changed

- **Behind the scenes: the build now also checks its own release scripts** (FIBR-0225)
  The scripts and workflows that build, test and publish each release
  were the one part of the project nothing checked automatically — a
  mistake in them could ship a broken download. Two standard checkers
  (shellcheck, actionlint) now run on every build, alongside the ones
  that already check the app itself.

- **Importing a statement no longer re-sorts your whole history** (FIBR-0213)
  An import now only categorises the transactions it just added.
  Before, it quietly re-sorted every automatically-categorised transaction in
  the vault — slow on a long history, and it could move numbers you were not
  expecting to change. To re-sort everything on purpose, use "Apply rules now"
  on the Rules tab. Matching itself is also about six times faster.

- **Accented shop names are matched consistently across import and categorisation** (FIBR-0204)
  The same shop name can be spelled two ways behind the scenes depending on
  where a statement came from. finbreak now treats those spellings as
  identical, which mainly matters for spotting duplicate imports and for
  grouping recurring payments. Only affects descriptions with accented
  characters.

### Fixed

- **Standard Bank statements now tell you when a line couldn't be read** (FIBR-0252)
  If a line on a Standard Bank statement could not be read — a waived fee
  printed as 0.00, a garbled date — finbreak used to throw that fact away.
  It would tell you "53 added" with no hint that anything had been skipped.
  Now the skipped line is counted and shown: it appears in the import
  preview as an Error row, in its right place among the others, and the
  summary line counts it. When you import a folder of statements at once,
  the review screen's Errors column shows the count per file instead of
  always reading blank. Nothing about which transactions import has
  changed — the same rows land, with the same totals; you are simply told
  what didn't.

  This affected every Standard Bank statement layout. CSV and OFX imports
  already reported unreadable lines this way.

- **Standard Bank PDF import: a statement whose opening or closing balance is too large to store is now refused with a message instead of crashing the import** (FIBR-0224)
  A crafted statement printing balances beyond the storage limit could
  reconcile against itself and so clear every integrity check, then fail
  at the final save step with an error the import wizard could not show.
  Both balance figures are now checked where they are converted — on
  every statement layout, including the one that derives its closing
  balance from its printed column totals.

- **An OFX file with an unusable closing balance is reported, not a silent dead end** (FIBR-0223)
  A `<LEDGERBAL>` amount too large to store used to kill the import
  step with no message and no rows — either while reading the file or,
  for a slightly smaller figure, at the moment you pressed Import.
  Both now say so: "this OFX file's closing balance is not a usable
  amount".

- **Typing a huge number like `1e999999` into the Add-transaction Amount field no longer kills the dialog** (FIBR-0222)
  The value overflowed the decimal scaling one step before the 64-bit
  size check could reject it, and that failure was a class the dialog
  did not catch. It now shows "amount is too large to store", like
  every other rejected amount.

- **Manual entry now accepts an amount written the way your computer writes numbers** (FIBR-0219)
  If your system writes numbers the European way — `1.234,56` — you can now
  type an amount back exactly as finbreak displays it. The plain `12.34` form
  keeps working everywhere, so nothing you type today stops working.

  When a typed number could genuinely mean two different things, finbreak
  **asks instead of guessing**: `1,500` might be one thousand five hundred or
  one and a half, and guessing wrong on a money field is off by a factor of a
  thousand. The message names both readings in your own number format. One
  consequence worth knowing: on a comma-decimal system, a three-digit tail
  after a dot (`1.500`, `1234.500`) is now refused rather than stored as 1.5 —
  type `1,50`, `1.50` or `1500` instead.

  Importing a bank statement is unchanged and stays independent of your
  desktop's language, so the same file imports to the same numbers on every
  machine.

- **A Standard Bank current-account statement that imported nothing at all now imports** (FIBR-0190)
  Standard Bank prints its current-account statements in more than one
  layout. One of them heads the money-out column **Payments** and money-in
  **Deposits** — and finbreak recognised neither word, so it fell back to
  its general-purpose PDF reader, which could not tell the columns apart on
  a page with no ruled lines. The result was an import that offered zero
  transactions out of a hundred and eighty-two.

  finbreak now reads that layout directly. It also checks its own work
  against the Payments and Deposits totals the statement prints on its last
  page: if the two disagree, the import is refused with an explanation
  rather than silently dropping the rows it missed.

- **The Forecast no longer says "only" when your cash total is complete** (FIBR-0216)
  If you held any credit card or investment account, the projected
  balance always carried a "(... only)" note suggesting it was partial — even
  when every current and savings account had been counted.

- **Alerts: each dismiss button is now named, and dismissing is twice as fast** (FIBR-0216)
  The dismiss buttons were a bare ✕ with no name, so a screen reader
  announced several identical unnamed buttons. Each now says which alert it
  dismisses. Dismissing also worked out your whole alert list twice per click;
  now once.

- **Quit is reachable from the lock screen, and Ctrl+Q now works** (FIBR-0216)
  The whole File menu was switched off while locked, and Quit lives in
  it — so on the screen finbreak starts on there was no menu route to exit.
  Quit needs no vault, so it stays available, and it is now the app's first
  keyboard shortcut.

- **The Transactions, Statements and Export toolbar buttons now light up on hover** (FIBR-0215)
  Three of the thirteen toolbar buttons were stuck in neutral grey: they
  never brightened under the cursor and never changed shade when you switched
  theme, unlike the other ten.

- **Faint grey text and Ledger's focus outline are easier to see** (FIBR-0214)
  Column headers and unselected tabs were slightly too pale to meet the
  accessibility guideline on three themes, and Ledger's gold focus outline was
  too faint. All four are nudged just enough to pass — you would not spot the
  difference side by side. Links in the release-notes panel now use the theme's
  full accent colour instead of a washed-out tint.

- **The vault locking itself mid-action no longer closes the app** (FIBR-0211)
  Five places read your data a moment after an auto-lock could have
  fired — on the Forecast tab, when deleting a category, and three times on the
  Rules tab. Each now stops quietly, like every other handler, instead of
  letting the error escape.

- **A damaged window settings file no longer stops finbreak from starting** (FIBR-0210)
  Every value read from `window.ini` now falls back to its default
  instead of raising: an empty or non-numeric `last_tab`, and a truncated
  `geometry` / `window_state` / `window_size`. Previously any of these made the
  app unlaunchable until the file was deleted by hand. The same guard was added
  to the saved table-column layouts, where a corrupt entry took down the tab
  being built.

- **Update and Delete on the Accounts tab now grey out when no account is selected** (FIBR-0204)
  They used to stay clickable after the list refreshed, and clicking them
  did nothing at all — no change, no message. Because the form still showed
  the account's details, it looked as though your edit simply had not
  worked. They now grey out, so it is clear you need to pick the account
  again.

- **The import preview now shows which rows are duplicates** (FIBR-0204)
  The preview marked every row "OK" even when the summary said some were
  duplicates, so you could not tell which transactions were about to be
  skipped. Duplicate rows are now labelled as such.

- **Your chosen timezone is no longer reset by saving an unrelated setting** (FIBR-0204)
  If your pinned timezone was one this computer did not list — which can
  happen after moving a vault between machines, since timezone names get
  renamed over the years — opening Settings and saving anything at all
  silently switched you back to the system default, shifting timestamps
  near midnight onto the wrong day.

- **Closing finbreak while it checks for updates no longer crashes it** (FIBR-0204)
  Quitting shortly after startup, or while an update was downloading, could
  end in a crash dialog instead of a clean exit.

- **Refreshing a tab no longer moves which row a button acts on** (FIBR-0204)
  With a table sorted and a row selected, anything that refreshed it — such
  as saving a change in Settings — could quietly move the selection to a
  different row, so a Confirm or Delete acted on something you had not
  chosen. Refreshing now clears the selection instead.

- **A duplicate category name no longer misfiles your spending** (FIBR-0204)
  If you created a category on the Income side with the same name as a
  built-in spending one — an "Insurance" for payouts received, say — the
  built-in shop list started filing your actual insurance payments under
  Income. Your totals stayed right, but the categories did not.

- **A damaged statement file no longer closes the app when you pick it** (FIBR-0204)
  A stray quotation mark in a CSV could make finbreak vanish the moment you
  chose the file, with no message. It now tells you the file cannot be
  read, like any other bad import.

- **A month-end debit order no longer drifts to the 28th in the forecast** (FIBR-0204)
  A payment due on the 31st was projected onto 28 February and then stayed
  on the 28th for every following month — the 29th in a leap year. The
  forecast now returns to month-end the way the bank does: 31st, 28th or
  29th in February, then 31st and 30th again.

- **Selected-row text is now readable on every theme** (FIBR-0204)
  On Ledger, Parchment, Mint and Emerald the highlighted row used near-white
  text on a light accent colour, well below the readable-contrast standard.
  Emerald was the worst. The colour is now chosen by measuring the actual
  contrast, so all six themes pass — no palette had to be redesigned.

- **The Forecast tab no longer says "no known balance" when it has your credit-card statement** (FIBR-0204)
  If the only balance finbreak had was from a credit card, it told you
  there was no balance yet and never mentioned the card — so you would go
  looking for a statement you had already imported. It now names the
  account and explains that only current and savings balances count as
  spendable cash.

- **Two copies of finbreak can no longer open the same vault at once** (FIBR-0204)
  Launching finbreak twice in quick succession — a double-clicked icon, or
  an update relaunch racing a manual start — could leave both copies
  running against the same encrypted file, which nothing else in the app
  guards against. The second copy now steps aside properly.

### Security

- **Second dependency-audit stage: `pip-audit -s osv` alongside the existing PyPI-source run** (FIBR-0227)
  The quality gate now checks dependencies against **two** advisory
  databases instead of one. The PyPI Advisory Database and OSV.dev are
  different databases and neither is a superset; only OSV.dev imports
  the OpenSSF Malicious Packages feed, which is what catches a hijacked
  or typosquatted release that carries no CVE at all — the failure mode
  a CVE-only view structurally cannot see. Both stages are kept; the
  second is a flag on a tool already installed, not a new binary, so
  `osv-scanner` is deliberately not added. Costs ~28s on every gate run.

- **Release builds now use exact, tamper-proof versions of their build tools** (FIBR-0226)
  The helper tools GitHub runs when building a finbreak release were
  named by a moving label ("version 7"), which whoever owns that tool
  can silently repoint at different code — and that code would end up
  inside a signed download. Each is now nailed to one exact, unchangeable
  version, with an automatic weekly check that keeps them current rather
  than frozen. The build also stops leaving its access token lying around
  where later steps could read it, and a new checker (zizmor) fails the
  build if any of this is ever undone.

- **Updated the library that checks update signatures to its patched version** (FIBR-0221)
  `cryptography` 49.0.0 had a published flaw (CVE-2026-69247). finbreak
  uses it to verify that a downloaded update really came from us, so it is
  now pinned to the fixed 50.0.0. Nothing else changed — the version bump
  needed no code changes.

- **Backups are harder to attack, and survive a power cut** (FIBR-0212)
  Restoring a maliciously-crafted backup file can no longer make
  finbreak allocate half a gigabyte of memory before you have even logged in.
  Saving a backup now flushes the folder entry to disk, so a power cut straight
  after "Backup saved" cannot leave you with no file at all. And a backup written
  into a shared folder can no longer be hijacked by a file planted there in
  advance.

- **Another user on the same computer can no longer stop finbreak starting** (FIBR-0204)
  finbreak's single-instance marker lived in a shared system folder, so any
  other account could take the name and make finbreak exit silently with no
  window. It now lives in your own private runtime folder.

- **Exported PDF reports are written private to you, and can no longer overwrite another file** (FIBR-0204)
  An exported report — which lists your dates, shops and amounts, and is
  unencrypted unless you set a password — was written readable by other
  accounts on the same computer. It is now owner-only. The temporary file
  it is built through also refuses to follow a symbolic link, so it cannot
  be used to overwrite something else.

## [0.1.19] - 2026-08-02

### Added

- **Forecast and Home dashboard columns are now resizable and remembered** (FIBR-0192)
  The Forecast tab's upcoming-events table can be resized and drag-reordered, and the three Home breakdown lists remember their column widths, like every other table in the app.

- **A "Show account numbers" tick-box on the Accounts tab, with a 30-second auto-hide** (FIBR-0198)
  Account numbers stay masked by default, but you can now read one in
  full when you need it to pay someone — the tick-box reveals every
  account number in the table and in the edit form at once. It hides
  itself again after half a minute, so a number can't be left sitting on
  screen, and the tick never survives a lock or a restart. Note that a
  number you COPY while it's revealed stays on your clipboard until
  something else replaces it.

- **The Accounts tab is now a sortable table of Name, Type, Account number, Note and Status** (FIBR-0113)
  Instead of one cramped line per account, accounts appear as rows you can
  sort, resize and reorder — and finbreak remembers the layout. Clicking
  Status brings the accounts that don't reconcile to the top. The account
  number and note FIBR-0193 added can now be entered and edited on the tab;
  the account number always shows as dots plus its last four digits, on
  screen and in the form, so a glance or a screenshot never gives it away.

- **Each account can now store an optional account number and a free-text note** (FIBR-0193)
  Storage only — both fields live in the encrypted vault behind schema
  migration v13, and nothing displays or edits them yet (the Accounts
  screen that does is FIBR-0113). A blank field is stored as SQL NULL
  rather than an empty string, and an existing vault upgrades in place
  with every account row untouched.

### Changed

- **The dashboard scrolls instead of squashing when the window is too small** (FIBR-0186)
  The dashboard content now has a minimum readable size. Shrink the window
  below it and the page scrolls; the three breakdown columns keep a width you
  can actually read rather than compressing into slivers. It is a minimum, not
  a fixed size, so a larger system font or display scaling still grows the
  layout rather than clipping text.

- **Alerts moved off the dashboard into an Alerts button + dialog** (FIBR-0185)
  The Home dashboard no longer carries an alerts card whose height grew and
  shrank with the number of open alerts, shoving everything below it up and
  down the page. Alerts now live behind an "Alerts (4)" button on the
  dashboard's top row, which opens a dialog listing each one with its own
  dismiss control. The button fills with the active theme's attention colour
  while something is outstanding and sits quiet and disabled when nothing is —
  each of the six themes carries its own attention colour, so it stays legible
  in all of them. Dismissals persist exactly as before.

- **Only one copy of finbreak runs at a time — launching it again brings the open window to the front.** (FIBR-0189)
  Starting finbreak when it's already running no longer opens a second
  copy; it raises the window you already have, restoring it if it was
  minimised. This also keeps two copies from writing to your vault at once.

### Fixed

- **Reset layout now resets column widths and order too** (FIBR-0192)
  Window → Reset layout put the window back to its default size but left every table's columns exactly as you had dragged them. It now returns them to how they looked on a fresh install, in the same click, without needing a restart.

- **Running the AppImage no longer puts a duplicate finbreak icon in the taskbar.** (FIBR-0188)
  The AppImage's launcher had a different name from the one the window
  announces, so your desktop treated them as two separate things. Takes
  effect from the next release's AppImage — an already-downloaded copy keeps
  the old launcher.

- **The import preview table now remembers your column widths between imports.** (FIBR-0187)
  Widen a column while checking an import and it stays that way next time,
  like every other table in the app. You can also drag its columns into the
  order you prefer.

## [0.1.18] - 2026-07-28

### Added

- **Spending alerts — flag unusual spend, a newly-appeared recurring charge, or a missed expected debit.** (FIBR-0172)
  A quiet, dismissable alerts card on the Home dashboard: a new recurring
  charge that just appeared, a spending category well above its recent
  average, or an expected debit that didn't post. Each alert is
  dismissable and the dismissal sticks. Computed from data the app already
  holds (recurring detection + reporting); one small new dismissals table.

- **Account-level balance reconciliation — verify imported transactions sum to the bank's stated balance for every account.** (FIBR-0177)
  Per-account reconciliation marker on the Accounts tab (✓ balances
  reconcile / ⚠ off by …) for current & savings accounts, checking that
  imported transactions bridge each statement's closing balance to the
  next. Bank-agnostic, no new stored data, no schema change.

- **A new Forecast tab projects your balance forward from confirmed recurring income and expenses.** (FIBR-0171)
  The forecast starts from a real, current balance — each imported
  statement's closing balance, brought up to date with the transactions
  imported since — and draws a projected-balance line to a chosen horizon
  (end of this month, 30, 60 or 90 days). When no statement has recorded a
  balance yet, it honestly shows the projected net change from zero instead
  of a made-up balance. A provenance line names each account and statement
  the starting figure came from.

### Changed

- **The update prompt now shows what changed in every release you skipped, not just the newest one.** (FIBR-0152)
  If you were three versions behind, "What's new" only described the
  newest release. It now lists each release between your version and the
  one on offer, newest first. The check reads the release list from the
  same GitHub endpoint it already used — no new network surface — and if
  that read fails you simply get the single set of notes as before.

- **The update download now shows real progress instead of a permanently-full striped bar** (FIBR-0108)
  The "Downloading…" bar fills up as the update arrives. If the server
  doesn't say how big the file is, the bar keeps its old busy look rather
  than guessing.

- **The Forecast tab's "excluded accounts" note now states the rule positively — "only current and savings balances are spendable cash".**
  It used to list "credit, loan and investment", which quietly left out
  accounts of type "other" — they were excluded from the forecast anchor
  too, but the note never said why. (Debt sweep DS02.)

### Fixed

- **Forecast starting balance no longer counts credit-card and loan debt as cash** (FIBR-0179)
  A statement for a credit card or loan prints its closing balance as
  the amount you OWE, the opposite sign to the way finbreak stores
  transactions. The Forecast tab was adding that owed figure into your
  projected balance as though it were money you have, and any card
  purchase since the statement moved it the wrong way. The forecast now
  anchors on cash accounts only (current and savings); every other
  account type — debt, investment, and "other" — is listed as
  excluded, with the reason. If a
  debt account is the only one with a recorded balance, the forecast
  honestly shows a projected change from zero instead.

- **The Recurring and Transfers tabs now show amounts with the currency symbol and thousands grouping (e.g. “R 1,234.50”), matching the rest of the app.** (FIBR-0168)

- **CSV import no longer crashes on a corrupt or truncated file — it now reports a friendly “not valid CSV” message.** (FIBR-0165)

### Security

- **Updates install the exact bytes that passed the signature check** (FIBR-0170)
  The verified download is now re-written from memory immediately before
  install, instead of handing over the file it had been read from — closing
  a window in which the payload could have been swapped on disk.

- **The Argon2id acceptance floor is now separate from the vault-creation parameter, so a future increase in password-hashing strength cannot lock existing vaults out.** (FIBR-0166)

- **The auto-update check now enforces HTTPS on redirects, not just the first request, so it cannot be silently downgraded to plaintext.** (FIBR-0167)

## [0.1.17] - 2026-07-23

### Added

- **Flatpak packaging for Flathub — the cross-distro Linux app store** (FIBR-0159)
  finbreak can now be built as a Flatpak and submitted to Flathub — the
  app store that shows up in GNOME Software and KDE Discover on every
  Linux distro — so you'll be able to search "finbreak" and install it
  with one click, whichever distro you run. The Flatpak runs strongly
  sandboxed for the finance-security story: it has no network access at
  all, and can only touch a file after you pick it in the open/save
  dialog (nothing else on your computer is visible to it). This adds the
  build manifest and recipe; the live Flathub listing follows once the
  submission is merged.

- **Native Linux packaging (RPM + deb) via the openSUSE Build Service** (FIBR-0155)
  finbreak can now be published as a proper native package for openSUSE, Fedora, Debian and Ubuntu — installed and updated the normal way for your distro (zypper/dnf/apt) and listed with its icon in the software centre, alongside the existing AppImage. The package bundles its own tested runtime, so it runs the exact same encryption stack regardless of what your distro ships. (This adds the build recipes and desktop/store metadata; the first live build is published from the maintainer's OBS account.)

- **A "Report an Issue" item in the menu bar (right of Donate) that opens the project's issue page in your browser** (FIBR-0156)
  One click opens finbreak's GitHub issue form so you can quickly report a bug or request a feature — no data leaves the app (it just hands the page to your browser, exactly like the Donate links).

- **Categories can now be organised three levels deep (Type › Category › Sub-category)** (FIBR-0154)
  Add a sub-category under an existing category (e.g. Expenditure › Groceries › Spar) directly in the Categories tab: select the parent, type the name, click Add. Renaming, moving (via "Move under…"), and deleting work at every level. Where two sub-categories share a name (Groceries › Spar and Fuel › Spar), the category pickers now show the parent so you can tell them apart. The app keeps the depth at three levels.

- **Per-release signed `SHA256SUMS` checksum manifest + per-platform CycloneDX SBOM** (FIBR-0096)
  Each release now publishes a signed SHA256SUMS manifest (verify manually with `sha256sum -c --ignore-missing SHA256SUMS`, its `.sig` Ed25519-signed by the release key) and a per-platform CycloneDX SBOM of the bundled runtime dependencies — a second, independently-verifiable integrity signal and a supply-chain parts-list, complementary to the per-artifact signature the in-app updater already checks.

- **"Forgot password? Start over" — a last-resort, double-confirmed destructive vault reset on the unlock screen** (FIBR-0030)
  For a genuinely forgotten master password with no usable backup, the unlock screen now offers "Start over": after a clear irreversible-warning and a second step where you type DELETE, it permanently erases the vault and returns you to first-run setup so you can begin fresh. The old data was already unrecoverable without the password; nothing that could be recovered is lost. The reset removes the vault's complete on-disk footprint (database, key file, and SQLite's working sidecars), and clears the old lockout/hint state, leaving your app preferences untouched.

- **Verify a backup is restorable, from Settings** (FIBR-0033)
  A new "Verify backup…" button in Settings opens a backup file (.fbk) and
  checks it read-only — confirming the password is right, the data isn't
  corrupted, and the version is one this app can restore — and shows a short
  summary (schema version and how many transactions, etc.). It never touches
  your live data. Now you can confirm a backup is good *before* you ever have
  to rely on it.

### Fixed

- **Amounts now show the currency symbol ("R 1,234.49"), with a tidy Currency column** (FIBR-0153)
  Money used to display as "ZAR1,234.49" — the currency code jammed onto
  the number with no space. It now shows the proper symbol and a space,
  like "R 1,234.49", and the "ZAR" code moves into its own dedicated
  Currency column on the Transactions table. The grouping and decimal
  style still follow your system's locale. This applies everywhere amounts
  appear — the transactions list, the Home dashboard, and PDF exports.

- **Confirmed transfers now show on the Transactions tab** (FIBR-0151)
  A transfer you've confirmed now appears in the Transactions tab's
  Category column as a directional label naming the other account — the
  money-out leg reads "Transfer to <account>" and the money-in leg reads
  "Transfer from <account>". Previously a confirmed transfer left both
  rows blank there.

### Security

- **Optional password hint on the unlock screen** (FIBR-0029)
  You can now set an optional hint to jog your memory, shown behind a
  "Show hint" button on the unlock screen. You set it in Settings and must
  confirm your current password to do so. The app refuses a hint that is,
  or contains, your password — so it can't become a plaintext copy of your
  secret. Note the hint is stored unencrypted (it has to be readable before
  you unlock), so anyone with access to your device can read it — keep it
  vague. It's a memory aid, not a way to recover a truly forgotten
  password.

- **Copy a transaction's amount or description — and it auto-clears from the clipboard** (FIBR-0032)
  Right-click a transaction and pick "Copy amount" or "Copy description" to
  put it on the clipboard. finbreak then wipes it after a short timeout
  (default 30 seconds, adjustable in Settings — or "Never" if you prefer) so
  it doesn't linger for other apps to read. It only clears the value if the
  clipboard still holds what finbreak put there, so anything you copied since
  is left alone. Your saved statement-PDF password and account numbers stay
  non-copyable by design.

- **Unlock throttling — repeated wrong master-password attempts are now slowed. (FIBR-0095)**
  After a wrong password on the unlock screen, finbreak now waits a
  growing moment before accepting the next try (1s, then 2s, 4s, … up to
  30s), and remembers the count so closing and reopening the app doesn't
  reset it. This is extra protection against someone repeatedly guessing
  your master password through the app; a correct password always clears
  it, so you're never locked out of your own vault.

## [0.1.16] - 2026-07-18

### Fixed

- **OFX import now files each transaction under the date the bank printed.** (FIBR-0042)
  A timezone-stamped OFX date (e.g. an evening transaction in a UTC-5 zone)
  was being shifted to UTC, which could file it under the next day — and, at
  a month boundary, under the wrong statement. Dates are now kept exactly as
  posted on the statement.

- **Delete-statement confirmation no longer over-states the loss on an overlap.** (FIBR-0149)
  When you delete a statement that shares transactions with another one you keep,
  the confirm dialog previously counted all of the statement's transactions and
  warned "this cannot be undone" — even though the shared ones now survive under
  the overlapping statement. It now names the actual number that will be removed
  (often 0) and reassures that the shared rows stay.

- **Deleting a statement no longer loses transactions another overlapping statement still covers** (FIBR-0148)
  If two of your statements' periods overlapped (say a monthly statement and a
  quarterly one covering the same weeks), deleting one used to silently delete the
  transactions they shared — even though the statement you kept still covered them.
  Now those shared transactions are handed over to the statement you keep, and only
  transactions nothing else accounts for are removed.

## [0.1.15] - 2026-07-17

### Changed

- **finbreak stays fast and responsive as your transaction history grows (FIBR-0098/0071/0026/0025)**
  The vault now keeps quick-lookup indexes on the columns finbreak searches
  most (dates, accounts, categories, statement periods, and the duplicate-check
  key), so listing, filtering, importing, and de-duplicating stay fast even on a
  multi-year vault instead of slowing down as rows pile up. The database also
  switches to a faster write mode (WAL) so the screen stays responsive while a
  large statement imports. Existing vaults gain the speed-ups automatically the
  next time you unlock them; your data is untouched.

### Fixed

- **Category tree can no longer loop back on itself.** (FIBR-0141)
  Editing a category to sit under itself or one of its own sub-categories
  is now refused with a clear message, instead of silently creating a loop
  that could confuse the parts of the app that walk the category tree.

- **PDF/CSV statement import no longer fails every row when the bank's date layout isn't ISO (FIBR-0146)**
  The import wizard used to ask for the date layout as a raw programmer code
  (%Y-%m-%d), so a statement printed day-first (or any other layout) failed every
  row with a wall of cryptic "time data … does not match format" text. finbreak
  now reads the actual dates, guesses the layout, and offers a plain-English
  picker (with a "Custom…" escape hatch) plus a live "Dates read as: …" preview —
  so the common case just works and a wrong guess is caught before import, never a
  silent wrong-day. When a row still can't be read it shows a friendly message
  naming the value, and a whole-import banner points you at the date control when
  nothing lands. Reported by an external Windows tester (165-row all-error import).

## [0.1.14] - 2026-07-16

### Changed

- **Reworked the Home dashboard so the breakdown is the primary surface (FIBR-0143)**
  The Income / Spending / Transfers breakdown is now the hero: three
  side-by-side columns, each with its own pie, a coloured heading with the
  big total, and an expandable drill-down. A slim Net strip sits above; a
  recurring-money card and the monthly-trend chart (demoted to a bottom
  strip) sit below. No money figure changes — the same integer-exact
  aggregations, only rearranged on screen.

## [0.1.13] - 2026-07-15

### Added

- **Recurring-money detection (FIBR-0142) — a new Recurring tab that spots subscriptions and regular income** (FIBR-0142)
  finbreak now scans your history and suggests recurring charges and
  income (weekly / fortnightly / monthly / yearly), which you Confirm or
  Dismiss. Confirmed transfers are excluded, and one merchant's charges
  across several accounts group into a single item. Amounts stay
  exact-integer (money-safe); the per-month equivalents feed a summary the
  upcoming dashboard card will show.

## [0.1.12] - 2026-07-14

### Added

- **Expandable dashboard drill-down — open the Income / Spending / Transfers totals into categories, shops, and individual transactions (FIBR-0138).**
  The Home dashboard's three headline numbers are now openable, in a tree
  below the donut and trend charts. Click Spending to break it into your
  categories, open a category down to a single one, then see the
  transactions grouped by shop with a count (e.g. "Woolworths ×3"), and
  open a shop to see each purchase (date + amount). Income opens the same
  way; Transfers opens by account pair (e.g. "Current → Savings ×2"). Every
  figure is still summed from the real stored amounts — the shop grouping
  only decides which line a transaction sits under, never how much it is.

## [0.1.11] - 2026-07-14

### Added

- **Built-in category library — common merchants are now auto-categorised out of the box (FIBR-0139).**
  A bundled, per-release merchant library guesses categories for new transactions, so a fresh vault no longer imports everything Uncategorised. It runs after your own rules and only on rows you haven't set by hand, so your rules and manual picks always win. Guessed rows show a small "~ guess" tag you can override with a click, and a Settings toggle (on by default) turns the whole thing off.

## [0.1.10] - 2026-07-14

### Added

- **Forget a remembered bank-statement password, per account.** (FIBR-0128)
  The Accounts screen now marks each account whose locked-PDF statement
  password the app remembered while importing, and adds a "Forget statement
  password" button to clear it. The password itself is never shown — you only
  see which accounts have one saved.

- **Themes — six finance-flavoured looks plus "Follow system", with a sleeker design.** (FIBR-0127)
  Settings → Theme now offers six looks (three light — Ledger, Parchment, Mint;
  three dark — Midnight, Graphite, Emerald) or "Follow system", which tracks your
  computer's light/dark setting and switches instantly when it changes. Picking a
  theme applies it straight away — no Save needed. The whole app got a modern
  polish pass: soft gradient/glow accents on buttons and fields, and highlighted
  rows (hover, selection, and alternating stripes) in the tables. The toolbar icons
  re-colour themselves to suit the chosen theme. Your choice is remembered and
  applies from the moment the app opens, even before you unlock.

- **Windows in-app auto-update — the Windows app now offers, verifies, and installs a new version, then reopens itself, matching the Linux AppImage.** (FIBR-0131)
  Opt-in and off by default, like on Linux. Each download is checked against
  finbreak's own signature before anything runs. Because a running Windows program
  can't overwrite its own file, a tiny helper waits for finbreak to close, swaps in
  the new version, and reopens it. (Windows may still show a one-time "unknown
  publisher" notice until the separate code-signing step lands.)

- **Auto-lock can now be set to "Never" — the app won't lock itself while idle.**
  Settings → Auto-lock after → Never disables the idle timer. The password is still required when you open the app, and you can still lock any time with the Lock button (FIBR-0135).

### Changed

- **The About box shows the version on its own line, above the tagline.**
  A small readability tweak — "finbreak 0.1.10" on the first line, then
  "A private, offline personal-finance vault." beneath it.

### Fixed

- **Statements now has a toolbar button with an icon (was reachable only from the View menu).**
  Added a Statements glyph to the toolbar, placed after Transactions to match the tab order (FIBR-0136).

- **Auto-update: a download that fails after an idle auto-lock no longer disrupts the lock screen.**
  If the vault auto-locked while an update was downloading and the download then failed, the app would close the re-opened unlock prompt and show a stray "Update failed" box over the lock screen. The failure handler now stays silent once its prompt is gone (FIBR-0054 close).

- **Embed the finbreak icon in the Windows .exe (was PyInstaller's default console-stub icon).** (FIBR-0134)
  Make the Windows app file show finbreak's donut icon in Explorer instead of a generic black terminal icon.

- **Windows: the app no longer flashes a console (command-prompt) window on launch.** (FIBR-0132)
  The Windows `.exe` is now frozen as a GUI app (`--windowed`) instead of a
  console app, so no black cmd window appears before the window opens.

## [0.1.9] - 2026-07-13

### Added

- **Windows build (testing) — a self-contained `finbreak.exe`.** (FIBR-0015)
  finbreak can now be packaged into a single Windows `.exe` (no Python needed) by
  the on-demand `windows-build` CI workflow, so friends can test it on Windows.
  The SQLCipher vault engine moved to a cross-platform wheel (`sqlcipher3-wheels`,
  the same SQLCipher 4.12.0), so your existing vaults and backups open unchanged.
  The `.exe` is **unsigned** for now — Windows SmartScreen may warn ("More info →
  Run anyway") — and there is **no auto-update on Windows** yet (replace the old
  `.exe` to update).

- **Encrypted backup export & restore — save a portable, password-protected `.fbk` backup of your vault and restore it later.** (FIBR-0014)
  Export a `.fbk` from Settings, keyed by a **separate backup password** you
  choose. If you ever forget your master password, restore the backup from the
  unlock or first-run screen with the backup password plus a **new** master
  password — you never need the old one. The backup is fully encrypted (AES-256);
  restoring an existing vault moves the old one safely aside rather than deleting
  it.

- **Export a password-protected PDF report (FIBR-0013).** (FIBR-0013)
  File → Export report as PDF… (and the toolbar) opens a dialog to choose which
  sections to include (summary / charts / transactions), the period, and which
  accounts (all or a chosen subset — with combined totals plus a per-account
  summary line). Optionally set a password to AES-256-lock the file so only you can
  open it; leave it blank for a normal unencrypted PDF. Pick a Light or Dark theme.
  Confirmed internal transfers are excluded from the summary and charts but shown
  and marked in the transaction list.

### Changed

- **Category pickers now group by Income / Expenditure type.** (FIBR-0123)
  The Set-category and Rule dialogs and the Transactions category
  filter now list categories under non-selectable Income /
  Expenditure headers and tag every row "Name (Type)", so two
  same-named categories under different Types (e.g. an income vs an
  expenditure "Lottery") are distinguishable both in the open
  dropdown and the collapsed box.

## [0.1.8] - 2026-07-13

### Added

- **Reporting dashboard + Transactions tab (P10, FIBR-0012).**
  The Home screen is now a dashboard: an income-vs-spending summary for a chosen
  period (defaults to last month and remembers your choice — current/previous month,
  a specific month, year-to-date, or a specific year), a donut of where your money
  went by category, and a 12-month income-vs-spending trend chart. Money moved between
  your own accounts (confirmed transfers) never counts as income or spending. The
  transaction list moves to its own Transactions tab where you can search by
  description and filter by date range, account, and category — any or all at once.

- **Data tables: drag-to-reorder columns, with the order persisted across sessions.** (FIBR-0120)
  You can now drag a table's column headings to rearrange them (e.g. put Amount before Date), and the app remembers your arrangement next time — on the Transactions, Statements, Rules and Transfers tables.

### Fixed

- **Auto-update now reliably reopens the app after installing (FIBR-0122).**
  The helper that relaunches finbreak after an update was inheriting the packaged
  app's private library path, so the system shell tried to load the app's bundled
  libraries, failed, and never reopened the app. It now runs with the system
  libraries. (The version performing the relaunch is the one you're updating *from*,
  so one more manual reopen is expected on the very next update; the update after
  that reopens on its own.)

- **Home Loan statement import no longer glues the page footer (bank address, phone/fax, column headers) onto a transaction's description.** (FIBR-0119)

## [0.1.7] - 2026-07-12

### Added

- **Data tables now sort on a column click and remember your column widths.** (FIBR-0117)
  Click a column heading (Statements, Transfers, Home) to sort by it; click the same heading again to flip between ascending and descending. Amounts and dates sort by their real value, not as text (so 112 no longer sorts before 69). Each table also remembers how wide you've dragged its columns and which column you last sorted by, restoring them next time you open the app. The Rules table stays in its priority order (that order is what it means) but likewise remembers its column widths.

- **Transfers tab — finbreak now spots money you move between your own accounts and asks you to confirm it.** (FIBR-0011)
  Moving money between your own accounts — paying a credit card from your current account, shifting cash to savings — shows up as two lines: money out of one account and the same amount into another. finbreak now finds these matched pairs and lists them under a new **Transfers** tab, where you Confirm or Reject each one. Only pairs you confirm stop counting as spending or income; nothing is hidden without your say-so, and rejected pairs are remembered so they aren't offered again. (This is the foundation the upcoming spending dashboard needs so a transfer to savings isn't double-counted as both income and expenditure.)

### Changed

- **The toolbar icons now have gentle colour that brightens when you hover over them.** (FIBR-0116)
  Each toolbar button used to be a flat grey glyph. Every icon now has its own soft, muted colour at rest and lights up to a vibrant version when you move the mouse over it, dimming back when you move away. The colours are chosen to suit your current light or dark theme.

- **The app icon now has softly rounded, transparent corners instead of a hard square tile.** (FIBR-0118)
  In the About box, taskbar, and app launcher the icon showed as a solid square block. Its corners are now transparent (a gently rounded tile), so it sits cleanly on any background.

### Fixed

- **Auto-lock now resets on activity (inactivity timer), so it no longer locks mid-use.** (FIBR-0114)
  The screen auto-lock counted a fixed time from unlock, ignoring whether you were actively using the app — so it could lock while you were mid-task. It is now an inactivity timer: the countdown restarts on every mouse/keyboard interaction and only fires after that many minutes of genuine idleness.

- **Credit-card statements whose transactions continue onto a page without a repeated column header no longer fail to import.** (FIBR-0112)
  A multi-page Standard Bank credit-card statement can carry its transaction table onto a final page that does not reprint the "Date Description Amount" column header. Those rows were silently dropped, so the statement failed its completeness check ("this statement didn't add up") and was refused. The importer now recognises a header-less continuation page and captures its transactions.

## [0.1.6] - 2026-07-12

### Fixed

- **After installing an update, finbreak now reliably reopens itself.** (FIBR-0054)
  Previously the app could close after updating without coming back — it tried to
  start the new version before the old one had fully shut down, and the new copy
  died in the collision. It now waits for the old version to exit completely, then
  launches the new one, and records a small diagnostic log so any future hiccup
  leaves a trace. (Note: because the fix lives in the update machinery, it only
  takes effect from the NEXT update after this one — the update into this version
  may still need one manual reopen.)

- **Credit-card statements that open in credit now import correctly.** (FIBR-0106)
  Some Standard Bank credit-card statements print a plain-English sentence
  mentioning the "balance brought forward" before the real opening-balance row.
  finbreak was reading the figure from that sentence (which is actually the
  closing amount), so the statement failed to import with "this statement didn't
  add up." It now reads the true opening balance and imports as expected.

## [0.1.5] - 2026-07-11

### Added

- **You can now choose how negative amounts look.** (FIBR-0105)
  In **Settings** (and when first creating your vault) there are two new
  options for the Home amount column: show money-out either with a **minus
  sign** (`-25,000.00`) or in **accounting brackets** (`(25,000.00)`), and
  turn **red/green colouring** on or off (money out in red, money in green).
  The friendly default is minus with colour on; brackets are there so anyone
  used to accounting statements keeps the familiar look. It's display-only —
  your stored amounts never change — and switching either option updates the
  open Home tab straight away.

### Changed

- **The update prompt now shows "what's new" inline.** (FIBR-0054)
  The "a new version is available" box now shows the release notes right
  there in the window (a short, scrollable panel), instead of a "What's new"
  button that opened the release page in your browser. No extra internet
  access — the notes already come with the update information finbreak
  downloads.

## [0.1.4] - 2026-07-11

### Fixed

- **The app now reopens itself after installing an update.** (FIBR-0054)
  Previously, after an update installed, finbreak closed but did not
  relaunch — you had to reopen it manually. The relaunch now spawns a fresh,
  detached copy of the updated app (with the PyInstaller restart signal set)
  and exits the old one, instead of re-executing in place, which could not
  replace the still-mounted AppImage. Note: because the *old* running version
  performs the relaunch, this fix takes effect from the first updated build
  onward — the update that installs this fix is the last one that won't
  auto-reopen.

## [0.1.3] - 2026-07-11

### Added

- **Choose your time zone and date/time format (Settings + first-run).** (FIBR-0083)
  Statement timestamps (the "Imported" column) now show in your own time
  zone instead of a raw UTC value, and you can pick how dates and times are
  written (e.g. 2026/07/11 vs 11 July 2026, 24-hour vs 2:30 PM). Set it in
  Settings or when first creating your vault; leave it on "System default" and
  finbreak follows your computer's settings automatically. Changes apply
  immediately — no restart. (Subsumes FIBR-0048.)

## [0.1.2] - 2026-07-11

### Fixed

- **The update check now works on every Linux distribution.** On v0.1.0/v0.1.1
  the "check for updates" step could silently do nothing — no prompt ever
  appeared — on any distro whose system security-certificate location differs
  from the one the app was built on. finbreak now ships its own trusted
  certificate set and uses it directly, so checking for and installing updates
  works regardless of where your distro keeps its certificates.
- **The Rules button on the toolbar now has an icon** (it was text-only).

### Added

- **Help → Check for updates…** — check for a new version on demand, with a
  clear result every time (an update is offered, you're up to date, or it
  couldn't reach the internet). Works even if automatic update checks are turned
  off — clicking it is your go-ahead for that one check.

## [0.1.1] - 2026-07-11

### Changed

- **The About box now shows the running version** (e.g. "finbreak 0.1.1 — …"),
  so you can tell at a glance which build you're on — and confirm an update
  actually took effect.

## [0.1.0] - 2026-07-11

First public release — an early preview. Establishes the signed update
channel (opt-in, off by default) and ships the working core: an encrypted
vault, CSV/OFX/PDF statement import, accounts, a category tree, and
auto-categorisation.

### Added

- **Automatic categorising — finbreak sorts your transactions into categories for you.** (FIBR-0010)
  Rules run on import and on an explicit "Apply rules now". Correct an
  auto-filed transaction and finbreak offers to make a rule. A new Rules
  tab manages the rule list; the Home table gains a Category column and a
  right-click "Set category…". Deleting a category re-files its
  transactions and removes the rules that pointed at it, after a
  confirmation that names the blast radius. Encrypted-vault schema v6 → v7.

- **Change a logged statement's account — the Statements tab can now move a statement (and all its transactions) to the correct account, fixing an import mistake without deleting and re-importing (FIBR-0059).**
  Select a statement, click "Change account", pick the right account, and the
  statement plus every transaction it contains move there together — all-or-
  nothing. If the target account already has a statement for the same period, the
  move is refused with an explanation (rather than silently duplicating rows). This
  is also the tool for fixing anything mis-linked before the import-time fix
  (FIBR-0057) shipped.

- **A proper branded app icon.** (FIBR-0037)
  finbreak now has a real app icon — a colourful "spending by category" donut chart with a gold coin in the middle — instead of no icon. You'll see it on the window, in your taskbar, and (once installers are built) as the app's icon on Windows, macOS and Linux.

- **Settings screen — a Settings menu item whose first control is a user-configurable auto-lock timeout, plus core preferences.** (FIBR-0055)
  A new File → Settings… screen. Its first control lets you choose how long finbreak waits before it auto-locks when you step away (1, 5, 10, 15 or 30 minutes — it used to be a fixed 10). The choice takes effect immediately and is remembered (stored inside your encrypted vault). The screen also shows your vault's base currency. No database change.

- **A tabbed main window, and a Statements tab that lists your imports and lets you delete one (with all its transactions).** (FIBR-0052)
  The main window is now tabs — Home · Statements · Accounts ·
  Categories — with a Home button on the toolbar, and it remembers its
  size, position and last tab between runs (plus Center-window and
  Reset-layout actions). The new Statements tab shows every statement
  you've imported with an exact transaction count, and lets you delete a
  statement and all of its transactions in one step (with a confirmation;
  your manually-added transactions are left untouched). To count and
  delete safely, finbreak now tags each imported transaction with the
  statement it came from — a small automatic database upgrade, including a
  one-time tidy-up for statements imported before this version.

- **A proper app window — menus, a toolbar, and a status bar.** (FIBR-0051)
  finbreak went from a bare password box and form to a real desktop-app window: a menu bar, a toolbar of shortcuts, a status bar, and a friendly first-run setup pop-up — so it looks and feels like a real desktop app.

- **Import your Standard Bank statements directly — cheque, savings, home loan, personal loan, credit card and money-market.** (FIBR-0050)
  Standard Bank's real statements don't survive the generic PDF
  table-reader — a cheque statement collapses into a single cell, and
  the credit card's two-columns-per-page layout is unreadable. finbreak
  now recognises a Standard Bank statement and reads the printed lines
  the way you do, so all six of your account types import cleanly and
  skip straight to the preview (no column-mapping needed, like OFX).
  Money out shows negative, money in positive; it copes with both the
  1,427.41 and the 239.206,04 number styles, works out the year from
  the statement period, and every statement is cross-checked against its
  own running balance and printed closing figure — if the numbers don't
  add up it declines the whole import and points you to your bank's CSV
  or OFX export rather than importing something wrong. Locked statements
  are unlocked in memory only (never written to disk), and nothing about
  your statement leaves your computer.

- **Import transactions from a PDF bank statement — including password-locked ones.** (FIBR-0009)
  Many banks only give you a PDF. finbreak now reads the transaction
  table straight off the page: pick a `.pdf` and it lifts the rows out,
  then hands you the same familiar column-mapping and preview screens as a
  CSV import (so a bank layout you map once is remembered for next time).
  If the statement is **password-protected**, finbreak asks for the
  password and unlocks it **entirely in memory — the unlocked file is
  never written to your disk** — and you can tick "remember this password
  for this account" (off by default) so it's stored, encrypted, inside
  your vault; a wrong password just asks again instead of giving up. If a
  statement holds more than one table (say a summary and the transactions),
  you're shown a small chooser to pick the right one. It flows through the
  exact same machinery as CSV and OFX, so re-importing a statement adds no
  duplicates and the money stays exact to the cent. Statements printed as
  free-flowing text (no ruled table) or scanned images aren't supported yet
  — finbreak tells you to try your bank's CSV or OFX export instead.

- **Import transactions from an OFX bank file.** OFX (Open Financial Exchange)
  is the standard format almost every bank offers as a download. Because it
  describes itself — the dates, amounts, descriptions, and the statement's date
  range are all built into the format — finbreak needs **no column-mapping step**
  for it: pick an `.ofx`/`.qfx` file and you go straight to the same **preview**
  (every row, the "N new · M duplicate · K error" tally, the statement dates
  filled in for you) as a CSV import, then Import. It flows through the exact
  same machinery as CSV, so re-importing a statement you already loaded adds **no
  duplicates**, an OFX row that matches one you typed by hand is recognised as
  the same, and a row it can't read is listed rather than dropped. A file that
  covers **more than one account** (say a bank account plus a credit card) shows
  a small chooser so you pick which one to import; a "quiet month" with a real
  date range but no transactions still records its coverage. Money stays exact
  whole-cent amounts throughout (never a lossy decimal), and an over-large or
  over-long file is refused up front. No change to your existing data — OFX
  reuses the same storage the CSV import added. (FIBR-0008)

- **Import transactions from a bank-statement CSV file.** Instead of typing
  every transaction by hand, point finbreak at a CSV your bank gives you and it
  reads the transactions in. Because every bank lays its CSV out differently,
  you tell finbreak once which columns are the date, the description, and the
  amount (or separate "money out" / "money in" columns) — it remembers that as
  a named layout and recognises the same bank's file automatically next time.
  Before anything is saved you see a **preview**: every row, a
  "N new · M duplicate · K error" tally, and the statement's date range (filled
  in for you). Re-importing a statement you already loaded — even an overlapping
  one — adds **no duplicates**, while genuinely identical repeats (two of the
  same coffee on the same day) are kept the first time. Rows it can't read (a
  bad date, a non-number amount) are listed, not silently dropped, and the good
  rows still import. Opening a vault from before this release upgrades it in one
  all-or-nothing step that adds the import bookkeeping, rolling back cleanly on
  a power-cut. (FIBR-0007)

- **Categories — sort your money into Income and Expenditure buckets.**
  finbreak now has a two-level category list: two fixed types — Income and
  Expenditure — each holding a set of ready-made categories (Salary, Sales,
  Bills & utilities, Groceries, Medical, and more; sixteen come built in). A new
  "Manage categories…" screen lets you add your own, rename them, move one to
  the other type, or delete the ones you don't use. The list is stored so a
  future "sub-category" level can be added later without rebuilding your data.
  (Actually tagging each transaction with a category comes in a later release —
  this release builds the list itself.) Opening a vault from before this release
  upgrades it in one all-or-nothing step that adds the category list, and a
  power-cut mid-upgrade rolls back cleanly to the old shape. (FIBR-0006)

- **Multiple accounts — keep each account's money separate.** Create as many
  accounts as you like, each tagged with a type (current, savings, credit card,
  personal loan, home loan, investment, or other); rename or retype them on a
  new "Manage accounts…" screen; and choose which account each transaction
  belongs to (shown as its own column in the table). Deleting is guarded so you
  can't lose data: an account that still holds transactions can't be removed
  (it asks you to clear them first), and you can never delete your last
  account. Opening a vault from before this release upgrades it in one
  all-or-nothing step — it creates a "Default" account and moves every existing
  transaction into it, and a power-cut mid-upgrade rolls back cleanly to the
  old shape rather than leaving a half-changed file. (FIBR-0005)

- **The security spine — set a master password, keep encrypted transactions,
  lock it away.** First run sets a master password + base currency and creates
  an encrypted vault; you can add a transaction (kept as exact whole-cent
  amounts, never a lossy decimal) and see it in a table, then Lock to wipe the
  key and return to the unlock screen. A wrong password or a tampered file is
  refused cleanly. Amounts show in your base currency; the slow password-to-key
  work runs off the UI thread so the window never freezes; the vault
  auto-locks after 10 minutes idle. (FIBR-0004)

- Development quality + security gate: a single command,
  `scripts/ci-local.sh`, runs ruff (lint + format-check), bandit,
  pip-audit, gitleaks, and pytest, cheapest-first, failing on the first
  bad stage. `.github/workflows/ci.yml` runs the identical stages by
  invoking that same script (one source of truth), so local and CI runs
  cannot drift. Ships the `pyproject.toml` toolchain (exact-pinned dev
  group), the `.gitleaks.toml` scan config, and a placeholder `finbreak`
  package with a smoke test. (FIBR-0001)

- **Bundling smoke-test — proves the native stacks travel into a
  Python-free download.** A permanent `python -m finbreak --self-test`
  diagnostic loads all three native stacks (Qt via PySide6, the SQLCipher
  encrypted DB, and qpdf behind pikepdf) and prints a sentinel;
  `scripts/build-smoke.sh` freezes it into a PyInstaller onefile **and** an
  AppImage inside a `python:3.12-slim-bookworm` container (glibc floor
  ~2.36) and launches each in a Python-free `debian:13-slim` clean-room,
  proving ADR-0007's clean-machine exit criterion in miniature. Adds the
  first pinned runtime deps (`PySide6`, `sqlcipher3-binary`, `pikepdf`) and
  a `build` group (`pyinstaller`); the slow build is opt-in
  (`ci-local.sh --build`) with a dedicated weekly CI job, so the everyday
  gate stays fast. (FIBR-0003)

### Changed

- **Standard Bank PDF import now also reads amounts printed without thousands separators (e.g. 1234.56), not just grouped ones (1,234.56) — validated against all six real statement families with no change to their results.** (FIBR-0067)

- **An oversized Standard Bank PDF is now rejected before the heavy parsing runs, not after, so a deliberately huge file can't burn work before being turned away.** (FIBR-0078)

- **Behind the scenes: tidied up repeated code in the Standard Bank statement reader** so the balance-reading logic lives in one place — less room for a future bug. (FIBR-0069)

- **Behind the scenes: merged the duplicated drop-down selection code** used by the account, category and type pickers into one shared piece. (FIBR-0068)

- **Behind the scenes: unified how the app saves to its database** (13 near-identical blocks became one shared routine), so a future change can't accidentally use a wrong save/undo path. (FIBR-0066)

- **Behind the scenes: an internal type-safety tidy-up** on the rule Move up/down code, plus a documentation correction. (FIBR-0081)

- **Behind the scenes: settings values (currency, decimal places) now go through one shared accessor** instead of hand-written database queries, so a typo can't read the wrong value. (FIBR-0080)

- **Behind the scenes: the build now type-checks the code automatically** (mypy), catching a class of mistakes before release instead of relying on manual checks. (FIBR-0061)

- **Silenced ~107 noisy third-party deprecation warnings from the OFX importer and pinned its parser dependency to keep OFX import working on future releases (FIBR-0058).**
  The OFX-file importer relies on ofxparse, which uses an old-style call into
  BeautifulSoup that prints a deprecation warning many times per run. The
  warnings are now suppressed (only that specific message), and the underlying
  library is version-capped so a future BeautifulSoup release that removes the
  old call can't silently break OFX import.

- **Date pickers show unambiguous ISO YYYY/MM/DD, not the locale's M/D/YY.** (FIBR-0047)
  Dates now always read year/month/day (e.g. 2026/07/04) so there's no US-vs-rest-of-world confusion.

### Fixed

- **Importing a corrupt or unreadable PDF now shows a clear "couldn't read this PDF — try your bank's CSV or OFX export" message instead of a raw internal error.** (FIBR-0064)

- **Adding a categorisation rule when no categories exist now shows a clear "create a category first" message instead of opening a dialog that dead-ends on a confusing error.** (FIBR-0079)

- **A second app instance or a slow backup holding a brief database lock no longer crashes with a raw error — connections now wait up to 5 seconds for the lock to clear.** (FIBR-0076)

- **Auto-locking while a pop-up is open no longer crashes the app (FIBR-0065).**
  If the app auto-locked itself while a small pop-up was open (pick a
  category, add/edit a rule, change a statement's account, or type a
  PDF password), it could crash instead of locking cleanly. Those
  pop-ups are now non-blocking, so the app always returns to the
  locked screen safely.

- **More import and account-management crash-safety (loop-2 review fold)**
  A Standard Bank statement with a non-English or garbled month name no longer crashes on import; deleting an account that has a quiet-month/all-duplicate imported statement (a period with no transactions) is now blocked with a clear message instead of crashing; and the Settings and Manual-entry dialogs (plus account/category add/edit) no longer error if the app auto-locks while they're open.

- **Categorization and account-management correctness/UX fixes**
  Manual category picks are validated to a leaf category at the service boundary (not just the UI); the rule reorder (Move up/down) is now one atomic transaction; deleting an account now asks for confirmation like the other destructive actions; and the unlock screen gives a malformed KDF sidecar its own message instead of 'check your password'.

- **Import now fails gracefully on malformed/unsupported statement files instead of crashing**
  An OFX investment/brokerage statement, a PDF pdfplumber can't parse, a missing/permission-denied file, and an over-large CSV all now surface a friendly message rather than an unhandled crash. The CSV path gained the same size cap the OFX/PDF paths already had, and a column mapping can no longer assign two roles to one column.

- **The window now remembers its size, and Window → Center window works on Linux Wayland (KDE), not only X11 (FIBR-0060).**
  On modern Linux desktops (Wayland) the system controls window placement, so
  the previous X11-only code silently did nothing: the window size was forgotten
  between runs and Center window had no effect. finbreak now restores the saved
  size on Wayland and centers via KDE's KWin on demand (X11, Windows and macOS
  are unchanged). On a non-KDE Wayland desktop, Center window is greyed out with
  a note that the desktop positions windows itself.

- **Import wizard: the destination account is now shown and correctable on the preview step, so a statement can no longer be silently imported into the wrong account (FIBR-0057).**
  Previously the target account was fixed the moment you chose the file, with
  no way to see or change it before the final Import — so a statement could
  land on the default account (e.g. "Current") instead of the one you meant.
  You can now confirm or change the account on the preview screen; a remembered
  locked-PDF password follows the corrected account.

### Security

- **Extra tamper-detection is now turned on explicitly for the encrypted vault** (rather than relying on the encryption library's default) — a belt-and-braces safeguard. (FIBR-0077)

- **Safer file handling on import, and a complete clean-up if vault creation fails**
  The import size cap is now enforced by a bounded read, so a symlink to an endless source (e.g. /dev/zero) or a file that grows after the size check can't be read unbounded into memory. Vault creation now closes and resets on any failure across the whole build (not just the final steps), and the app-data directory is created owner-only from the outset.

- **Hardened crypto/vault storage after a full-codebase review**
  Vault.create() no longer leaks an open, unlocked SQLCipher connection if a migration or sidecar write fails (it now mirrors open()'s close-and-reset); the app-data directory is created owner-only (0o700), not just the vault/sidecar files; the KDF sidecar's temp write refuses to follow a symlink (O_NOFOLLOW); and a first-run attempted over an existing vault now wipes the derived key on every exit path.

- **Opening a vault from a newer version fails safely (FIBR-0005).** If a
  future build upgrades your vault's format and you then open it with an older
  build, the app refuses cleanly with a clear "created by a newer version"
  message and wipes the derived key from memory — instead of leaving the key in
  memory and surfacing an opaque error.

- **Vault encryption, key derivation, and in-memory key wiping (FIBR-0004).**
  The master password is stretched into a 256-bit key with **Argon2id** (pinned
  parameters), which unlocks a **SQLCipher (AES-256)** database — the on-disk
  file is unreadable and integrity-checked (a wrong key or a flipped byte is
  refused, not silently accepted). The plaintext parameters live in a non-secret
  sidecar written owner-only and created owner-only from the start (no
  world-readable window). The derived key lives only while unlocked and is wiped
  from memory on lock, idle auto-lock, and app exit. There is no password
  recovery in this slice (a forgotten password means the data is unrecoverable —
  stated on the first-run screen), and the app makes no network calls
  (enforced by a test). (FIBR-0004)

- **`.gitignore` blocks financial data and build output from the public repo.** (FIBR-0002)
  Extends the ignore set so a local vault (`*.db` / `*.sqlite` /
  `*.sqlite3` and its SQLite `-wal` / `-shm` / `-journal` sidecars) and
  all build/packaging output (PyInstaller `build/` / `dist/`,
  `*.egg-info/`, `*.dmg`, `*.AppImage`, `*.flatpak`, `.flatpak-builder/`,
  and tool caches) can never be staged; `gitleaks` remains the content
  backstop. Regression-locked by `tests/features/gitignore/`. (FIBR-0002)

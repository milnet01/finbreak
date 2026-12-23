# finbreak

**finbreak shows you where your money goes.** You give it the statements you
download from your bank. It sorts every payment into categories, and shows you
what came in, what went out, and what changed.

It is a free app for Windows and Linux, for anyone who wants a clear picture of
their own money without handing it to a website. You don't link your bank or
sign up for anything, and **your financial data never leaves your computer**.

**[⬇ Download the latest release](https://github.com/milnet01/finbreak/releases/latest)**
· [How to install it](#install)
· [▶ Watch a short tour](https://antsprojectshub.co.za/p/fin-break.html)

![The finbreak Home screen: one pie chart each for spending, income and transfers, with the totals and a list of categories under each](assets/screenshots/ledger/dashboard.png)

*The Home screen. Every name and amount in the picture and the tour is
invented.*

[![Status](https://img.shields.io/badge/status-stable-brightgreen)](CHANGELOG.md)
[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Current version: **1.2.0**. The [CHANGELOG](CHANGELOG.md) lists what each
version added, and the [ROADMAP](ROADMAP.md) what is planned. Your encrypted
vault, your backups and your saved import settings will keep working with every
1.x update.

## What it does

### Brings in your statements

- **Reads CSV, OFX and PDF files**, including PDFs locked with a password.
- **Takes many files at once.** One screen lists every file: where it is going,
  how many transactions are new, how many you already have, and how many lines
  it couldn't read. Nothing is saved until you press **Import all**.
- **Finds the right account.** finbreak reads the account number on a statement
  and picks the matching account, or offers to create it. If it isn't sure, it
  says so and leaves the choice to you.
- **Keeps each account in its own currency**, such as US dollars for an
  offshore account. finbreak never adds two currencies together: Home shows the
  accounts in one currency at a time.
- **Warns you before you import the same file twice.**
- **Checks that your balances add up.** An account shows ✓ when your imported
  transactions match the statement balances. Otherwise it shows ⚠ and the amount
  it is off by, so a missing statement doesn't go unnoticed.

### Sorts your money

- **Sorts transactions for you.** It knows many common shops and services, and
  learns from your corrections. You can write your own rules too.
- **Uses your categories.** Rename them, group them, and nest them up to three
  levels deep.
- **Spots transfers between your own accounts**, so moving money to savings
  isn't counted as spending. You confirm each one.
- **Spots recurring money**: subscriptions, debit orders and salary that repeat
  every week, fortnight, month or year.

### Shows you what's going on

- **Your month in a sentence.** For example: "September cost you R2,340 more
  than your usual month. Most of it was one thing — Vet, R1,900 more than usual."
  It says nothing when there isn't enough history to compare with.
- **A Home screen** with spending, income and transfers side by side. Open a
  category to see the shops in it, and a shop to see each purchase. A chart
  below compares the months.
- **Alerts** for a new recurring charge, a category well above its usual
  spend, or an expected payment that didn't happen.
- **A forecast** of your balance to the end of the month, or 30, 60 or 90 days
  ahead, based on the recurring money you've confirmed.
- **A searchable list** of every transaction, which you can filter by date,
  account and category.
- **PDF reports**, which you can lock with a password.

### Keeps it private and safe

- **Your data is kept in a vault**: an encrypted file, scrambled so that only
  your master password opens it.
- **A recovery code** opens the vault if you forget your password. finbreak
  shows it once, when the vault is created. finbreak keeps no copy, so if you
  lose both the code and your password, your data cannot be recovered.
- **Encrypted backups** you can check, and restore on another computer.
- **It locks itself** when you're away, and slows down anyone guessing your
  password.
- **Account numbers stay hidden** except for the last four digits, until you ask
  to see them.
- **No internet use**, unless you let it
  [check for updates](#staying-up-to-date-optional).

### Suits you

- **Six languages:** English, Arabic, Chinese (Simplified), French, Hindi and
  Spanish. AI made the translations, and the app marks them
  "machine-translated" until a native speaker has checked them.
- **Six colour themes**, three light and three dark, or follow your computer's
  setting.
- **Tables stay how you left them**, with your column widths and order.

## Install

### Windows

1. Download the file ending in `.exe` from the
   **[latest release](https://github.com/milnet01/finbreak/releases/latest)**.
   Keep it in a folder you can write to, such as one in your user folder, so
   that updates can replace it.
2. Open it. There is nothing to install first. For a Start menu shortcut,
   right-click the file and choose **Pin to Start**.
3. Windows may warn about an "unknown publisher". Choose **More info → Run
   anyway**. The warning appears because finbreak doesn't yet have the paid-for
   or sponsored certificate Windows looks for
   ([more on this](#why-windows-shows-a-warning)).

**Help → About finbreak** shows which version you have. **If you have version
0.1.10 to 1.0.0 on Windows**, those versions can't finish
an update by themselves. Download the new `.exe` once and put it in place of the
old one, in the same folder.

### Linux: one file that runs on its own

1. Download the `finbreak-*-x86_64.AppImage` from the
   **[latest release](https://github.com/milnet01/finbreak/releases/latest)**.
   An AppImage is a whole app in one file. It needs a 64-bit Intel or AMD
   computer.
2. Open a terminal in the folder holding the download (for example,
   `cd ~/Downloads`) and allow it to run. You only do this once:
   ```bash
   chmod +x finbreak-*-x86_64.AppImage
   ```
3. Double-click it, or run `./finbreak-*-x86_64.AppImage`.

### Linux: from your package manager

For openSUSE Tumbleweed, Fedora 44, Debian 13 and Ubuntu 24.04. finbreak then
updates along with the rest of your system. Add the repository once, then
install. The Debian and Ubuntu steps use `wget` and `gpg`; if either is
missing, run `sudo apt install wget gpg` first.

If you already use the AppImage, your vault carries over. Delete the AppImage
and any menu shortcut you made for it, because that shortcut would take the
place of the package's own.

```bash
# openSUSE Tumbleweed
sudo zypper addrepo https://download.opensuse.org/repositories/home:/milnet:/finbreak/openSUSE_Tumbleweed/home:milnet:finbreak.repo
sudo zypper refresh && sudo zypper install finbreak

# Fedora 44
sudo dnf config-manager addrepo --from-repofile=https://download.opensuse.org/repositories/home:/milnet:/finbreak/Fedora_44/home:milnet:finbreak.repo
sudo dnf install finbreak

# Debian 13 (for Ubuntu 24.04, write xUbuntu_24.04 in place of Debian_13 on both lines)
wget -qO- https://download.opensuse.org/repositories/home:/milnet:/finbreak/Debian_13/Release.key | gpg --dearmor | sudo tee /etc/apt/trusted.gpg.d/finbreak.gpg > /dev/null
echo 'deb https://download.opensuse.org/repositories/home:/milnet:/finbreak/Debian_13/ /' | sudo tee /etc/apt/sources.list.d/finbreak.list
sudo apt update && sudo apt install finbreak
```

### macOS

There is no Mac download yet. If you are comfortable with a terminal you can try
[running it from source](#run-it-from-source), but we haven't tested finbreak on
a Mac.

## Quickstart

1. **Launch finbreak.** The first time, you'll create your vault by
   choosing a **master password**. finbreak then shows you a **recovery
   code**, a line of letters and numbers, once only. Write it down or save it
   somewhere away from this computer.
2. **Add an account** on the **Accounts** tab, for example your everyday bank
   account. If a statement shows an account number, the import can offer to
   create the account for you instead.
3. **Import a statement** — point finbreak at a CSV, OFX, or PDF file from
   your bank. It reads the transactions and files them into categories.
4. **Fix anything it got wrong.** Change a transaction's category and
   finbreak can turn your correction into a rule, so it gets it right next
   time.
5. **Confirm any transfers.** If you move money between your own accounts,
   finbreak spots the matching pair and lists it under the **Transfers**
   tab — confirm it so it isn't counted as spending or income.
6. **Lock it when you're done.** finbreak also locks itself automatically
   after a period of inactivity (you can set how long in **Settings**). To lock
   by hand, choose **File → Lock**.

### Staying up to date (optional)

finbreak doesn't look for new versions unless you ask it to. Turn on **"Check
for updates on startup"** in **Settings**, and it asks GitHub for a newer version
each time it starts. If there is one, it shows what changed and offers to
install it. It checks first that the download really came from us, and refuses
one that didn't. To look just once, choose **Help → Check for updates**.

This works for the Windows `.exe` and the Linux AppImage. If you installed from
your package manager, that does the updating.

## Your data: where it is, backups and uninstalling

Your vault and settings are in one folder:

- Windows: `%APPDATA%\finbreak`
- Linux: `~/.local/share/finbreak`

To back up, choose **Export backup…** in **Settings** and keep the file
somewhere else.

Uninstalling means deleting the `.exe` or AppImage (and any shortcut you
made), or removing the package. Your data folder stays. Delete it too only if
you want your data gone.

## Why Windows shows a warning

Windows looks for a certificate that names an app's publisher, and finbreak
doesn't have one yet. We asked the [SignPath Foundation](https://signpath.org),
which gives them to free projects, in July 2026 and were declined. We plan to ask
again once the project is better known.

You can still check a download yourself: [SECURITY](SECURITY.md) explains how.
That is also what the `.sig` and `SHA256SUMS` files in each release are for.
You don't need them to use finbreak.

## A menu shortcut for the AppImage

The AppImage doesn't add itself to your applications menu, so you need to make
that shortcut yourself. **Name
the file `io.github.milnet01.finbreak.desktop`** (put it in
`~/.local/share/applications/`), *not* `finbreak.desktop`, and point its
`Icon=` line at `io.github.milnet01.finbreak`. On Wayland, KDE and GNOME match
a running window to its pinned shortcut by that exact filename, so a
differently-named shortcut leaves you with **two** finbreak icons in the panel
at once — the shortcut and the running window, side by side. (`StartupWMClass`
looks like the setting that controls this, and it is the right one on X11, but
Wayland ignores it.)

The file needs these lines, with `Exec=` giving the full path to your AppImage
(put it in double quotes if the path has spaces):

```ini
[Desktop Entry]
Type=Application
Name=finbreak
Exec=/home/you/Downloads/finbreak-X.Y.Z-x86_64.AppImage
Icon=io.github.milnet01.finbreak
StartupWMClass=finbreak
Categories=Office;Finance;
Terminal=false
```

For the icon, save [this picture](assets/icon/finbreak-256.png) as
`~/.local/share/icons/hicolor/256x256/apps/io.github.milnet01.finbreak.png`.

## For developers

### Run it from source

You need Git and Python 3.12 or newer:

```bash
git clone https://github.com/milnet01/finbreak.git
cd finbreak
python3 -m venv .venv
. .venv/bin/activate
pip install .
python -m finbreak
```

This runs the newest code, which may include changes not released yet.

The next paragraph is the author's own working note.

To work on finbreak with Claude Code, run `claude` in this folder and type
`continue`. It says where the work stands and waits for you to confirm. Its
instructions, with the build and test commands, are in [CLAUDE.md](CLAUDE.md).

### Project documents

These are mostly the author's own working notes.

- [SECURITY](SECURITY.md) — how to report a vulnerability
  privately, which versions get fixes, and how to verify a
  signed release.
- [CODE_OF_CONDUCT](CODE_OF_CONDUCT.md) — Contributor Covenant
  2.1.
- [CONTRIBUTING](CONTRIBUTING.md) — how to file an issue or
  propose a change.
- [ROADMAP](ROADMAP.md) — what's planned, with stable IDs.
- [CHANGELOG](CHANGELOG.md) — what's shipped, Keep-a-Changelog
  format with an `[Unreleased]` block at the top.
- [docs/discovery.md](docs/discovery.md) — the
  problem, users, success criteria, tech stack, out of scope.
- [docs/design.md](docs/design.md) — architecture
  diagram, components, data flow.
- [docs/decisions/](docs/decisions/) — Architecture Decision
  Records. Why we chose X over Y.
- [docs/glossary.md](docs/glossary.md) — domain terms used in
  code and docs.
- [docs/known-issues.md](docs/known-issues.md) — findings
  deferred because they're blocked by an unbuilt feature.
- [docs/audit-allowlist.md](docs/audit-allowlist.md) —
  findings from the code checks that were looked at and found
  to be harmless.
- [docs/ideas.md](docs/ideas.md) — ideas not yet placed on the
  roadmap.
- [docs/standards/](docs/standards/) — coding, naming, dependencies,
  documentation, testing, commits, versioning (+ roadmap-format).

## Disclaimer

finbreak is provided **as-is**, with no warranty of any kind (see
[LICENSE](LICENSE)). It reads and summarises your bank statements locally
on your own machine — it does **not** give financial advice, and it is
**not** connected to your bank.

The author is **not responsible for any incorrect information the app may
display** — for example a mis-read amount, a wrong category, or an
inaccurate total. Always check important figures against your original
statements before relying on them.

If you spot something wrong, **please
[log an issue](https://github.com/milnet01/finbreak/issues)** so it can be
investigated and fixed. Bug reports genuinely help make the app more
accurate for everyone.

## License

[MIT](LICENSE).

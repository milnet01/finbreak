# FIBR-0019 — Master-password recovery via a recovery key

**Status:** accepted (2026-08-20) — four cold loops, twelve lanes, 37 verified findings, all fixed, none dismissed. Loops 1–3 were the initial gate, which reached this project's cap of 3 calmly (33% of the final loop landed on the run's own text). Loop 4 re-gated the D8 amendment per `CLAUDE.md` rule 14 and came back **violent** — five of six findings on text written the same session — so the run stops and implementation is the next reviewer. Do **not** re-gate this document; take it to `write-test`. **Amended 2026-09-29 (FIBR-0401):** INV-14 pins the cipher level of every database with none recorded; re-gated per `CLAUDE.md` rule 14 in loops 8–10, which reached the cap. Take INV-14 to implementation. **Amended 2026-10-01 (FIBR-0423):** INV-15 — the rollback offer says when the copy was taken and that later changes are lost; re-gated per `CLAUDE.md` rule 14 before the UI change.
**Kind:** security.
**Source:** ROADMAP FIBR-0019 (user-request-2026-07-01); confirmed for the
1.0 release 2026-08-20 (user decision recorded on FIBR-0304).

**Blocker for:** FIBR-0304 (the v1.0 gate — condition 1).
**Pairs with:** FIBR-0018 (the encrypted `.fbk` backup *feature*; its
implementation contract is `docs/specs/FIBR-0014.md`), FIBR-0030 (destructive
reset), FIBR-0029 (password hint), FIBR-0095 (unlock throttling).

**Layman:** When you create a vault, finbreak gives you a long recovery code
to write down and keep somewhere safe. If you ever forget your master
password, that code — and only that code — gets you back into your own data.
Nobody else has a copy, and there is no way in without one of the two.

---

## 1. Goal

After this ships, a finbreak vault is unlocked by **either** the master
password **or** a recovery code the user was given when the vault was created,
and both routes reach the same data. Neither the app, the maintainer, nor
anyone holding the vault file can open it without one of the two.

Today the master password is the only key that exists, and forgetting it
destroys the data — `docs/decisions/0003-sqlcipher-local-only-storage.md`
records that as an accepted consequence, and
`src/finbreak/ui/first_run.py::FirstRunDialog` tells the user so in as many
words. This spec reverses that decision deliberately, and §11 lists every
document that has to change with it.

The mechanism is **envelope encryption**: the database stops being encrypted
directly by a password-derived key, and is encrypted instead by a random
**data key (DEK)** that is itself stored twice over, wrapped once under a key
derived from the master password and once under a key derived from the
recovery code.

## 2. Problem

### 2.1 There is exactly one key, and it is the password

`src/finbreak/crypto.py::derive_key` stretches the master password with
Argon2id and returns 32 bytes. `src/finbreak/vault.py::Vault._connect` hands
those bytes straight to SQLCipher as its raw key:

```python
conn.execute(f"PRAGMA key = \"x'{key.hex()}'\"")
```

There is no indirection. The Argon2id output **is** the database key, so the
set of credentials that can open a vault has exactly one member and cannot be
extended without changing what SQLCipher is keyed with.

*Verified by grep, 2026-08-20:*

```
$ grep -rEl 'wrapped_dek|unwrap_dek|recovery_code' src/ | wc -l
0
```

No key-wrapping, DEK/KEK or envelope machinery exists anywhere in the package
today.

### 2.2 The one existing recovery route requires foresight the user may not have had

`src/finbreak/services/backup.py::BackupService` already provides a
second credential — a `.fbk` backup is a **complete second copy** of the vault,
re-encrypted under a key derived from a separate backup password, and
`restore_backup` opens it and re-keys it to a freshly chosen master password.

That works, and it stays. But it recovers **the data as of the last export**,
and only if the user made one. A user who never exported has nothing. The
mechanism is also structurally different from what this spec needs: two
independently-keyed copies of the same plaintext, rather than one key wrapped
twice — so it cannot be extended into a recovery slot.

### 2.3 The consequence is unrecoverable and permanent

`AuthService.reset_vault` (surfaced by
`src/finbreak/ui/start_over.py::StartOverDialog`, FIBR-0030) is the only other
answer the app has for a forgotten password, and it is destructive by design:
it deletes `vault.db`, `vault.kdf.json` and the SQLite `-wal`/`-shm` siblings
and returns the app to first-run state.

So the live answer to "I forgot my password" is *lose everything*, which for a
tool holding a household's financial history is the failure users least
forgive.

### 2.4 Why now rather than later

`FIBR-0019`'s own roadmap entry states the sequencing constraint, and it is
the reason this is a 1.0 blocker rather than a 1.1 feature: **the key envelope
has to exist at vault creation.** Retrofitting it onto vaults created without
it means re-encrypting real financial data during an update on a user's
machine — §13 specifies exactly that migration for the vaults already in the
field, and every release after 1.0 that does not have this spec's format adds
more of them.

`docs/standards/versioning.md` § 5 condition 1 makes an open item that would
render an existing artifact unusable by the next release a bar to 1.0, and
names FIBR-0019 as the live case.

## 3. Scope decisions (agreed with the user)

Preference calls, not deductions. Each is recorded so the same argument is not
had twice.

**D1 — The recovery key ships inside 1.0** rather than freezing the vault
format without it. *User, 2026-08-20*, on the trade stated in FIBR-0304: the
key envelope must exist at vault creation, so building it now is cheap and
retrofitting it later is a full re-encrypt over real financial data. The
alternatives offered and declined were freezing without it, and cutting 0.9.0
as versioning.md § 5's named interim.

**D2 — Every existing vault is migrated to the envelope format, automatically,
at the next successful unlock** — not lazily when a recovery key is first
requested. *Author's call, 2026-08-20.* The reason is that two key schedules
in the field is the thing this spec exists to avoid: after 1.0 there must be
exactly one way a vault is keyed, or every later change has to reason about
both. §13 owns the mechanism; §6 owns what happens when it is interrupted.

**D3 — A recovery key is generated for every new vault, and the user may
decline to keep it** rather than being forced to store one. *Author's call.*
Declining leaves the recovery slot empty; the envelope is still built, so
adding a recovery key later is a re-wrap of 32 bytes and never a re-encrypt.
This is the property that makes D3 cheap and D2 necessary.

**D4 — The recovery code is 135 bits, Crockford base32, 28 symbols in seven
groups of four.** *Author's call*, from the format survey in § 8.3. A reviewer
may change the presentation without changing anything else in this document —
§ 4.3 is self-contained.

**D5 — A used recovery code stays valid.** *Author's call*, matching
1Password's recovery codes, which are reusable and remain valid after use
(`Source:` https://support.1password.com/recovery-codes/). A code the user
wrote down a year ago and files away should still be the correct code. The UI
offers regeneration after a recovery unlock for the user who thinks their copy
was exposed; it does not impose it.

**D6 — Recovery unlock forces a new master password before the vault is
usable.** *Author's call.* A user arriving by this route has, by construction,
no working password; leaving them unlocked with no way back in tomorrow
reproduces the problem one day later.

**D7 — A migrated vault is offered a recovery key immediately after the
migration completes, on the same terms as a new one.** *Author's call,
2026-08-20.* §13's S1–S6 mint the DEK and the master slot only; the recovery
slot is empty when they finish, and every vault in the field is exactly the
population this feature exists for — so leaving them to discover §4.7's *Add*
would ship the feature to nobody who already has data. After S6 the app shows
the §4.5 step 8 display once, with the same Keep / Decline and the same step-9
write on Keep. It is offered **after** the migration rather than before, so a
declined offer or a closed window costs nothing already done.

**D8 — Nothing is migrated until a rollback copy of the pre-migration vault
exists on disk.** *User, 2026-08-20*, choosing the safest of three options for
§13's one-way door — the alternatives declined were a release note alone, and
a warn-and-continue dialog with no copy.

**Scope: the conversion window.** The copy exists from S0 until S6 and is
then removed. It protects against the migration going wrong; it is not a
standing rollback for a downgrade after a migration that succeeded, and
§13.4 says so.

**The mechanism is a byte copy of the existing pair, not a `.fbk` export**,
and the substitution is deliberate. A `.fbk` needs a *new* backup password,
which means prompting the user for one at the first unlock after an update —
the cost the decision was taken knowing about. It buys nothing here: the
v1 `vault.db` and `vault.kdf.json` are **already** encrypted, under the very
password the user has just typed, so copying them preserves exactly the same
protection with no new credential, no prompt, and no second key schedule to
reason about. It is also *more* recoverable: because the copy is keyed by the
password already in hand, the app can detect one and offer to roll back by
itself, where a `.fbk` would need the user to remember a password they set
during an interrupted upgrade.

What is given up is that the copy cannot be opened through the existing
restore UI, being a raw pair rather than a `.fbk`. §13.3's rollback branch is
what replaces that, and it is automatic. If a `.fbk` is wanted instead, this
is the decision to revisit — the safety level is identical either way.

## 4. Design

### 4.1 The envelope

Three key roles replace today's single one:

| Role | What it is | Where it lives |
|---|---|---|
| **DEK** — data key | 32 random bytes, `bytearray(secrets.token_bytes(KEY_LEN))` | Never on disk unwrapped. It is SQLCipher's raw key. |
| **KEK-master** | `derive_key(master_password, salt_master, params)` | Never on disk. Derived on demand. |
| **KEK-recovery** | `derive_key(recovery_code, salt_recovery, params)` | Never on disk. Derived on demand. |

Each KEK wraps the **same** DEK into its own slot. Unlocking is: derive the
KEK for whichever credential the user supplied, unwrap that slot, and open
SQLCipher with the resulting DEK. `Vault._connect` is unchanged — it still
receives 32 bytes and still issues `PRAGMA key`. What changes is where those
bytes come from.

Two consequences worth stating, because later work depends on both:

- **Changing a credential re-wraps 32 bytes.** It never re-encrypts the
  database. `PRAGMA rekey` is not on the credential-change path at all.
- **Adding a third credential is adding a slot.** FIBR-0020 (biometric
  unlock) becomes a slot rather than a redesign. It is out of scope here (§9)
  and this spec fixes no part of it beyond leaving `slots` an open map.

### 4.2 Wrapping primitive

`AESGCM` from `cryptography` — a pinned runtime dependency, so no new
dependency is introduced.

*Verified 2026-08-20:*

```
$ python -c "from cryptography.hazmat.primitives.ciphers.aead import AESGCM; import cryptography; print('AESGCM ok', cryptography.__version__)"
AESGCM ok 50.0.0
```

A slot is produced as:

```python
nonce = secrets.token_bytes(12)
wrapped = AESGCM(kek).encrypt(nonce, dek, aad)
```

`aad` is the **additional authenticated data**, and it is what stops a slot
being tampered with in ways the ciphertext alone would not notice. It is the
UTF-8 encoding of a canonical string binding the things that must not be
swapped underneath a slot:

```
finbreak-kdf-v2|<slot_name>|<memory_kib>|<time_cost>|<parallelism>|<key_len>
```

So a `recovery` slot cannot be renamed to `master`, and the Argon2id cost
parameters recorded beside it cannot be weakened without the unwrap failing
closed. Both are cheap edits to a plaintext file, and neither is detectable
from the ciphertext.

New module `src/finbreak/keywrap.py`, Qt-free and dependency-light, so it is
testable headless:

```python
SLOT_MASTER = "master"
SLOT_RECOVERY = "recovery"

@dataclass(frozen=True)
class Slot:
    nonce: bytes         # the 12 random bytes of §4.4's `nonce_hex`
    wrapped_dek: bytes   # §4.4's `wrapped_dek_hex` — ciphertext + GCM tag

def wrap_dek(kek: bytes | bytearray, dek: bytes, slot: str, params: KdfParams) -> Slot: ...
def unwrap_dek(kek: bytes | bytearray, slot_data: Slot, slot: str, params: KdfParams) -> bytearray: ...
```

`Slot` is the **ciphertext half only**. The slot's salt is NOT carried here: it
travels in the per-slot `KdfParams` (§4.4 — costs from the sidecar's `kdf`
group, salt from that slot's own record), which is what `derive_key` consumes
to produce the KEK. Spelled out because the v2 sidecar's record assembles from
this type, so leaving its shape to the implementer leaves that reader/writer
bound to the invention.

`kek` admits a `bytearray` so a caller passes the wipeable buffer `derive_key`
returns straight through. A `bytes` annotation would force `bytes(kek)` at each
site, and that copy lands in the *caller's* frame, out of reach of the `finally`
that wipes the bytearray — an INV-3 breach at eight sites, amended here to match
what shipped (FIBR-0310 P8). `dek` stays `bytes`: that copy is FIBR-0004 D5's
accepted gap, recorded in `wrap_dek`'s docstring.

`unwrap_dek` raises `KeyUnwrapError` (new, in `finbreak.errors`) on any
authentication failure. It never distinguishes "wrong credential" from
"tampered slot" in what it raises — the caller cannot act differently on the
two, and a distinguishing error is an oracle.

### 4.3 The recovery code

**Entropy.** 135 bits, from `secrets.randbits(135)`. That is above the 128-bit
symmetric floor with no padding waste: 135 is exactly 27 base32 symbols.

**Encoding.** Crockford base32 — the **data** alphabet excludes `I`, `L`,
`O` and `U`, decoding is case-insensitive, `i`/`l` decode as `1` and `o` as `0`, and
hyphens are ignored on input. It is designed for exactly this job: a secret a
human transcribes from paper.
(`Source:` https://www.crockford.com/base32.html,
https://github.com/jbittel/base32-crockford)

**Check symbol.** One mod-37 check symbol is appended, giving 28 symbols. It
detects a single mistyped character and most transpositions **locally, before
the KDF runs**, so an obvious typo produces an immediate "that code has a typo
in it" instead of a ~0.1 s Argon2id derivation followed by an indistinguishable
failure. It is a **usability** device and carries no security weight — §5
INV-6 states that as a contract, because treating it as authentication is the
plausible mistake.

**Its alphabet is 37 symbols, not 32, and that is the detail a builder gets
wrong.** Crockford's check alphabet is the 32 data symbols plus `*`, `~`,
`$`, `=` and `U` — so `U`, excluded from the data alphabet for accidental
obscenity, returns as a legal **final** symbol, and so do four punctuation
marks. The 37 is load-bearing: it is the least prime above 32, which is what
gives the check its detection properties, so a mod-32 check over the data
alphabet alone is a different and weaker construction and is **not** what
this spec means. Two consequences the implementation must honour: a code's
last group may read `RST$` or `RSTU`, and **Input normalisation removes
hyphens, spaces and case only — it must not strip `*~$=`**, which would
destroy the very symbol it is there to read.

**Display.** Seven hyphen-separated groups of four:

```
A1B2-C3D4-E5F6-G7H8-J9K0-MNPQ-RSTV
```

That example ends in a data symbol; one ending `RST$` or `RSTU` is equally
valid, per the check-symbol alphabet above.

**Input.** Hyphens, spaces and case are normalised away before decoding, so a
user may type it as shown, in one run, or in lower case.

**What is fed to Argon2id is the DECODED value, never the text.** The 135-bit
payload as 17 fixed-width big-endian bytes, check symbol excluded. This is
not a detail: Crockford decodes `I` and `L` to `1` and `O` to `0`, so a
correctly-transcribed `AIB2…` and the printed `A1B2…` are the *same code* —
and deriving from the normalised string would give them different keys,
refusing a code the user copied correctly and throwing away the entire reason
§4.3 chose this alphabet. Generation, §4.6's unlock and INV-11's trial-unwrap
must all use this one input, or a slot written by one is unopenable by
another. It is also what makes D4's promise true: the display form can change
without invalidating a single code already written down.

**No new dependency.** Crockford base32 is roughly thirty lines and no
maintained wheel is pinned for it here; it lives in
`src/finbreak/services/recovery_code.py` alongside generation, formatting,
normalisation and check-symbol verification, all pure and Qt-free.

### 4.4 The sidecar, format version 2

Today `vault.kdf.json` is a flat object of seven fields.

*Verified 2026-08-20:*

```
$ PYTHONPATH=src python -c "from finbreak.crypto import _REQUIRED_SIDECAR_FIELDS as F; print(len(F), sorted(F))"
7 ['format_version', 'key_len', 'memory_kib', 'parallelism', 'salt_hex', 'salt_len', 'time_cost']
```

Version 2 names its version field **`sidecar_version`**, not `format_version`,
and moves the rest into two
groups — the Argon2id cost parameters, which are shared by every slot, and the
slots themselves, each carrying its own salt and its own wrapped copy of the
DEK:

```json
{
  "sidecar_version": 2,
  "kdf": {
    "memory_kib": 47104,
    "time_cost": 1,
    "parallelism": 1,
    "key_len": 32,
    "salt_len": 16
  },
  "slots": {
    "master": {
      "salt_hex": "…32 hex chars…",
      "nonce_hex": "…24 hex chars…",
      "wrapped_dek_hex": "…96 hex chars…"
    },
    "recovery": {
      "salt_hex": "…", "nonce_hex": "…", "wrapped_dek_hex": "…"
    }
  }
}
```

- **`sidecar_version` is deliberately NOT `format_version`, and the rename is
  the fix for a real trap.** `validate_params`' *first* check is
  `params.format_version != FORMAT_VERSION`, so a per-slot `KdfParams` built
  with the file's `2` would make every v2 vault refuse to open — surfaced to
  the user as the security-settings file being missing or damaged, over an
  intact vault. With two distinct names there is nothing to conflate: a
  per-slot `KdfParams` always carries `format_version = FORMAT_VERSION` (`1`,
  the params-record version, shared with the `.fbk`), and the loader
  dispatches on `sidecar_version` before it constructs one.
- **Each slot has its own salt.** Reusing one salt across slots would make the
  two KEKs derivable from one another's work factor and is a pointless
  saving — a salt is 16 bytes.
- **`slots.recovery` is absent, not null, when the user declined** (D3).
- **Two fields are optional, they sit at the top level beside
  `sidecar_version`, and they have different lifetimes.**
  `migration_pending: true` is written at §13.2's S3 and removed at S6.
  `cipher_compatibility` is written at S3 and **stays**. It is carried by every
  vault whose database was written at an **explicit** cipher level — a migrated
  one (§13.2), and a restored one, whose database comes from `export_to` — and
  never by one created fresh, which is written and opened at
  `LIVE_VAULT_CIPHER_COMPAT` without recording it (INV-14). The JSON above is
  the newly-created shape, which is why neither appears in it.
  Neither is a foreign key — a loader that rejects an unrecognised v2 key
  would refuse the resume sidecar on the next open and take §13.3's resume
  down with it.
- **`wrapped_dek_hex` is 48 bytes** — 32 of ciphertext plus GCM's 16-byte tag.
- **`kdf` records the parameters the slots were actually derived under — not
  necessarily today's pin.** For a new vault they are the same thing. For a
  **migrated** vault they are the v1 vault's own recorded parameters, carried
  forward unchanged (§13.1), which is what lets `validate_params`' floor do
  the job its own source comment describes: accept an existing vault whose
  recorded `memory_kib` sits below a later-raised pin. A migrated vault is
  therefore exactly as strong as it was, and no stronger — stated plainly
  rather than implied.
- **The Argon2id parameters are shared by both slots.** Both routes use the
  same cost, so neither is cheaper to attack than the other. `validate_params`
  keeps enforcing the directional memory floor and the exact-length format
  match, **per slot**: the cost parameters come from `kdf`, and the
  salt-length legs are checked against *that slot's* salt — so `salt_len: 16`
  beside a 4-byte `slots.master.salt_hex` is rejected. Reading `kdf` alone
  would silently drop the real-salt-length leg that `security-model.md`
  INV-2's exact-format match requires.
- **The file remains plaintext and `0o600`.** It holds no unwrapped key
  material and no password. §5 INV-4 is the contract. What it now *does* hold
  is a wrapped DEK, and that falsifies a named invariant. INV-7 of
  `docs/specs/FIBR-0004.md` says "the sidecar contains only the salt (hex) +
  non-secret KDF parameters + format version" — a wrapped key is none of those
  three. §11 carries the amendment. The honest replacement claim is *no
  unwrapped key material*, which is strictly weaker than *no secret*, and the
  weakening must be written down rather than glossed.

**`models.FORMAT_VERSION` does not move, and a new constant carries the
sidecar version.** `models.FORMAT_VERSION` is the **shared** one:
`to_sidecar_dict()` stamps *it*, `BackupService` writes that same record as a
`.fbk`'s `params.json`, and the loader reads it back. Bumping
`FORMAT_VERSION` to 2 would therefore stamp `format_version: 2` on a **flat**
params record, which the version-dispatching loader reads as a slots record
and rejects — every `.fbk` written after the change would fail to restore.
So `FORMAT_VERSION` stays `1` and belongs to the `.fbk` params record; the
v2 sidecar carries its own `SIDECAR_VERSION = 2` under its own field name.

**A version-1 sidecar is the on-disk shape of every vault in the field, so
the shipped loader reads BOTH.** `load_and_validate_params` dispatches on the
presence of `sidecar_version`: absent means today's flat v1 shape, which is
the only migration source; `2` means the slots shape. A v2-only loader would reject every vault
in the field, and §13's migration could then never run, because it needs the
v1 vault *open* in order to copy it.

**An older build meeting a v2 file fails closed — but on the required-fields
gate, not the version check, and the difference is what the user sees.** In
`src/finbreak/crypto.py`, `load_and_validate_params` tests
`_REQUIRED_SIDECAR_FIELDS <= data.keys()` before anything reads
`format_version`; a v2 file carries none of the seven flat fields, so that gate
raises first and the version check is never reached. `ui/unlock.py` renders
the resulting `KdfPolicyError` as the security-settings file being *missing or
damaged*, with a suggestion to restore from a backup — over an intact vault.
Verified 2026-08-20 by feeding a v2-shaped sidecar to the real loader.
§13.4 and D8's rollback copy both rest on this being stated accurately.

### 4.5 Vault creation

`FirstRunDialog` gains one step after the existing password/preferences form,
and `AuthService.complete_first_run` grows the envelope:

1. Validate as today (`validate_first_run`).
2. Mint `params`, and a fresh salt per slot.
3. `dek = bytearray(secrets.token_bytes(KEY_LEN))`. **A `bytearray`, not
   `bytes`** — `security-model.md` INV-3 requires a mutable buffer because an
   immutable one cannot be wiped, and `Vault.create` / `open` / `rekey` /
   `export_to` are all annotated `bytearray` already, so `bytes` here is both
   an un-wipeable database key and a red `mypy` stage.
4. Generate the recovery code and derive **KEK-master**. KEK-recovery is
   NOT derived here: deriving it, wrapping the DEK under it and writing the
   slot all happen together at step 9, so Decline costs one Argon2id
   derivation and Keep costs two (§14, §13.5). Where a run does need both,
   they are **two sequential `DeriveWorker` runs**, not one widened run: that
   class takes a single password and emits a single key
   (its `done` signal), and widening that signal would drag every existing
   call site along with it.
5. Wrap the DEK into `slots.master`.
6. `Vault.create(dek, …)`, **with its sidecar write removed.** `create`
   today ends by calling `_write_sidecar(params)`, which serialises the flat
   v1 object — so leaving it alone writes a v1 file that step 7 overwrites,
   or leaves one standing if creation stops in between. Writing the sidecar
   becomes step 7's alone.
7. Write the v2 sidecar, carrying **`slots.master` only**, preserving the
   existing vault-before-sidecar create order (FIBR-0004 INV-5).
8. **Then** show the recovery code, once, with copy and "save to a file"
   affordances, and **Keep** / **Decline** as the two ways out.
9. On **Keep**, add `slots.recovery` and rewrite the sidecar atomically. On
   **Decline** nothing further is written, and the slot never existed.

The code is shown **after** the vault exists, never before: a code displayed
for a vault whose creation then failed is a code the user has carefully stored
for nothing.

**Declining happens at step 8, after the code has been shown** — the only
point at which the user knows what they are declining. The code is generated
either way; deriving KEK-recovery, wrapping the DEK under it and writing the
slot all happen together at step 9 (§13.5), so Decline does none of them and
`slots.recovery` never reaches disk. The DEK, the master slot and the v2 sidecar are written
either way, at step 7.

**That order is not arbitrary.** Writing the recovery slot at step 7 and
deleting it on Decline would put a declined code's slot on disk, in a file
INV-12 asserts does not carry one; asking before step 4 would ask the user to
decide about something they have not seen. Deferring the one write to step 9
avoids both, at the cost of a second atomic sidecar write on the Keep path.

### 4.6 Unlock

`UnlockDialog` gains a second route. The password path is unchanged from the
user's side:

1. Read the sidecar; a v1 sidecar branches to §13.
2. Derive KEK-master from the entered password and `slots.master.salt_hex`.
3. `unwrap_dek` → DEK, or `KeyUnwrapError` → a failed attempt.
4. `Vault.open(dek)`.

The recovery route ("I've forgotten my password") differs only in which slot
it reads, plus the forced password reset afterwards (D6):

1. Normalise and check-symbol-verify the entered code; a bad check symbol is
   reported immediately and **is not counted as an unlock attempt**, because
   it proves a typo rather than a guess.
2. Derive KEK-recovery from `slots.recovery.salt_hex`; unwrap.
3. Open the vault.
4. **Before the main window is usable**, require a new master password,
   re-derive KEK-master against a fresh salt, and re-wrap the same DEK into
   `slots.master`. The DEK does not change, so no re-encryption happens.
5. **Then offer to replace the recovery code** — D5's offer, for the user who
   came this way because they think their copy was exposed. Declinable, and
   declining keeps the existing code live; it is the same one-time display
   § 4.5 step 8 shows. Without this step the offer exists only as § 4.7's
   *Replace* in Settings, which § 15.3 records is not where users look.

**The code field is masked, with a button that shows it** (user decision
2026-12-03, FIBR-0505). It is hidden by default and again on submit. While the
code is shown no text in the field can be selected, and Undo brings no earlier
code back, so it cannot be copied around the auto-clear guard (security-model
T13).

**Both routes are throttled by the same mechanism.** FIBR-0095's
`src/finbreak/ui/_unlock_throttle.py::UnlockThrottle` currently backs off
failed master-password attempts; a recovery route that did not share the
counter would be a way around it. §5 INV-10 makes that a contract rather than
an implementation detail, because it is the kind of thing a later refactor
quietly drops.

### 4.7 Managing the recovery key

A Settings page — `src/finbreak/ui/settings.py` — gains:

- **Add** a recovery key, when `slots.recovery` is absent.
- **Replace** it, invalidating the previous code.
- **Remove** it, behind an explicit confirmation that says plainly what is
  being given up.

All three are gated on the current master password (matching how FIBR-0029's
hint dialog gates on it), under the unlock backoff's shared counter
(`UnlockThrottle.check`, FIBR-0497), and all three are re-wraps: derive a KEK, write or
delete one slot, rewrite the sidecar atomically. The database is untouched.

## 5. Invariants

- **INV-1** — **The installed vault's** SQLCipher raw key is a random DEK,
  never a value derived directly from a credential. **Scope: `vault.db` in
  the application data directory.** It does not fire on the `vault.db`
  *inside* a `.fbk` container, which `BackupService.export_backup` keys with
  `derive_key(backup_password, …)` and which keeps that schedule unchanged
  (§9).
  *Test:* `tests/features/recovery_key/test_envelope.py::test_dek_is_not_derived_from_any_credential`
  — three legs. First, derive KEK-master from the master password and
  `slots.master.salt_hex`, attempt `PRAGMA key` with those bytes, assert the
  vault does **not** open. Second, and this is the one that bites: create two
  vaults with the **same** master password and assert their unwrapped DEKs
  **differ**, which excludes any design deriving the DEK from the credential
  alone. Third, on a **migrated** vault, assert the **pre-migration v1 key no
  longer opens it**. The third leg is what reaches §8.1, and neither of the
  first two does: §8.1 is scoped to migrated vaults, and under it two vaults
  still hold different DEKs because their v1 salts differ — so leg 2 passes and
  the design this spec most wants to exclude ships green. §13.5 records the
  same thing from the other side. The first leg alone can only fail in the
  degenerate case where the KEK is itself the database key, and asking a
  migrated vault the same question is that leg again rather than a new one:
  what §8.1 makes permanent is the OLD key schedule, so the old key is what
  the leg must try.
  *Breaks when:* a code path passes a `derive_key` result to `Vault.create`,
  `Vault.open` or `Vault.rekey` as the database key — which is exactly what
  every such call site does today, so this invariant fails against pre-change
  code.

- **INV-2** — Both slots unwrap to the same DEK, and either alone opens the
  vault.
  *Test:* `tests/features/recovery_key/test_envelope.py::test_both_slots_yield_the_same_dek`
  — unwraps each slot independently, asserts the two byte strings are equal,
  and opens the vault twice, once per route. A third leg re-types the code in
  lower case with `I`, `l` and `O` substituted for `1`, `1` and `0`, and
  asserts it still opens — the transcription property §4.3 selects Crockford
  for, and the leg that fails if the KDF is fed the text instead of the
  decoded value. That substitution is a no-op on a generated code carrying
  neither a `1` nor a `0`, which is roughly one run in five, so the leg is
  paired with a FIXED-alphabet assertion that always bites:
  `decode("I" * 13 + "l" * 14 + "0") == decode("1" * 27 + "0")`.
  *Breaks when:* the two slots are wrapped over different DEKs — for
  instance if §4.5's step 3 is re-run on a retry after step 5 has already
  written one slot.

- **INV-3** — Wrapping is authenticated: any modification to a slot fails
  closed.
  *Test:* `tests/features/recovery_key/test_envelope.py::test_tampered_slot_fails_closed`
  — four legs. Flip one bit in `wrapped_dek_hex`; flip one in `nonce_hex`;
  lower `kdf.memory_kib` and assert **`KdfPolicyError`**; and **rename
  `recovery` to `master`, then unwrap it with KEK-recovery**, asserting
  `KeyUnwrapError`. No vault opens in any case.
  **Only the fourth leg tests the AAD, and the obvious way to write it does
  not.** Unwrapping a renamed slot with KEK-*master* fails whether or not the
  AAD names the slot, because the slot still carries the recovery salt and the
  key is therefore simply wrong — so that version passes against an
  implementation whose AAD is `b""`. Unwrapping with KEK-recovery supplies the
  correct key, correct salt and correct ciphertext, leaving the slot name as
  the only thing that differs.
  **The cost parameters are bound by the derivation, not by the AAD.**
  `KEK = derive_key(credential, salt, params)`, so changing any of them
  changes the KEK and the unwrap fails for that reason alone; naming them in
  the AAD is defence in depth and is not something a test can demonstrate.
  Separately, `ARGON2_MEMORY_FLOOR_KIB` equals the pinned `ARGON2_MEMORY_KIB`
  (both 47104), so any lowering is refused by `validate_params` before
  `unwrap_dek` is reached — which is why that leg asserts `KdfPolicyError`. A
  leg asserting `KeyUnwrapError` there could never pass, and the plausible
  "fix" is to loosen the floor.
  *Breaks when:* an unauthenticated mode is used, or the AAD of §4.2 omits
  the slot name — which the fourth leg above exists to catch, and which
  nothing else in the design would.

- **INV-4** — The sidecar holds no unwrapped key material, no password and no
  recovery code.
  *Test:* `tests/features/recovery_key/test_sidecar_v2.py::test_sidecar_holds_no_unwrapped_secret`
  — asserts the parsed JSON's shape matches the v2 field set exactly **for a
  vault created fresh** — a mid-migration one legally carries
  `migration_pending`, and any migrated one carries `cipher_compatibility`,
  both named in §4.4, and that no value anywhere in it contains the DEK,
  either KEK, the master password or the recovery code in any of hex, base32
  or raw form.
  *Breaks when:* a debug field, a cached derived key or the plaintext code is
  written into the file. This replaces today's
  `test_INV7_sidecar_holds_no_secret`, whose exact-key-set assertion this
  format necessarily breaks (§11).

- **INV-5** — The recovery code is never persisted by the application **of
  its own accord**, in any form, to any plaintext surface. The single
  exception is the file the user explicitly names at the moment of display
  (§4.5 step 8) — that is the user storing their own credential, not the app
  retaining it, and it is the difference between the two that this invariant
  is about.
  *Test:* `tests/features/recovery_key/test_recovery_code.py::test_code_never_reaches_a_plaintext_surface`
  — creates a vault with a known code, then asserts the code appears in no
  byte of `vault.kdf.json`, `window.ini`, the log file, or any other file the
  app wrote under its data directory, in Crockford, hyphenated, normalised or
  raw-bytes form — **excepting a file at a path the test itself supplied as
  the user's choice**, which is the §4.5 step 8 carve-out and the one write
  this invariant permits.
  *Breaks when:* the code is cached to make a "show it again" affordance work,
  or written to `window.ini` beside the password hint — `window.ini` is
  plaintext by design (FIBR-0052 INV-5), so that is the specific mistake with
  a plausible motive behind it.
  **`vault.db` is deliberately excluded from the scan**, and the exclusion is
  the point: the vault is encrypted, so a plaintext search of it cannot fail
  and a leg that cannot fail is not evidence. If the code must be kept out of
  the vault's *contents* too, that is a different invariant needing a
  different fixture — one that opens the vault and searches its tables — and
  this spec does not claim it.

- **INV-6** — The check symbol is a typo detector and carries no security
  weight.
  *Test:* `tests/features/recovery_key/test_recovery_code.py::test_valid_check_symbol_does_not_authenticate`
  — constructs a code with a **correct** check symbol but wrong payload,
  asserts it passes the local check and still fails to unwrap and still fails
  to open the vault.
  *Breaks when:* the check symbol is used to short-circuit the unwrap, making
  a locally well-formed code look accepted.

- **INV-7** — Migration is atomic: at every instant, either the pre-migration
  pair or the post-migration pair opens with the user's password **and reads
  end to end, with every row intact**. There is no window where neither does.
  Opening alone is the weaker check and does not satisfy this: SQLCipher HMACs
  each page independently, so a file damaged past page 1 opens with its schema
  intact and its rows unreachable.
  *Test:* `tests/features/recovery_key/test_migration.py::test_every_crash_point_still_opens`
  — runs the §13 sequence against a real vault, aborting after each of steps
  S1 to S6, and asserts that a fresh app start opens the vault with the
  original password in every case, with every row intact.
  *Breaks when:* the sidecar is replaced before the new database has been
  written and verified, or the legacy salt is dropped from the pending sidecar
  — either one produces a state where the recorded key schedule and the file
  on disk disagree and nothing on disk can reconcile them.

- **INV-8** — Migration preserves every row of every table.
  *Test:* `tests/features/recovery_key/test_migration.py::test_migration_preserves_every_row`
  — seeds a vault across every table, records per-table row counts and an
  ordered digest of each table's contents, migrates, and asserts both are
  unchanged.
  *Breaks when:* `export_to` is given a table filter, or the migration runs
  against a connection with an open write transaction whose contents are not
  yet committed.

- **INV-9** — A recovery unlock leaves the vault with a working master
  password before the main window is reachable.
  *Test:* `tests/features/recovery_key/test_recovery_unlock.py::test_recovery_unlock_forces_a_new_master_password`
  — unlocks by code, asserts the main window is not shown until a new password
  is set, then closes and re-opens the vault with the new password and asserts
  the old one no longer works.
  *Breaks when:* the reset step is made skippable, or the re-wrap writes the
  sidecar before the new password is confirmed.

- **INV-10** — The recovery route is throttled by the same counter as the
  password route.
  *Test:* `tests/features/recovery_key/test_recovery_unlock.py::test_recovery_attempts_share_the_password_backoff`
  — exhausts the password allowance, then asserts a recovery attempt is
  refused by the same backoff; and the reverse, that failed recovery attempts
  advance the counter the password route reads.
  *Breaks when:* the recovery path does not consult the backoff before
  deriving, or does not record a failed unwrap as a failed attempt.
  **Not** when it constructs its own `UnlockThrottle` — that class is
  stateless beyond `window.ini`, opening a fresh `QSettings` per method, so
  two instances share the counter by construction and an invariant written
  against instance identity would test nothing.

- **INV-11** — A stored password hint may contain neither the master password
  nor the recovery code.
  **The check must work without the code, and that constraint decides its
  shape.** INV-5 forbids retaining the code, and the hint is set from
  Settings long after the one-time display, so nothing in memory holds it.
  Instead the hint is scanned for the code's **27-symbol payload**, and each
  candidate is tried with `unwrap_dek` against `slots.recovery`. The payload
  alone is the whole credential — §4.3's check symbol is computed from it — so
  no candidate is filtered on a check symbol (FIBR-0308). A successful unwrap
  proves the hint carries the live code. No candidate, or no successful
  unwrap, and the hint is accepted. **`docs/security-model.md` INV-11 owns
  how the hint is reassembled into candidates**: the user holds the code in
  its display form, `A1B2-C3D4-…`, whose longest unbroken symbol run is four,
  so the raw hint text holds no candidate at all.
  **The trial-unwrap lives in `ui/_password_hint.py`, not in
  `services/password_hint.py`.** That module's own contract is to be pure —
  no Qt, no I/O — and the only sidecar locator, `paths.sidecar_path()`, sits
  in a module that imports PySide6. Reaching it from the policy module would
  buy a Qt import, file I/O and a ~46 MiB derivation inside the one piece of
  this feature that is meant to be testable headless.
  *Test:* `tests/features/recovery_key/test_recovery_code.py::test_hint_rejects_the_recovery_code`
  — asserts a hint containing the real code is rejected, a hint containing a
  well-formed but *wrong* code is accepted, and a hint containing no
  candidate performs no derivation;
  `test_hint_rejects_the_payload_in_every_written_form` asserts the payload
  is caught however it was written, check symbol included or not.
  *Breaks when:* the check is implemented by retaining the plaintext code,
  which breaches INV-5 while appearing to satisfy this one; by scanning the
  raw hint text, which accepts the display form; or by filtering candidates
  on the check symbol, which accepts the payload alone. Note that
  `validate_hint(hint, password)` keeps its two-argument signature (verified
  2026-08-20) — the recovery-slot leg is the caller's, per the seam above.

- **INV-12** — Declining a recovery key still builds the envelope.
  *Test:* `tests/features/recovery_key/test_sidecar_v2.py::test_declining_still_writes_the_envelope`
  — creates a vault while declining, asserts `sidecar_version == 2`, asserts
  `slots.master` is present and `slots.recovery` is absent, then adds a
  recovery key afterwards and asserts **the DEK is byte-identical across the
  add** — unwrap `slots.master` before and after, compare the bytes — which
  is what re-wrap-rather-than-re-encrypt actually means. **Not a hash of
  `vault.db`**: vaults are opened `journal_mode = WAL`, so pages sit in
  `vault.db-wal` until a checkpoint and the main file's bytes move on open
  and close with no logical write at all. A file hash would be flaky in one
  direction and vacuous in the other; an mtime assertion is worse on both
  counts.
  *Breaks when:* declining short-circuits to the v1 format, which is the
  cheap-looking implementation and the one that reintroduces two key
  schedules (D2).

- **INV-13** — No byte of the live pair is modified until a rollback copy
  exists, is complete, and **opens AND reads end to end** with the user's
  current key. Opening alone is the weaker check, for the reason INV-7 gives:
  a copy damaged past page 1 opens with its schema intact and its rows
  unreachable, which is worse than no copy — it is the artefact the user would
  be told to fall back on.
  *Test:* `tests/features/recovery_key/test_migration.py::test_no_swap_without_a_verified_rollback_copy`
  — injects a failure into the copy step, then into its verification, and
  asserts in both cases that **the live sidecar is still the flat v1 record**,
  as well as that the vault still opens with the original password and that
  every table's row digest is unchanged. The sidecar leg is the one that can
  fail: under §13.1's inheritance the other two stay true across an S4 that ran
  with no verified copy, because the resume ladder opens the vault with the
  same password and changes no row — so a test built from those two alone is
  green over the exact breach this invariant names. **Not a hash of
  `vault.db`**, for the reason INV-12 gives: under WAL the main file's bytes
  move on open and close with no logical write, so a byte comparison is flaky
  in one direction and vacuous in the other.
  *Breaks when:* the copy is taken but not opened before S1 proceeds — a
  truncated or short-written copy then reads as a rollback that exists, which
  is worse than none, because it is the thing the user would be told to fall
  back on. Verifying it by reading it END TO END is the whole of the
  difference; an open-probe alone passes the damage this exists to catch.

- **INV-14** — **No database is opened or created at the library's default
  cipher level** (FIBR-0401, amended 2026-09-29). A database opens at the level
  it was written at. Where its own sidecar records a `cipher_compatibility` — a
  migrated or restored vault — that is the level. Every other database opens at
  `LIVE_VAULT_CIPHER_COMPAT` (4): every vault created fresh, the v1 `vault.db`
  still under a migration-pending sidecar (whose recorded level describes the
  replacement, not this file), and the `.pre-v2` copy. `Vault` applies it
  whenever a caller passes no level, in `create` and in `open`, so every call
  site that passes none inherits it. Every vault finbreak has created was
  written under SQLCipher 4's defaults, which are level 4, so the pin changes
  no file on disk; it removes the dependence on a default a `sqlcipher3-wheels`
  bump could move. `LIVE_VAULT_CIPHER_COMPAT` is its own constant, defined by
  the literal 4, and never changes: raising `SQLCIPHER_COMPAT` to export at a
  newer level must not change the level an unrecorded database opens at.
  *Test:* move SQLCipher's process-wide default to level 3
  (`PRAGMA cipher_default_compatibility = 3`). A vault created before the move
  still opens. A vault created during it opens after the default is put back.
  With `finbreak.vault.SQLCIPHER_COMPAT` patched to 3, a vault created fresh
  opens on a raw
  connection that issues `PRAGMA cipher_compatibility = 4`; and `vault.py`
  defines `LIVE_VAULT_CIPHER_COMPAT` by the literal `4`, asserted from its
  source rather than its value.
  *Breaks when:* the pin is applied on open but not on create — a vault
  created while the default is moved is then written at a level no open uses.

- **INV-15** — **The rollback offer says when the copy was taken, and that
  everything changed since is lost** (FIBR-0423, amended 2026-10-01).
  `RollbackAvailableError.taken_at: str | None` is the copy's SIDECAR half's
  `st_mtime` as `datetime.fromtimestamp(st_mtime, UTC).isoformat()` — the
  form `format_timestamp` takes — or `None` where it cannot be read. Every
  site that raises the error sets it. The offer shows it
  in the operating system's zone and date-and-time format, and says that
  anything added or changed after it is lost and that a newer backup keeps
  it. With `None` it keeps the loss sentence and drops the date. § 13.3 says
  why each choice.
  *Test:* `tests/features/recovery_key/test_migration.py::test_FIBR0423_rollback_offer_carries_when_the_copy_was_taken`
  — parametrised over the three branches that raise the error (branch 1's
  unreadable vault, branch 2's cannot-compare refusal, the terminal branch):
  sets the copy's two halves to two DIFFERENT past file times and asserts
  `taken_at` is the sidecar half's in each. `tests/features/recovery_key/test_recovery_unlock.py::test_FIBR0423_offer_names_the_date_and_the_loss`
  — raises the error with a known instant and asserts the question holds
  `format_timestamp(<instant>, "system", "system", "system")` and the loss
  sentence; with `None`, the loss sentence and no date. The suite's
  `spec.md` numbers its own invariants from INV-14 on, so this enters it as
  its next free number with `Source: FIBR-0019 INV-15`.
  *Breaks when:* the date comes from anything but the copy — the live vault,
  or the moment of the unlock — and the offer calls a weeks-old copy current.
  Or the loss sentence goes, and a user restores the copy over everything
  recorded since without being told.

## 6. Failure modes

| Assumption | When it breaks | Behaviour required |
|---|---|---|
| The sidecar parses and is v1 or v2 | Truncated, hand-edited or from a newer build | `KdfPolicyError`, as today. Refuse to open. Never rewrite or delete the file — a user with a corrupt sidecar and an intact database still has recoverable data, and overwriting it is what makes the loss permanent. |
| The slot RECORD is well formed | A nonce, wrapped-DEK or salt of the wrong length in that slot — or, for an optional slot, a record too damaged to parse (odd-length or non-string hex, a missing field, not an object), which is carried unparsed and written back unchanged (audit 2026-09-27 row 25) | `KdfPolicyError` from `validate_slot`, refusing **that route only** and **without advancing the throttle** — "this record is damaged" is a different thing to say than "wrong credential", and `read_sidecar_v2` hard-fails on `master` alone precisely so a damaged optional slot does not bar the routes that still work. |
| The supplied credential unwraps its slot | Wrong password, wrong code, or a well-formed slot whose ciphertext does not authenticate | `KeyUnwrapError`, reported to the user as a failed attempt with no distinction between the causes (§4.2). Advance the shared throttle. |
| The DEK opens the database | Slot unwrapped but SQLCipher refuses | The pairing is broken — sidecar and database are from different vaults, or the database is damaged. Refuse, and point the user at restore-from-backup — **unless the sidecar says `migration_pending` and a verified `.pre-v2` pair is beside the vault**, in which case § 13.3's terminal branch offers the rollback instead, which is the whole return on D8. Do **not** offer the destructive reset from this state; it is indistinguishable to the user from a wrong password, and the consequences differ absolutely. |
| There is memory to open the database | SQLite runs out, in a plain statement (`MemoryError`) or in SQL inside another (an `OperationalError` told only by its text) | `Vault.open` and § 13.3's ladder raise `MemoryError` for both. `integrity_check` can also answer a shortage as text, `error code=7`, over an intact file. So where a ladder read fails, `cipher_integrity_check` decides between damage and a shortage: only a row about a page's own bytes is damage, and an "error reading" row is the disk's (FIBR-0583). Name the memory on either route, without advancing the throttle: it says nothing about the credential or the file (FIBR-0571). |
| The disk lets the database open | Disk full, read-only or failing, or another program's lock outlasting the wait: a SQLite storage or lock code, or the same words under the generic code from SQL inside another statement | `Vault.open` and the ladder raise `OSError` for both. Name the disk on either route, on the terms of the row above: no throttle charge, no word of a damaged vault, and no offer of an older copy (FIBR-0581). Where nothing opens and the disk will not give up the older copy either, name the disk too (FIBR-0588). |
| Migration completes | Power loss, kill, disk-full at any of S1–S6 | §13's resume rules. INV-7 is the contract. |
| The vault is two files | It is four: vaults are opened `journal_mode = WAL`, so `vault.db-wal` and `vault.db-shm` exist alongside | A `-wal` written under the OLD key surviving S5 would have SQLite recover the NEW database from it. S5 closes both connections and removes the siblings before the swap. A `-journal`, which a crash before the switch to WAL leaves, is treated the same way (FIBR-0578). `security-model.md` INV-12 counts them all as part of the vault's on-disk footprint. |
| The rollback copy can be written and **read end to end** | Disk full, or the copy does not read end to end (`PRAGMA integrity_check`, not an open-probe — a copy damaged past page 1 opens with its schema intact and its rows unreachable) | Abort before S1. Nothing has been touched, so the vault is exactly as it was; report it and let the user free space and retry. **Never proceed without it** — that is INV-13, and a migration that skips its own safety net when the disk is tight is one that skips it exactly when it is most needed. |
| Disk has room for a second copy | Disk full during S1 | The original pair is untouched, so the vault still opens. But `export_to` pre-creates its target `O_EXCL` and unlinks nothing on failure, so a partial `vault.db.migrating` survives — which is why S1 unlinks any existing one before it starts. Without that, every later attempt raises `FileExistsError` and the migration wedges permanently. |
| The recovery slot exists | User declined, or removed it | The recovery route is not offered. The "forgot password" affordance shows the backup-restore and start-over routes only, exactly as today. |
| The user still has the code | They lost it too | Nothing changes: FIBR-0018 restore and FIBR-0030 reset remain, unchanged and still the last resorts. This spec adds a route; it removes none. |

## 7. Tests

New suite `tests/features/recovery_key/`, with `spec.md` beside it per
`docs/standards/testing.md`. One file per concern:

| File | Locks | Runs headless |
|---|---|---|
| `test_envelope.py` | INV-1, INV-2, INV-3 | yes — `keywrap` and `crypto` are Qt-free |
| `test_sidecar_v2.py` | INV-4, INV-12 | yes |
| `test_recovery_code.py` | INV-5, INV-6, INV-11 | INV-5 and INV-6 yes — `recovery_code` is pure. **INV-11 no**: its trial-unwrap seam lives in `ui/_password_hint.py`, which imports Qt, so that test needs `qtbot`. |
| `test_migration.py` | INV-7, INV-8, INV-13, INV-15's `taken_at` | yes — vault-level, no UI |
| `test_recovery_unlock.py` | INV-9, INV-10, INV-15's offer text | needs `qtbot` |
| `tests/features/vault/test_vault.py` | INV-14 | yes — vault-level, no UI |

**Every one of these must be seen to fail before the change exists**
(`testing.md` § 1). These fail against today's code
for reasons already established rather than assumed: INV-1 because every current
call site passes a derived key as the database key (§2.1); INV-11 because
nothing today can reach `slots.recovery` to trial-unwrap a candidate, there
being no such slot (§5); INV-4 because the current sidecar has seven flat
fields (§4.4); INV-12 because no `sidecar_version` field exists today at all
(§4.4); INV-13 because no migration exists to take a
rollback copy before; and INV-14 because nothing pins the level today, so a
vault created at the default fails to open once the default moves (measured
on SQLCipher 4.12.0, 2026-09-29); and INV-15 because `RollbackAvailableError`
carries no `taken_at` and the offer names no date.

**Registration.** `recovery_key` must be added to `_NO_PROSE` in
`tests/features/prose_checks/test_prose_checks.py` — that suite fails if any
directory under `tests/features/` is in neither ledger. It reads no tracked
document, so `_NO_PROSE` is the correct half.

**Not claimed.** These tests do not establish that the construction is
cryptographically sound; they establish that the implementation matches this
document. Soundness rests on AES-256-GCM and Argon2id as used, and § 10 says
so rather than naming a test that would imply otherwise.

## 8. Alternatives considered (and rejected)

### 8.1 Keep the derived key as the DEK for migrated vaults

Declare the existing Argon2id output to *be* the DEK and wrap it under a
freshly salted KEK. No re-encryption, so §13 disappears entirely and INV-7 and
INV-8 with it — by far the cheapest option.

**Rejected** because it leaves two key schedules in the field permanently: a
migrated vault's DEK is password-derived and reproducible without the
envelope, a new vault's is random. Every later change — FIBR-0020's slot, a
credential rotation, an audit — then has to reason about both, and 1.0 is
where that fork becomes permanent. The saving is real; the cost is paid
forever.

### 8.2 In-place `PRAGMA rekey` for the migration

`Vault.rekey` exists, is proven (FIBR-0014 D4) and is already used by
`BackupService.restore_backup`. One call would migrate a vault.

**Rejected** because it mutates the only copy. A crash mid-rekey leaves a
partially re-encrypted database and no route back, which is the one outcome
this whole spec exists to prevent. §13's copy-verify-swap costs one temporary
file and makes INV-7 achievable.

### 8.3 Other recovery-code formats

**Hex or base64** — shorter to implement, and both include characters that are
routinely mistranscribed from paper (`0`/`O`, `1`/`l`, and base64's
case-sensitivity and `+`/`/`).

**Words from a wordlist** (BIP-39 style) — the most transcribable option and
genuinely good. Rejected for two reasons: 135 bits is twelve or thirteen
words, which is long to display and long to type; and a wordlist is a
localisation surface this project would then own forever.

**A shorter code, 64 or 80 bits** — Rejected: the code is a full-strength
credential to a financial vault, protected by nothing but its own entropy. The
saving is four characters.

### 8.4 An OS-keychain-held data key

Rejected already in `docs/decisions/0003-sqlcipher-local-only-storage.md`, as
"convenient but ties data to the keychain and weakens the 'your password is
the only key' guarantee".

**Still rejected**, and the ADR's reasoning is untouched by this spec — but
its *conclusion* is not. This spec does weaken "your password is the only
key", deliberately, to "your password or your recovery code, both held by
you". The difference from the keychain option is that the second credential
never leaves the user's hands and is not tied to a platform service. §11
records the new ADR this requires; that reversal must be written down, not
inferred from this section.

## 9. Out of scope

- **Changing the master password as an ordinary settings action.** This spec
  makes it a 32-byte re-wrap rather than a re-encrypt, so it becomes nearly
  free — but it is a separate user-visible capability. **No roadmap id tracks
  it today** (checked 2026-08-20 by `roadmap_query query:"master password"`,
  which returns seven bullets, none of them this). It needs filing.
- **Biometric unlock** — FIBR-0020. It becomes a third slot; this spec fixes
  nothing about it beyond leaving `slots` an open map.
- **Rotating the DEK itself.** That is a re-encrypt, and nothing here requires
  one.
- **Re-shaping the `.fbk` container.** Its inner `vault.db` stays keyed
  directly by `derive_key(backup_password, …)` — it is a transport format
  opened once by `restore_backup`, not an installed vault with credentials to
  add, so an envelope would buy it nothing. What *does* change is where a
  restore lands: §11 requires `restore_backup` to install a v2 vault.
- **Recovering a vault whose sidecar is lost.** Out of scope permanently: the
  wrapped DEK lives only there, which is what makes the design sound.
- **Multi-device or escrow recovery.** Contradicts the local-only posture of
  ADR-0003, which this spec does not otherwise disturb.
- **Cross-version `.fbk` restore coverage** — FIBR-0302, already filed, and
  made more pressing by this change (§11).

## 10. What checks this

| Rule | What catches a breach |
|------|----------------------|
| INV-1 | `tests/features/recovery_key/test_envelope.py::test_dek_is_not_derived_from_any_credential` |
| INV-2 | `tests/features/recovery_key/test_envelope.py::test_both_slots_yield_the_same_dek` |
| INV-3 | `tests/features/recovery_key/test_envelope.py::test_tampered_slot_fails_closed` |
| INV-4 | `tests/features/recovery_key/test_sidecar_v2.py::test_sidecar_holds_no_unwrapped_secret` |
| INV-5 | `tests/features/recovery_key/test_recovery_code.py::test_code_never_reaches_a_plaintext_surface` |
| INV-6 | `tests/features/recovery_key/test_recovery_code.py::test_valid_check_symbol_does_not_authenticate` |
| INV-7 | `tests/features/recovery_key/test_migration.py::test_every_crash_point_still_opens` |
| INV-8 | `tests/features/recovery_key/test_migration.py::test_migration_preserves_every_row` |
| INV-9 | `tests/features/recovery_key/test_recovery_unlock.py::test_recovery_unlock_forces_a_new_master_password` |
| INV-10 | `tests/features/recovery_key/test_recovery_unlock.py::test_recovery_attempts_share_the_password_backoff` |
| INV-11 | `tests/features/recovery_key/test_recovery_code.py::test_hint_rejects_the_recovery_code`, `::test_hint_rejects_the_payload_in_every_written_form` |
| INV-12 | `tests/features/recovery_key/test_sidecar_v2.py::test_declining_still_writes_the_envelope` |
| INV-13 | `tests/features/recovery_key/test_migration.py::test_no_swap_without_a_verified_rollback_copy` |
| INV-14 | `tests/features/vault/test_vault.py::test_FIBR0401_no_vault_depends_on_the_library_cipher_default` |
| INV-15 | `tests/features/recovery_key/test_migration.py::test_FIBR0423_rollback_offer_carries_when_the_copy_was_taken`, `tests/features/recovery_key/test_recovery_unlock.py::test_FIBR0423_offer_names_the_date_and_the_loss` |
| The construction is cryptographically sound | **nothing** — no test in this project can establish that. It rests on AES-256-GCM and Argon2id as used, and on §4.2's AAD binding being complete. The mitigations are that no primitive is hand-rolled and that `bandit` and `pip-audit` run in the gate; neither reads a design. |
| The user actually stored the recovery code | **nothing** — unknowable to the app. §4.5's acknowledgement step records only that a screen was dismissed. This is a real limit, not a defect, and the honest mitigation is copy that says what is being given up rather than a checkbox that implies proof. |
| The recovery code is not written down somewhere insecure | **nothing** — outside the trust boundary (`docs/security-model.md` § 4). |
| The user has not lost both credentials | **nothing** — FIBR-0018 restore and FIBR-0030 reset remain the last resorts, unchanged. |
| The migration ran at all on a given user's machine | **nothing** at the time of writing — the app has no telemetry and will not gain any. A vault that never gets unlocked never migrates, which is harmless but means "every field vault is v2" is not a statement anyone can make. §15 raises what, if anything, 1.0 should do about it. |

Five of twenty rows say `nothing`. **Three** of the five are limits of
what software can know about a human — whether the user stored the code,
stored it safely, and has not lost both credentials — and are recorded rather
than fixed. A fourth, whether a given user's vault migrated at all, is a
telemetry limit this project will not close. The fifth — that the
construction is cryptographically sound — is the one a reviewer should press
on.

## 11. Cross-doc impact

Everything here changes **in the same release as the code**. A row still
outstanding asserts the opposite of what this spec builds; a row already
amended is kept **for the record, not as outstanding work** — `FIBR-0014.md`
D4, `security-model.md` INV-3 and INV-12 have landed, and re-applying one
leaves two amendment paragraphs a later reader has to reconcile.

| Document | Change |
|---|---|
| `docs/decisions/0003-sqlcipher-local-only-storage.md` | **A new ADR is required** (next free number, ADR-0011). ADR-0003 records under Negative that "a forgotten master password means unrecoverable data", mitigated by backup export and first-run warning copy. This spec reverses that. The new ADR states the grounds and the new guarantee; ADR-0003 gets a `Superseded in part by` line. FIBR-0019's roadmap entry requires an ADR at spec time. |
| `docs/specs/FIBR-0004.md` | INV-7 says "the sidecar contains only the salt (hex) + non-secret KDF parameters + format version", and §5 of that spec records the exact seven-field shape. Both become false. Amend to *no unwrapped key material*; do not delete the invariant, the property still holds in its weaker form. |
| `docs/specs/FIBR-0014.md` | D4 prescribes the restore path this change replaces — mint fresh `KdfParams`, derive the new master key from that salt, rekey, and "persist **that same** `KdfParams` as the new sidecar". After this, restore mints a DEK and persists a v2 slots sidecar. Left standing, D4 remains the canonical contract for exactly the code the row below changes, and the next reader of `docs/specs/FIBR-0014.md` rebuilds the v1 path. |
| `docs/security-model.md` § 5 INV-11 | It reads "A stored password hint never contains the master password verbatim", and names `services/password_hint.validate_hint` as the falsifying surface. This spec widens the guarantee to the recovery code and moves the new leg into the hint pair's I/O half. Both halves of that row need amending in `docs/security-model.md`. |
| `docs/security-model.md` § 5 | INV-2 says Argon2id derives a 32-byte output — "SQLCipher's raw-key size; these two lengths are finbreak's own choices". After this it derives a KEK and SQLCipher's key is the DEK. INV-3's key-lifetime clause must cover the DEK and both KEKs. New invariants for the envelope and for the recovery code. |
| `docs/security-model.md` § 5 INV-12 · `services/auth.py::reset_vault` | INV-12 promises the destructive reset removes the vault's complete on-disk footprint, and §13 adds two more complete, still-openable copies to it: the `.pre-v2` pair and `vault.db.migrating`, each with its own WAL siblings. A `.pre-v2` pair opens under the password in force when the migration began, so a reset that leaves one hands the old vault to anyone holding a password the user has since changed. Both INV-12 and `reset_vault`'s enumeration need the artefacts. |
| `docs/security-model.md` § 1 | A2 reads "Unlocks everything. Never stored anywhere." — still true of the password, but no longer the whole story. A3 describes the derived key as what "Decrypts the vault; lives only in memory while unlocked" — it now decrypts a *slot*, not the vault. A new asset row for the recovery code. |
| `docs/glossary.md` | The Master password entry ends "Never stored; no recovery if forgotten." — the last clause is reversed. Add "recovery key", "data key (DEK)", "key-encryption key (KEK)". |
| `src/finbreak/ui/first_run.py` | The warning reads "There is no password recovery — if you forget this password," and continues "your data cannot be recovered." It becomes false the moment this ships. User-facing and load-bearing; it changes in the same commit. |
| `CLAUDE.md` | § Module map gains `keywrap.py` and `services/recovery_code.py`. |
| `README.md` | The security section must not still say the password is the only key. |
| `CHANGELOG.md` | A user-facing entry saying plainly what the recovery code is, and that existing vaults upgrade automatically on next unlock. |
| `tests/features/vault/test_vault.py` | `test_INV7_sidecar_holds_no_secret` asserts the exact seven-field key set and necessarily fails. Replaced by INV-4's test, not deleted — the property still matters, the shape changed. |
| `tests/features/prose_checks/test_prose_checks.py` | `recovery_key` added to `_NO_PROSE` (§7). |
| `src/finbreak/models.py` | `FORMAT_VERSION` stays `1` and keeps belonging to the `.fbk` params record; a separate `SIDECAR_VERSION = 2` carries the vault sidecar's version, under its own `sidecar_version` field, and `KdfParams.to_sidecar_dict()` must not start stamping the new one (§4.4). Bumping the shared constant breaks every `.fbk` restore. |
| `src/finbreak/ui/_password_hint.py` | Gains the recovery-slot trial-unwrap for INV-11 — it is the I/O half of the hint pair, and `services/password_hint.py` stays pure. |
| `src/finbreak/vault.py` | `create` ends by calling `_write_sidecar(params)`, serialising the flat v1 object. §4.5 step 6 says to remove that write; **what shipped puts it behind `write_sidecar: bool = True`, with first-run passing `False` (§13.5)** — deleting it outright would break every v1 fixture §13's migration tests build from. `close` also needs the WAL siblings dealt with at §13's S5. |
| `src/finbreak/services/backup.py` | `restore_backup` re-keys a restored copy with `rekey(master_key)`. It must instead mint a DEK and write a v2 sidecar, or a restore silently produces a v1 vault — reintroducing exactly the second key schedule D2 exists to prevent. **This is the interaction most likely to be missed.** |
| ROADMAP | FIBR-0302 (no test restores a `.fbk` from an earlier release) becomes materially more urgent: this change alters what a restored vault looks like. |

## 12. Cold-eyes loop log

| Loop | Date | Lanes | Q1 | Q2 | Q3 | Q4 | Outcome |
|------|------|-------|----|----|----|----|---------|
| 1 | 2026-08-20 | 3, cold — genre spec, packet 138 KB / 45 windows, zero-check clean | 5 | 3 | 2 | 1 | **Eleven verified, eleven fixed; none dismissed.** **Two findings came back from all three lanes independently**, the strongest signal the loop produced. First: INV-11 requires the plaintext recovery code to check a hint against it, while INV-5 forbids retaining it and the hint is set from Settings long after the one-time display — so the check had no input at all. Rewritten to need no stored code: scan the hint for a check-symbol-valid Crockford candidate and trial-unwrap it against `slots.recovery`. Second: §4.3 excluded `U` from the alphabet while specifying a **mod-37** check symbol, whose alphabet is the 32 data symbols plus `*~$=U` — so two builders emit different codes and a code written on paper under one is rejected by the other, permanently, since D5 makes it valid forever. **The best single finding was a false claim about the tree**: §4.5 called `Vault.create` *unchanged apart from what it is handed*, and `create` ends by calling `_write_sidecar(params)`, which serialises the flat v1 object — a conformer would have shipped first-run writing a v1 sidecar, the exact second key schedule D2 exists to prevent. **Two more were migration defects that would have wedged a user's vault**: `export_to` pre-creates `O_EXCL` and unlinks nothing, so an interrupted S1 leaves debris that makes every retry raise `FileExistsError` (S1 now unlinks first); and a vault is four files, not two — `journal_mode = WAL` means a `-wal` written under the OLD key would survive S5 and have SQLite recover the new database from it (S5 now closes both connections and removes the siblings). Also fixed: INV-10's *Breaks when* named instance identity, but `UnlockThrottle` is stateless beyond `window.ini` so two instances share the counter by construction and the invariant would have tested nothing; §4.4's "moves to reading `kdf`" read as a v2-only loader, which would reject every vault in the field and leave §13's migration unable to run; INV-1 was unqualified and false of the `.fbk` container's credential-derived key; §15's release arithmetic said `0.2.0` where versioning.md § 4.2 sends a § 3.2 MINOR shifted down one place to PATCH; and INV-12's SHA-256-of-`vault.db` witness is flaky under WAL, replaced by comparing the unwrapped DEK. Three collateral items swept and fixed. **One defect was mine, in the brief**: the packet asserted `roadmap_query` returns ten bullets where it returns seven — two lanes flagged it and correctly declined to file it; corrected before loop 2, per *a lane finding that contradicts the brief is evidence against the brief first*. |
| 2 | 2026-08-20 | 3, cold — identical brief, packet rebuilt from disk | 1 | 4 | 4 | 2 | **Eleven verified, eleven fixed; none dismissed. Five of the eleven landed on text loop 1 wrote** — the collateral pattern, at 45%. **All three lanes found the same defect again**: INV-11's trial-unwrap was placed inside `services/password_hint.py`, whose own contract is to be pure — no Qt, no I/O — while the only sidecar locator sits in a module importing PySide6. The seam moved to `ui/_password_hint.py`, which is the I/O half of that pair. **The two best findings were test clauses that could not fail.** INV-1's test derived KEK-master and asserted the vault does not open — which is equally true under §8.1's *rejected* design, so the implementation this spec most wants to exclude would have shipped green against the invariant meant to exclude it; a second leg now creates two vaults under the same password and asserts their DEKs differ. And INV-3's tamper leg lowered `kdf.memory_kib` to test the AAD binding, but `ARGON2_MEMORY_FLOOR_KIB` equals the pinned `ARGON2_MEMORY_KIB` (both 47104), so any lowering is refused by `validate_params` before `unwrap_dek` is reached — the leg could never pass, and the plausible fix is to loosen the floor, weakening the guard the leg was testing. **One Q1, verified by running it**: §4.4 and §13.4 claimed an older build meets a v2 sidecar on the version check. It does not — the required-fields gate fires first, so the user is told the file is *missing or damaged* and pointed at a restore over an intact vault, which is the premise §15.3 was deciding on. Fed a v2-shaped sidecar to the real loader to confirm. **The largest gap was a whole population**: §13 migrated a vault and never said whether it gets a recovery slot, so the feature would have shipped to nobody who already had data (now D7). Also fixed: `secrets.token_bytes` is immutable where every key parameter is annotated `bytearray` and security-model INV-3 requires a wipeable buffer; `models.FORMAT_VERSION` is shared with the `.fbk` params record, so bumping it to 2 would break every backup restore (a separate `SIDECAR_FORMAT_VERSION` now carries the sidecar); INV-4's *exactly* contradicted S3's two migration-only fields; §13.4 settled a limb §15.1 calls open; INV-11 scanned for a 28-symbol run in a code displayed with hyphens every four; and `DeriveWorker` emits one key per run, so two KEKs are two sequential runs. Four mechanical corrections rode along, including a sidecar-growth estimate of "under 300 bytes" replaced by a measured 480. Four collateral items swept; two more were introduced by this loop's own fixes and caught by 4c before the commit. |
| 3 | 2026-08-20 | 3, cold — identical brief, packet rebuilt from disk | 0 | 4 | 4 | 1 | **Nine verified, nine fixed; none dismissed. CAP REACHED** (3, this project's override for every genre). **A CALM cap: 3 of the 9 landed on text this run wrote (33%)**, measured by `git log -S` on each finding's anchor — down from 45% at loop 2, so the document held more defects than the cap held loops and shipping is the right exit. Not one Q1: every defect this loop was a contradiction, an unspecified decision, or a test that could not fail. **All three lanes found the same defect**: `validate_params`' FIRST check is `format_version != FORMAT_VERSION`, and §4.4's v2 file also carried a `format_version`, so a per-slot `KdfParams` built from the file would refuse every v2 vault — shown to the user as a damaged file over an intact vault. The field is renamed `sidecar_version` rather than documented around, which removes the collision instead of warning about it. **The deepest finding took two lanes and a settled disagreement.** INV-3's tamper test claimed to lock the AAD binding; it could not. Renaming a slot and unwrapping with KEK-master fails because the slot keeps the recovery salt, so the key is simply wrong — green against an implementation whose AAD is `b""`. And the cost parameters are bound by the derivation, not the AAD, since they are inputs to `derive_key`. One lane read the memory floor as blocking the leg and another read it as reaching `unwrap_dek`; both were right about the mechanism and only the second finding was the defect. The rename leg now unwraps with KEK-**recovery**, leaving the slot name as the only difference, and the spec says outright that the cost binding is defence in depth a test cannot demonstrate. **Two lanes each found the two migration defects.** §13 never said where the migration gets the plaintext master password — and it cannot: `_on_derived` hands `complete_unlock` the derived key only. And S3 preserved the v1 salt but not the v1 COST parameters, which `crypto.py`'s own comment says an existing vault records below a later-raised pin; after any pin raise the resume path would derive the wrong key and refuse an intact vault, the exact loss INV-7 forbids. Both are answered by one decision, now §13.1: `slots.master` inherits the v1 salt AND costs, so the key already derived at unlock IS KEK-master — no re-derivation, no password plumbing, no pin hazard, and `legacy_salt_hex` deleted as the same fact written twice. Also fixed: a mistyped password on a migration-pending vault fell through the whole resume ladder and told the user their vault was corrupt (§13.3 gains a step 0); §11 omitted `docs/specs/FIBR-0014.md`, whose D4 is the canonical restore contract this change falsifies, and security-model INV-11, which this spec widens; the decline point was contradictory between D3, D7 and §4.5 (now one write at step 9, on Keep); and `export_to` pins `cipher_compatibility` where `create` does not, so a migrated vault would become unopenable the moment a wheel bump moves the default. §13 renumbered to four subsections; four collateral items swept, two more caught by 4c before the commit. |
| 4-amendment | 2026-08-20 | 3, cold — identical brief; re-arm loop for the D8 amendment, per CLAUDE.md rule 14 | 0 | 5 | 1 | 0 | **Six verified, six fixed; none dismissed. A VIOLENT ratio: five of the six landed on text written earlier in this same session** — three on loop 3's repairs, two on the D8 amendment itself, measured by `git log -S` on each anchor. **The run stops here and the document goes to implementation**; a fifth cold loop would mostly repair this loop's repairs, and there is nothing in the evidence to suggest it would stop. **All three lanes found the same two defects.** Loop 3 renamed the sidecar's version field to `sidecar_version` to break a collision with `validate_params`' first check, and INV-12 was left asserting `format_version == 2` — a key the file no longer carries, whose cheapest green is to stamp the very value the rename exists to prevent. And loop 3's `cipher_compatibility` field was given no position in §4.4's schema while INV-4 asserts the v2 shape *exactly*, so that test would have gone red on every migrated vault — i.e. on every vault in the field — with "stop recording the cipher level" as the plausible repair, which is the protection loop 3 added it for. **The amendment contradicted itself twice within the hour.** §13.4 promised a downgrading user "finds an intact `.pre-v2` pair waiting" while S6 deletes it on success, so the rollback covers the conversion window and nothing after it — now stated in D8's scope, §13.3's branch and §13.4 alike, rather than implied three different ways. And INV-13 asserted `vault.db` is byte-identical across the copy step, which is the exact witness INV-12 had ruled out two loops earlier under WAL. **The best non-collateral finding was two lanes on the same gap**: §4.1 wrote `derive_key(recovery_code, ...)` and the document never said whether the KDF eats the decoded value or the normalised text. Crockford decodes `I`/`L` to `1` and `O` to `0`, so text-derivation gives a correctly-transcribed code a different key and refuses it — discarding the entire reason §4.3 chose that alphabet, and silently falsifying D4's promise that the display form can change freely. Pinned to the 17-byte decoded payload, check symbol excluded, with a transcription leg added to INV-2. Also fixed: the "that constant is shared" antecedent pointed at the new constant rather than `FORMAT_VERSION`, and after the rename a v2 file lacks all seven v1 fields rather than six. |
| 5 | 2026-09-06 | 3, cold — genre pinned `spec`, packet 72 KB / 14 windows, `spec_lint` + `doc_integrity` clean and every check actually run | 2 | 3 | 4 | 1 | **Ten verified, ten fixed; none dismissed. First loop of a NEW run**, gating FP05's amendment to § 13.3 branch 2. **All three lanes independently found the same defect, and it was that amendment's own**: branch 2 was rewritten as three CASES, and a replacement that reads end to end and then declines its own counts matched none of them — so a builder folds it into the delete branch and destroys the one complete copy, which is the exact FIBR-0337 H1 class the third bullet was added to stop. Restated as a RULE: delete only on positive evidence about the replacement, and treat every unavailable count set as cannot-compare. **Two lanes each found the two branch-3 defects, and the code names both gaps in its own docstring**: § 13.3 said only "Restart from S1" while `_ensure_rollback_copy` reads "INV-13 carries no carve-out for the resume path", and the retake REBUILDS the sidecar half because past S4 the live sidecar is the migration-pending one — a byte copy makes "rollback" restore the stalled state. Two lanes also found S1's "Generate the DEK" reads as minting a second DEK on the restart, which would leave the pending sidecar wrapping one no file answers to. **The best single finding was a test clause that cannot fail**: INV-1 claimed leg 2 excludes § 8.1, and it cannot — § 8.1 is scoped to migrated vaults, and under it two vaults still hold different DEKs because their v1 salts differ. A third leg was added and `mutation_probe` confirms it kills that design. **My own first draft of that leg was wrong** and 4a step 3 caught it: it asserted DEK ≠ KEK-master, which is leg 1 again; the leg that bites tries the PRE-migration key against the migrated database. Also fixed: INV-7's headline said "opens" where its own test says "with every row intact", so a builder would have used the weak check branch 1 rejects; INV-13's test clause omitted the sidecar leg that is the only one able to fail (the test has it, the spec did not describe it); § 13.3's implementation note said "the slot" where FP05's M1 fix requires the MASTER slot; `Slot` was a return type named nowhere else, leaving the v2 sidecar's record bound to an invention; S0 copied two files where a vault is four, which is what INV-13 means by *complete*; and § 15.2 listed two routes to a v1 vault while `Vault.create`'s `write_sidecar` keyword is a third and defaults on. Three lane open questions settled as non-findings: `validate_params`' first check IS `format_version`, the two Argon2 constants ARE equal today, and the restore DOES record `cipher_compatibility`. |
| 6 | 2026-09-06 | 3, cold — identical brief, packet rebuilt from disk | 0 | 7 | 2 | 1 | **Ten verified, ten fixed; none dismissed. Three of the ten landed on text loop 5 wrote (30%).** Not one Q1: every defect was two passages disagreeing, an unspecified seam, or a test clause that could not fail. **All three lanes found the same one, and it was loop 5's own**: INV-1's leg count still read *two legs* while three were enumerated, and INV-3 four lines down uses its count as the build instruction — so a builder writes two and omits the only leg reaching § 8.1. **Two lanes found the other half of that fix**: § 13.5 still said leg 2 *fires on a non-fresh salt, which is what § 8.1 actually is*, the exact opposite of what loop 5 wrote into § 5 — and § 8.1 keeps each vault's own v1 salt, which is per-vault random, so leg 2 cannot fire there either. **The sharpest pre-existing finding**: INV-13 required a copy that *opens*, where loop 5 had just widened INV-7 to *opens and reads end to end* for the same damage class — and S0's abort condition said *if it does not open* while `verify_rollback_copy` runs a full `integrity_check`. Both now state the full read. Also fixed: § 13.2's S6 deletes the rollback pair on S2's word while § 13.3 says S2 cannot have seen damage arriving after it — not an inconsistency, and the straight-through path's exemption (one uninterrupted call, so no crash intervened) is now stated rather than left to be re-derived; the terminal bullet named no seam where the UI binds to `RollbackAvailableError` and `restore_pre_upgrade_copy`; INV-11's 28-symbol candidate left its alphabet unstated, so a data-alphabet scan silently accepts the ~5-in-37 codes whose check symbol is punctuation — the breach it forbids; § 4.5 said the code is *wrapped either way* where Decline now wraps nothing; INV-2's transcription leg is a no-op on a code carrying no `1` or `0` (about one run in five) and its fixed-alphabet companion was undescribed; and § 11 carried no row for INV-12 / `reset_vault` while gaining a row that still prescribed deleting `Vault.create`'s sidecar write, which § 13.5 reversed. **Collateral swept into the feature contract**: `tests/features/recovery_key/spec.md` carried both the *two legs* count and INV-13's *opens*. **One out-of-scope finding filed as FIBR-0338** rather than corrected in passing: two files cite the retired global rule 5, and one of them is a contract document with its own gate. |
| 7 | 2026-09-06 | 3, cold — identical brief, packet rebuilt from disk and extended with `_finish`, `_password_hint` and the INV-1 test | 2 | 5 | 1 | 0 | **Nine verified, nine fixed. CAP REACHED (3, this project's override for every genre). A CALM cap: 2 of the 9 landed on text this run wrote (22%), down from 30% at loop 6** — the document held more defects than the cap held loops, so shipping is the right exit. **All three lanes found the same defect, and it is the best of the whole run**: § 13.2's S6 row states its two steps in the order `_finish` documents as the unsafe one. `migration_pending` is the only thing that brings the ladder back to S6, so clearing it before the unlink — and then hitting the disk-full or held-file class § 6 names — strands an encrypted copy that still opens under the master password of the moment, with no bookkeeping left to remove it and nothing that ever tries again. I edited that same cell in loop 6 and did not see it. **Two lanes found S4 and S5 pinning no directory flush** where the code makes the barrier load-bearing: without it a crash can leave a v1 sidecar over a DEK-keyed database, which every unlock reports as a wrong password over an intact vault and which § 13.3 has no branch for. **Two findings were loop 6's own collateral**: § 6 still stated the S0 gate as an open-probe after INV-13 and S0 were widened to a full read, and § 4.5's numbered steps 4 and 5 still derived and wrapped both KEKs against the step-9 sentence loop 6 rewrote — with § 14's first-run cost row unqualified behind it, caught by the 4b sweep. Also fixed: § 6's pairing row prescribed a bare refusal where § 13.3's terminal branch makes the D8 offer; § 6 conflated a damaged slot RECORD (a `KdfPolicyError` from `validate_slot`, refusing one route without advancing the throttle) with a wrong credential; § 11's blanket *each one currently asserts the opposite* is false of three rows that have landed, so working it as a to-do list re-applies them; and D5's regeneration offer appeared in no step of § 4.6, leaving it discoverable only in Settings, which § 15.3 says is not where users look. **Second share, for the audit half**: across all three loops of this run, roughly 2 of 33 verified findings landed inside the change that armed the gate — this run was overwhelmingly an audit of a document nobody had re-read since 2026-08-20, and it paid. **Two lane open questions settled clean**: `INPUT_SYMBOLS` does include `*~$=U`, so the hint scan can form a window around a punctuation check symbol; and `to_dict` writes `migration_pending` only when true, so § 4.4's *removed at S6* is accurate. |
| 8 | 2026-09-29 | 2, cold — genre pinned `spec`, neutral-lane dispatch, every lane held every question; packet 32 KB / 13 windows + one measured fact (the cipher-default probe); `spec_lint` + `doc_integrity` clean | 0 | 1 | 1 | 2 | **Four verified, four fixed; none dismissed. First loop of a NEW run**, gating the FIBR-0401 INV-14 amendment (commit 81f1127). **Both lanes independently found the same defect**: INV-14 took a database's cipher level from its sidecar, but § 13.3 opens the v1 `vault.db` while the migration-pending sidecar records the export level — the code passes `None` there (`vault_migration.py` resume and `_replacement_verdict`), so a builder following INV-14 literally would refuse an intact vault the day `SQLCIPHER_COMPAT` is raised. INV-14 now keys on the level a database was written at and names the three unrecorded cases. Q3 (lane 2): where the pin lives was unstated, and a service-layer pin would leave the v1 unlock and every migration open unpinned — now `Vault` applies it when a caller passes none. Q4 (lane 1): no leg failed if the new constant aliased `SQLCIPHER_COMPAT` — a patched-constant leg added. Q4 (orchestrator, from lane 2's open question): the amendment left § 7 counting five files and five of thirteen invariants, and omitted INV-14 from the must-fail-first list. One absolute the fix pass wrote ("no call site supplies it") narrowed before commit. Open questions: the packet window line labels one lane read as offset — windows re-checked against disk, none affected a finding. |
| 9 | 2026-09-29 | 2, cold — identical brief, packet and scrubbed copy rebuilt from disk; every lane held every question | 0 | 1 | 0 | 1 | **Two verified, two fixed; none dismissed** (the two lanes' Q4 reports merged as one). Q2 (lane 2): § 13.2 still said "every later open passes" the recorded level, which contradicted INV-14's carve-out for the v1 `vault.db` under a migration-pending sidecar — narrowed to opens of the migrated database. Q4 (both lanes): the patched-constant leg loop 8 added could not fail — an alias fixed at import escapes the patch, and a create-then-open round trip through `Vault` agrees with itself at any level. It now opens the file on a raw connection at level 4 and asserts the constant is the literal 4 in `vault.py`'s source. Own-fix share 1 of 2 (the Q4 landed on loop 8's leg). Three open questions resolved clean: the migration's v1 opens all pass no level (`vault_migration.py` S1, `_replacement_verdict`, resume step 3); INV-2's fixed-alphabet example decodes both sides identically because `decode` does not check the symbol; a restore does record its level (`backup.py`). The stale `crypto.py` comment is code the build updates. |
| 10 | 2026-09-29 | 2, cold — identical brief, scrubbed copy rebuilt from disk; every lane held every question | 0 | 0 | 0 | 1 | **One verified, one fixed, one dismissed. CAP REACHED** (3, this project's override). Both lanes returned no findings. Q4 (orchestrator, from lane 2's open question): `vault.py` and `backup.py` each bind their own `SQLCIPHER_COMPAT`, so a leg patching the wrong module stays green over a `create` that reads the export level — the leg now names `finbreak.vault.SQLCIPHER_COMPAT`. Dismissed (lane 1's open question): the self-test's scratch database is also created at the library default; pinning it or not builds the same vault. Resolved clean: every SQLCipher pin ever shipped is a SQLCipher 4 engine (`sqlcipher3-binary==0.6.0`, then `sqlcipher3-wheels`; git history of `pyproject.toml`), and the windows_build fixture opens vaults the older package wrote; and an UNPINNED database created at default 3 fails to open at default 4 (measured), so INV-14's second leg can fail today. **Own-fix share 1 of 1 — the finding landed on loop 9's leg**: a single finding, but a repair of a repair, so this review ends here and INV-14 goes to implementation as the next reviewer. Second share: 7 of 7 verified findings across loops 8–10 fall inside the armed span (81f1127, INV-14 and the passages it touched). Run total: 7 verified, 7 fixed, 1 dismissed. |
| 11 | 2026-10-01 | 2, cold — genre pinned `spec`, neutral-lane dispatch, every lane held every question; re-arm for the FIBR-0423 amendment (INV-15, § 13.3), packet 39 KB / code windows + four measured facts | 0 | 1 | 1 | 1 | **Three verified, three fixed; none dismissed.** Q4: INV-15's service test reached only the terminal branch, while branches 1 and 2 raise the same error, so a `taken_at` set at one site passed — now parametrised over all three. Q3: `taken_at`'s representation was unpinned between the raise sites, the UI and both tests — pinned to `str \| None`, `datetime.fromtimestamp(st_mtime, UTC).isoformat()`, measured to parse in `format_timestamp`. Q2, found while verifying: the suite's `spec.md` numbers its own invariants from INV-14 (its INV-15 is branch 2), against its header's claim of mirroring this spec — header corrected, and INV-15's clause says how it enters the suite. Before dispatch a 1b check corrected one draft claim by measurement (the database half's file time does not move on a verify of a WAL-free copy). One false clause deleted under the carve-out ("the vault that will not open" — branch 1's vault opens). Loop 2 dispatched. |
| 12 | 2026-10-01 | 2, cold — identical brief, packet and scrubbed copy rebuilt from disk, plus the recovery_key suite's `spec.md` header and INV-14/15 windows and one more measured fact (`format_timestamp` parses `isoformat()` output); every lane held every question | 0 | 0 | 0 | 0 | **Converged — no findings from either lane.** Both re-derived the three raise sites, the fresh-file argument for the sidecar half and the suite numbering, and confirmed them. Two open questions, neither a finding: how `taken_at` is set on the error (a local choice for one builder), and that § 6's table names disk-full but not held files, which § 13.2's S6 row and this amendment both cite as § 6's — wording only. Second share: 3 of this run's 3 verified findings fell inside the armed span (e02f947), as expected of an amendment whose change is a new invariant. |
| impl | 2026-11-28 | none — no reviewer dispatched (FIBR-0496 amendment) | — | — | — | — | **Non-review row.** § 4.5 step 4 no longer names the type of `DeriveWorker`'s signal: FIBR-0496 changed it from `bytes` to `object`, so the key crosses threads as its wipeable buffer. No rule changed. |
| impl | 2026-11-28 | none |  |  |  |  | _Amendment, no reviewer dispatched (FIBR-0497)._ § 4.7's master-password gate runs under the unlock backoff's shared counter (`UnlockThrottle.check`). Also, outside this spec's text: the unlock screen's recovery-code field is Password echo, and the dialog-built clipboard guard is retired with its dialog. Tests: `test_the_password_gate_shares_the_unlock_backoff`, `test_FIBR0497_the_recovery_code_entry_is_masked`, `test_the_constructor_default_clipboard_guard_is_retired_too`, each seen red then green. |
| impl | 2026-12-23 | none |  |  |  |  | _Amendment, no reviewer dispatched (FIBR-0581, FIBR-0583, FIBR-0588)._ § 6 gains the disk row and says how the ladder tells a shortage from damage; § 13.3 step 3 says what a damaged page met by the conversion does. Tests: the `test_FIBR0581_` and `test_FIBR0583_` tests in the recovery_key suite, seen red then green. |

## 13. Migration / compatibility

Every vault in the field is `format_version: 1`. D2 migrates them at the next
successful unlock.

### 13.1 The master slot inherits the v1 schedule

**`slots.master` carries the v1 vault's own salt and its own recorded cost
parameters, unchanged.** Not fresh ones. This is the decision the rest of §13
rests on, and it removes three problems at once:

1. **No re-derivation, and no plumbing.** The key the unlock path has already
   derived *is* KEK-master, because it is the same password, the same salt and
   the same costs. Nothing has to carry the plaintext master password past
   derivation — which matters, because it does not survive today:
   `ui/unlock.py::_on_derived` hands `AuthService.complete_unlock` the derived
   key only, and widening that seam would lengthen the lifetime of a buffer
   `security-model.md` INV-3 governs. §14's migration cost stays as written
   because there is no extra derivation to count.
2. **The legacy key stays reproducible.** `derive_key(password,
   slots.master.salt, kdf)` reproduces the v1 database key exactly, which is
   what makes §13.3's resume ladder work with **no** separate `legacy_salt_hex`
   field. An earlier draft carried one; it was the same fact written twice.
3. **A raised pin cannot strand a vault.** `crypto.py` keeps
   `ARGON2_MEMORY_FLOOR_KIB` distinct from `ARGON2_MEMORY_KIB` precisely so
   that raising the pin does not lock out an existing vault recording the
   older value. Had `kdf` been written with today's pin while the master slot
   was derived under yesterday's, every post-raise migration would derive the
   wrong key and land on §13.3's terminal branch — refusing an intact vault,
   which is the exact loss INV-7 exists to prevent.

The cost is stated plainly in §4.4: a migrated vault is as strong as it was
and no stronger, and a recovery slot added to it later inherits the same
costs.

### 13.2 The sequence

Given a v1 sidecar and a password that opens the vault:

| Step | Action |
|---|---|
| **S0** | Copy `vault.db` and `vault.kdf.json` to `vault.db.pre-v2` and `vault.kdf.json.pre-v2` (D8), **and any `-wal` / `-shm` sibling with them, after clearing the copy's own stale siblings first** — that ordering is what stops an earlier run's `-wal` being recovered into this fresh copy. `fsync` each copy and both parent directories, then **open the copy with the key already in hand and read it END TO END** (`PRAGMA integrity_check`, not an open-probe); abort the whole migration if either step fails. Nothing below runs until this succeeds. This is what INV-13 means by *complete*: a vault is four files (§6), so a two-file copy can open and still be missing the user's most recent rows. |
| **S1** | Unlink any existing `vault.db.migrating` — `export_to` pre-creates `O_EXCL`, so a stale one from an interrupted run wedges every retry. Generate the DEK. Write `vault.db.migrating` via `Vault.export_to(dek)`. `fsync`. |
| **S2** | Open `vault.db.migrating` with the DEK. Run `PRAGMA integrity_check` and compare per-table row counts against the live vault. Abort on any mismatch, deleting the temporary file. |
| **S3** | Build the v2 sidecar. `slots.master` takes the v1 salt and the v1 cost parameters (§13.1), and `kdf` records those same costs. One field is present **only** while migrating: `migration_pending: true`. Write to `vault.kdf.json.migrating`. `fsync`. |
| **S4** | `os.replace` the sidecar, then **`fsync` its parent directory before S5 begins**. Both renames are atomic, but neither directory entry is durable until the parent is flushed — and if S5's reaches the platter while S4's does not, the user is left with a v1 sidecar over a DEK-keyed database, which every later unlock reports as a wrong password over an intact vault, and which § 13.3's ladder has no branch for (INV-7, FIBR-0327). **On Windows the flush does not happen**: `crypto.fsync_dir` is best-effort and Windows refuses a directory fsync, so there the ordering rests on NTFS journalling its metadata in order — recorded, not measured (FIBR-0403). |
| **S5** | Close both connections first — the live vault's and the verified migrating one's — so each checkpoints and drops its `-wal` / `-shm` siblings, then remove any that remain. **Then** `os.replace` the database. |
| **S6** | Remove the `.pre-v2` pair (and its WAL siblings) **FIRST**, then rewrite the sidecar without `migration_pending` and `os.replace` it. **The order is what makes an interrupted S6 survivable**: `migration_pending` is the only thing that brings the ladder back here, so clearing it first and then failing to unlink — the disk-full and held-file class § 6 names — strands an encrypted copy that still opens under the master password of the moment, with no bookkeeping left to remove it and nothing that ever tries again. Failing the other way costs nothing: the flag stays set, the next unlock takes § 13.3 branch 1 and lands back here, where the unlinks are `missing_ok` and the write is idempotent. Removing the pair is safe because S2 verified the replacement row for row before anything was swapped, so past this point the copy protects nothing and is one more plaintext-adjacent artefact to look after. **This S6 does no fresh read, and § 13.3's does** — not an inconsistency: the straight-through path runs S2 to S6 in one uninterrupted call, so no crash can have arrived between them, which is exactly what the resume path cannot assume and why it re-reads. |

The original pair is not modified until S4 — and from S0 onward a verified
rollback copy of it exists regardless, which is what INV-13 locks. By S4 the
replacement has been built and verified too.

**One property of S1's product needs recording: it is written at an explicit
cipher level.** `Vault.export_to` issues
`PRAGMA backup.cipher_compatibility = SQLCIPHER_COMPAT` (4). **So S3 records
the level in the v2 sidecar and every later open of the migrated database
passes it**, exactly as
`BackupService._open_backup_vault` already does from a `.fbk` manifest. The
precedent exists; this only extends it to the installed vault. A vault with
nothing recorded is opened at `LIVE_VAULT_CIPHER_COMPAT` (INV-14), which is
also 4, so the two agree today; the recorded level is what keeps a migrated
vault openable if `SQLCIPHER_COMPAT` is ever raised.

### 13.3 Resume, which is what makes INV-7 true

**§13.1's inheritance is the whole safety net**, and it costs nothing —
the v1 salt and costs were already public in the plaintext sidecar. It means
that in the window between S4 and S5, where the sidecar describes the new
schedule and the database is still on the old one, the old schedule is still
fully recorded: KEK-master *is* the v1 database key.

On open, with a v2 sidecar carrying `migration_pending`:

0. Derive KEK-master and unwrap `slots.master`. **The ladder is entered
   from that slot alone**: every branch below the first needs KEK-master,
   so another slot's KEK answers no to all of them and the rollback offer
   is withheld with nothing said (FIBR-0337 M1).
   - **The unwrap fails** → this is an ordinary wrong password, not a broken
     migration. Report it as a failed attempt, advance the shared throttle
     (§6, INV-10), and **do not enter the ladder at all**. Without this
     branch a single typo on a migration-pending vault falls through every
     step below to the terminal bullet, and the user is told their vault is
     corrupt for mistyping.
   - **The unwrap succeeds** → continue with the DEK.
1. Try the DEK against `vault.db`.
   - **Opens, and reads end to end** → the crash was after S5. Run S6. Done.
   - **Opens but does not read end to end** → S6 is withheld. It deletes the
     `.pre-v2` pair, and opening is the weaker check: SQLCipher HMACs each page
     independently, so damage in the middle leaves page 1 decryptable, the
     schema intact and the rows unreachable. The copy and `migration_pending`
     both stay, **and the pre-upgrade pair is offered on the same terms as the
     terminal bullet below** — keeping a copy is not the same as offering it,
     and this branch matches again at every later unlock, so returning quietly
     puts the offer permanently out of reach. Where no usable copy is beside
     the vault there is nothing to offer and it opens as before
     (FIBR-0310 P6, FIBR-0313 C1).
   - **Does not open** → continue.
2. If `vault.db.migrating` exists, check it against the live vault.
   - **Reads end to end, and carries the live vault's row counts** → the crash
     was between S4 and S5. Secure the rollback copy, then run S5 and S6.
     Opening is not enough here: S5 replaces the live v1 database, so the weak
     check swaps in a damaged or a short replacement and destroys the intact
     vault it would have been compared against. Both of S2's checks are asked
     again rather than trusted from the first run, because S2 cannot have seen
     damage that arrived after it — and the row compare is available because
     S5 has not run, so `vault.db` is still the v1 database the counts came
     from. Securing the copy first is INV-13: S5 moves a byte of the live pair
     (FIBR-0313 H1).
   - **Positive evidence about the replacement** — it does not read end to
     end, or both count sets were read and they differ → delete it as debris
     and continue; the live database answered, so step 3 restarts from it.
   - **Either file will not give up its counts** → nothing has been
     established about the replacement, so it is kept. Stated as a rule rather
     than as cases, because the case list left the replacement's own refusal
     in neither branch: a file that reads end to end and then declines its
     counts is a refusal to answer, not a short export. Delete only on
     positive evidence, and treat every unavailable count set as
     cannot-compare. Refuse here rather than continuing, because continuing
     cannot help — step 3 re-enters S1, which unlinks `vault.db.migrating`,
     and a restart re-reads the same live pages that have just refused. Offer
     the pre-upgrade pair on the terminal bullet's terms (FIBR-0337 H1).
3. Try KEK-master itself against `vault.db` — under §13.1 it is the v1
   database key, so no separate derivation is needed.
   - **Opens, but a damaged page stops the conversion** → the terminal
     bullet's refusal, and its offer where a usable copy exists (FIBR-0581).
   - **Opens** → the crash was at or before S4. Secure the rollback copy
     first — the restart runs S4, which replaces the live sidecar, so INV-13
     binds here exactly as it does at S0 and carries no carve-out for the
     resume path. Reuse the S0 copy where it still verifies; otherwise retake
     it, **rebuilding the sidecar half from `slots.master`'s params rather
     than copying the live one**, because past S4 the live sidecar is the
     migration-pending v2 one and a byte copy would make "rollback" restore
     the stalled state. §13.1's inheritance is what makes the rebuild possible
     with nothing kept aside. Then restart from S1 **with the DEK unwrapped at
     step 0** — S1's "generate the DEK" is the first run through only, and a
     second DEK would leave the pending sidecar wrapping one no file answers
     to.
   - **Does not open** → every route is exhausted, **and the password was
     right**, which is what makes this branch meaningful. Refuse, change
     nothing, and tell the user the vault and its key record disagree. Do not
     offer the destructive reset from here.

**A `.pre-v2` pair beside a *migration-pending* v2 sidecar is the rollback
route, and the app offers it rather than hiding it.** That is the only state
it exists in — S6 removes it — so this branch covers an interrupted
migration and nothing else (D8, §13.4). It is keyed by the password the user
already types, so where every branch above is exhausted — the password
unwrapped `slots.master`, and no database it names will open — the app says a
pre-upgrade copy exists and offers to restore it, instead of the bare "vault
and key record disagree" refusal. **The seam is named**, because both sides
bind to it: the ladder raises a distinct `RollbackAvailableError` (a
`VaultStateError` subclass, so an existing handler still catches it) and the UI
answers by calling `AuthService.restore_pre_upgrade_copy`. **That is the whole
return on D8: the
terminal branch stops being terminal.**

**Branch 1 makes the same offer on the same terms**, where the live database
opens but does not read end to end. The condition this paragraph states is a
vault the user cannot use with a verified pre-upgrade pair beside it, and that
state meets it as squarely as an exhausted ladder does — the enumeration above
simply predates it (FIBR-0313 C1).

**The offer says when the copy was taken, and that later changes are lost
(INV-15, FIBR-0423).** The copy can sit beside a working vault for weeks: an
S6 that keeps failing on resume — § 6's disk-full and held-file class —
leaves `migration_pending` set and the pair in place while the user goes on
recording. Restoring it then drops everything since, so the user is told the
date and can weigh it against a backup restore. **The date is the sidecar
half's file time**: both writers of the pair create that file fresh (S0's
copy, and branch 3's rebuilt sidecar), nothing writes it afterwards, and only
a JSON read ever opens it — where the database half is opened by SQLite, which
folds a carried `-wal` into it. **It is shown in the
operating system's zone and format**, because the user's own display settings
are inside the vault.

A v1 sidecar means the vault has not migrated — open as today, then run
S0–S6. Debris can sit beside a v1 sidecar, and **none of it is a usable
vault**: a stray `vault.db.migrating` from an interrupted S1, which S1 unlinks;
a stray `vault.kdf.json.migrating` from a run that aborted between S3's write
and S4's rename, which the next S3 overwrites — the sidecar writer renames a
fresh temp file over its destination, so a stray one is replaced rather than
refused; and a stray `.pre-v2` pair from a run that aborted before S4, which S0
overwrites. In every case nothing was ever swapped, so the live pair is
untouched and the migration simply starts again.

### 13.4 Compatibility

- **Forward** — automatic, and asks nothing of the user at the moment it
  runs. Whether that nonetheless counts as § 3.1 "user action" is **§15.1's
  question, not settled here**; this section states the mechanism only.
- **Backward** — a v2 vault cannot be opened by a build that predates this
  change. It fails **closed**, never misreading the file — but not with a
  helpful error: §4.4 records that the required-fields gate fires first, so
  the user is told the security-settings file is *missing or damaged* and
  pointed at a backup restore, over an intact vault. That is a real one-way
  door **presented as data loss**. D8's rollback copy narrows this but does
  **not** close it: S6 removes the `.pre-v2` pair once the migration has
  completed, so it protects the conversion window and nothing after it. A
  user who downgrades following a *successful* migration has no `.pre-v2`
  route — their answer is a `.fbk` taken before upgrading, or staying on the
  new build. Stated rather than implied, because the opposite is the easy
  thing to assume.
- **`.fbk` backups** — a backup exported before this change restores into a
  vault that must end up v2 (§11). A backup exported after it likewise. §9
  defers the cross-version test itself to FIBR-0302.

## 13.5 Amendment — what was actually built (2026-08-21)

Recorded after implementation, per `CLAUDE.md` rule 14: an amendment that
records what was built does **not** re-arm the review gate, because the code
already exists and a cold read *before implementation* has nothing left to
protect. Nothing below changes direction for work still to come.

**Two deliberate reconciliations against § 4.**

1. **The recovery KEK is derived at § 4.5 step 9, not step 4.** The spec has
   step 4 derive both KEKs and step 5 wrap both, with step 9 writing the
   recovery slot on Keep. `AuthService.add_recovery_key` derives and wraps in
   one call instead, because it is *also* § 4.7's **Add** — where no
   pre-wrapped slot can exist — and two paths through one method is worse than
   one derivation moved. Nothing observable differs: the DEK is identical
   across the add (INV-12 asserts exactly that), and the Keep path still costs
   § 14's two Argon2id derivations while **Decline now costs one**.

2. **`Vault.create` keeps its v1 sidecar write, behind a keyword.** § 4.5 step
   6 says to remove it. It is now `write_sidecar: bool = True`, and first-run
   passes `False` — so the hazard the spec names is closed on the path that
   matters (no v1 sidecar is ever written over a DEK-keyed database, and a
   failure between the two leaves the clean vault-without-sidecar mixed state).
   Removing it outright would have broken every v1 fixture the § 13 migration
   tests build from, and a v1 vault is exactly what this feature must keep
   being able to create in order to test migrating one.

**Three surfaces § 4 named no home for**, resolved and recorded here so the
next reader does not have to re-derive them:

- **The v2 sidecar reader/writer lives in `crypto.py`**, beside
  `load_and_validate_params`, which dispatches on the presence of
  `sidecar_version`. `crypto.write_sidecar_json` is the one atomic writer for
  both shapes, so the durability and permission posture cannot drift between
  them; `Vault._write_sidecar` now calls it.
- **`ui/recovery_key.py`** holds the one-time code display (step 8), the forced
  new-password dialog (step 4 / D6) and Settings' Add / Replace / Remove
  (§ 4.7). Two callers each, which is why it is not in `first_run.py`.
- **§ 13.3's ladder is `vault_migration.resume`**, called from
  `AuthService._unlock_through_slot` *after* the **master** slot has
  unwrapped — which is § 13.3's step 0, and what keeps a mistyped password a failed attempt rather
  than a user told their vault is corrupt.

**One test-harness gap, found by the build and repaired.**
`tests/features/recovery_key/_recovery_helpers.py::open_after_restart` claimed
to open the pair "the way a FRESH APP START would" and did not run § 13.3's
resume. INV-7's S4-complete case could not therefore pass under **any**
implementation: between S4 and S5 the sidecar names a DEK no database on disk
answers to yet, which is precisely the window the resume exists for, and
§ 13.3's own heading says it is what makes INV-7 true. The helper now calls the
production `resume`. No assertion was changed.

**Green was not accepted on its own.** Every one of the thirteen failed at an
absent surface before the build, so no invariant assertion had been observed to
fail. Seven mutants were run afterwards and each was watched to redden its own
assertion — including the four § 5 warns the obvious implementation passes for
the wrong reason. Worth recording: **INV-1 leg 2 does not fire on a DEK derived
under a *fresh* salt**, because that is random per vault — and § 8.1 is not
that case either: it keeps each vault's own v1 salt, which is also per-vault
random, so leg 2 passes there too. Leg 3 is what reaches § 8.1, and § 5 INV-1
says the same from the other side.

## 14. Resource cost

- **Disk, transient:** two full copies during the migration — the `.pre-v2`
  rollback pair from S0 and the `vault.db.migrating` replacement from S1 —
  both released at S6. Peak usage is roughly **three times** the vault size,
  once. On a personal-finance vault that is megabytes, and S0 aborts cleanly
  if the disk cannot take it (§6).
- **Disk, permanent:** the sidecar grows by two slots — **~480 bytes**,
  measured by rendering the JSON at the field widths §4.4 fixes (240 bytes a
  slot). An earlier draft said "under 300", which was an estimate rather than
  a measurement.
- **Memory:** one extra 32-byte DEK and, briefly, one extra 32-byte KEK. The
  Argon2id working set is unchanged at 46 MiB per derivation and is not held
  concurrently for both slots.
- **Time, first run:** **Keep** costs two Argon2id derivations instead of one,
  so roughly double; **Decline** costs one, unchanged, because KEK-recovery is
  derived at step 9 and Decline never reaches it (§4.5, §13.5). Either way it
  is a one-time cost on a background worker (`DeriveWorker`).
- **Time, unlock:** unchanged — one derivation, then an AES-GCM unwrap of 32
  bytes, which is negligible beside it.
- **Time, migration:** one full SQLCipher export plus an integrity check,
  once. Proportional to vault size.
- **New dependencies:** none. `cryptography` and `argon2-cffi` are already
  pinned runtime dependencies, and the Crockford codec is written here (§4.3).

## 15. Open questions

1. **Does this force user action, in § 3.1's sense?** That is the whole
   question; the arithmetic under it is not in doubt.
   `docs/standards/versioning.md` § 4.2 reserves the MINOR bump for a
   § 3.1-class change — a § 2 break **or** a change requiring user action —
   and sends everything else to PATCH. A new capability is § 3.2 MINOR, and
   MINOR shifted down one place is PATCH: `0.1.23`. So `0.2.0` is owed only
   if showing the user a recovery code to write down, or migrating their
   vault, counts as requiring user action. Settle it before the release
   rather than at it.

2. **Should 1.0 refuse to ship while any supported path can still produce a v1
   vault?** §10 records that nothing can tell us a given user's vault migrated.
   If a v1 vault can still be *created* by any route after this ships — an old
   build, a restore path missed in §11, or `Vault.create`'s `write_sidecar`
   keyword, which §13.5 records as shipping with a default of `True` and only
   first-run passing `False` — then "one key schedule" is an intention rather
   than a fact. The third is the one a reader will miss: it is live production
   code and it defaults on, so a new `create` call site writes a v1 sidecar
   unless its author knows to opt out.

3. **Should the recovery code be shown again on demand?** D5 makes it
   permanently valid, but INV-5 forbids storing it, so the app cannot show it
   twice — only replace it. Whether the Settings affordance should therefore
   read "Replace" rather than "View" is a UX call with a security consequence,
   and users will look for "View".

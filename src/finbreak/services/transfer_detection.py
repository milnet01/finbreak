"""TransferDetectionService — the suggest-then-confirm transfer engine (FIBR-0011).

Mirrors ``CategorizationService`` (the name design.md + ROADMAP already use for
this component): a ``_conn`` property + a ``TransferRepository`` accessor. It turns
the repository's ``(debit_id, credit_id)`` candidate tuples into display-ready
``TransferCandidate`` / ``ConfirmedTransfer`` records (resolving each pair's two
``Transaction`` rows, the shared display magnitude, and both account names once per
call), and records the user's confirm/reject/unlink decisions — never touching a
``transactions`` row (INV-12). Only confirmed pairs enter
``confirmed_transfer_txn_ids()``, the exclusion primitive (INV-5): every service
that totals money drops those ids as internal movement.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence

from sqlcipher3 import dbapi2

from finbreak.errors import QT_TRANSLATE_NOOP, UserMessage
from finbreak.models import (
    ConfirmedTransfer,
    Transaction,
    TransferCandidate,
    TransferStatus,
)
from finbreak.repositories.accounts import AccountRepository
from finbreak.repositories.transactions import TransactionRepository
from finbreak.repositories.transfers import TransferRepository
from finbreak.services.currency import account_currencies
from finbreak.services.transactions import read_minor_unit_exponent, to_display_decimal
from finbreak.vault import Vault

log = logging.getLogger(__name__)


class TransferDetectionService:
    def __init__(self, vault: Vault):
        self._vault = vault

    @property
    def _conn(self) -> dbapi2.Connection:
        return self._vault.connection

    def _transfers(self) -> TransferRepository:
        return TransferRepository(self._conn)

    # -- reads ----------------------------------------------------------------
    def candidates(self) -> list[TransferCandidate]:
        """The live list of suggested (undecided) pairs (INV-1/INV-7). Resolves each
        ``(debit_id, credit_id)`` against a ``{txn.id: Transaction}`` map + an
        id->account-name map, both built once per call."""
        pairs = self._transfers().candidate_pairs()
        if not pairs:
            return []
        txns, names, currencies, exponent = self._resolve_context(
            {txn_id for pair in pairs for txn_id in pair}
        )
        return [
            self._make_candidate(
                txns[debit_id], txns[credit_id], names, currencies, exponent
            )
            for debit_id, credit_id in pairs
        ]

    def confirmed_transfers(self) -> list[ConfirmedTransfer]:
        """The confirmed transfers for the tab's Confirmed table + Unlink — the
        pair id + both resolved rows + display + from/to names (INV-6/INV-10)."""
        confirmed = self._transfers().list_confirmed()
        if not confirmed:
            return []
        txns, names, currencies, exponent = self._resolve_context(
            {txn_id for pair in confirmed for txn_id in (pair.txn_a_id, pair.txn_b_id)}
        )
        result: list[ConfirmedTransfer] = []
        for pair in confirmed:
            a, b = txns[pair.txn_a_id], txns[pair.txn_b_id]
            debit, credit = (a, b) if a.amount_minor < 0 else (b, a)
            cand = self._make_candidate(debit, credit, names, currencies, exponent)
            result.append(
                ConfirmedTransfer(
                    pair.id,
                    cand.debit,
                    cand.credit,
                    cand.display_amount,
                    cand.from_account,
                    cand.to_account,
                    cand.currency,
                )
            )
        return result

    def confirmed_transfer_txn_ids(self) -> set[int]:
        """The INV-5 exclusion primitive: the ids in every confirmed pair.

        Contract: a confirmed transfer is money moving between the user's own
        accounts, so any figure of income, spending or recurring money must
        drop these ids. The dashboard, PDF export, month summary, alerts and
        recurring detection all do."""
        return self._transfers().confirmed_txn_ids()

    # -- decisions (each write is one per-decision commit, D6) ----------------
    def confirm(self, debit_id: int, credit_id: int) -> None:
        """Confirm a candidate as a transfer (INV-1). Raises ``ValueError`` (never a
        raw ``IntegrityError``) if either txn is already in a confirmed pair (INV-4)
        or the canonical pair is already decided (confirmed or rejected)."""
        self._record(debit_id, credit_id, TransferStatus.CONFIRMED)
        log.info("transfer confirmed")

    def reject(self, debit_id: int, credit_id: int) -> None:
        """Remember a rejection so the pair is never re-offered (INV-3). Same
        undecided-pair guard as ``confirm``."""
        self._record(debit_id, credit_id, TransferStatus.REJECTED)
        log.info("transfer rejected")

    def unlink(self, pair_id: int) -> None:
        """Delete a confirmed transfer, returning the pair to candidates (INV-6). A
        silent no-op on an absent or non-confirmed id (``delete_confirmed`` filters
        ``status = 'confirmed'``) — the UI only ever passes a confirmed pair's id."""
        self._transfers().delete_confirmed(pair_id)
        log.info("transfer unlinked")

    def confirm_many(self, pairs: Sequence[tuple[int, int]]) -> int:
        """Confirm each pair in the given order, greedily + consumption-safe
        (INV-4/D7): skip any pair whose debit or credit an earlier confirm **in
        this pass** consumed, and return the count committed. So a debit matching
        two credits is confirmed against whichever pair came first and the other is
        dropped — never a double-link, never a raise at the user.

        The consumption hazard is not specific to "all": a user can equally select
        two suggestions that share a transaction (FIBR-0201 D3). Order is the
        caller's — ``selected_indexes`` insertion order for a selection, the live
        candidate order for ``confirm_all`` — and it decides which of two
        conflicting pairs wins.

        Calls ``add_decision`` directly rather than ``_record``: ``_record``'s two
        guards both **raise**, and the consumed-set already covers the first while
        the second is unreachable for pairs resolved from a live candidate list.
        Routing through it would turn a skip into an exception at the user.
        Nothing about what is *written* changes — ``_record`` only guards, and
        ``add_decision`` canonicalises the pair internally (``min``/``max``)
        whether or not ``_record`` was involved."""
        repo = self._transfers()
        consumed: set[int] = set()
        count = 0
        for debit_id, credit_id in pairs:
            if debit_id in consumed or credit_id in consumed:
                continue
            repo.add_decision(debit_id, credit_id, TransferStatus.CONFIRMED.value)
            consumed.update((debit_id, credit_id))
            count += 1
        log.info("confirmed %d transfer(s)", count)
        return count

    def reject_many(self, pairs: Sequence[tuple[int, int]]) -> int:
        """Reject each pair, returning the count recorded (FIBR-0201 D3/INV-6).
        Rejection consumes nothing — a rejected transaction is still free to pair
        with another — so this is a plain loop with no consumed-set.

        Like ``confirm_many`` it records via ``add_decision`` rather than
        ``_record``: a rejection of an already-decided pair is not reachable from a
        live candidate list, and a raise at the user would be the wrong outcome if
        it ever were. It lives here rather than in the widget because the widget
        never contains decision logic in this codebase."""
        repo = self._transfers()
        count = 0
        for debit_id, credit_id in pairs:
            repo.add_decision(debit_id, credit_id, TransferStatus.REJECTED.value)
            count += 1
        log.info("rejected %d transfer(s)", count)
        return count

    def confirm_all(self) -> int:
        """Confirm every current candidate, in the deterministic candidate order.
        Literally ``confirm_many`` over that order — the consumed-set logic lives
        there, not in a second copy that could drift (INV-5)."""
        return self.confirm_many(self._transfers().candidate_pairs())

    # -- helpers --------------------------------------------------------------
    def _record(self, debit_id: int, credit_id: int, status: TransferStatus) -> None:
        repo = self._transfers()
        if repo.is_confirmed(debit_id) or repo.is_confirmed(credit_id):
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal",
                        "a transaction can belong to at most one confirmed transfer",
                    )
                )
            )
        if repo.pair_decided(debit_id, credit_id):
            raise ValueError(
                UserMessage(
                    QT_TRANSLATE_NOOP(
                        "Refusal", "this transfer pair has already been decided"
                    )
                )
            )
        repo.add_decision(debit_id, credit_id, status.value)

    def _resolve_context(
        self, txn_ids: Collection[int]
    ) -> tuple[dict[int, Transaction], dict[int, str], dict[int, str], int]:
        """The four per-call lookups shared by ``candidates`` +
        ``confirmed_transfers``: id->Transaction, account id->name, account
        id->currency, and the single minor-unit exponent.

        ``txn_ids`` is the exact set the caller will subscript. Both callers know
        it up front, and reading the whole table instead put a full scan on every
        Home refresh, since the dashboard's Transfers branch comes through
        ``confirmed_transfers`` (FIBR-0327).
        """
        conn = self._conn
        txns = {t.id: t for t in TransactionRepository(conn).by_ids(txn_ids)}
        names = {a.id: a.name for a in AccountRepository(conn).list_all()}
        currencies = account_currencies(conn)
        return txns, names, currencies, read_minor_unit_exponent(conn)

    def _make_candidate(
        self,
        debit: Transaction,
        credit: Transaction,
        names: dict[int, str],
        currencies: dict[int, str],
        exponent: int,
    ) -> TransferCandidate:
        """One ``TransferCandidate`` from its resolved debit/credit rows — the shared
        display magnitude is the credit side (positive), From/To are the debit's /
        credit's account names, and the currency is the debit account's."""
        return TransferCandidate(
            debit=debit,
            credit=credit,
            display_amount=to_display_decimal(credit.amount_minor, exponent),
            from_account=names.get(debit.account_id, ""),
            to_account=names.get(credit.account_id, ""),
            currency=currencies.get(debit.account_id, ""),
        )

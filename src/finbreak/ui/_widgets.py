"""Shared Qt widget helpers (FIBR-0068).

``PasswordStrengthLabel`` is the master-password advice (FIBR-0505).

``select_combo_data`` is the guarded combo-preselect idiom used by the pickers,
dialogs and filters: find the item whose ``userData`` equals a value and select
it, but leave the current selection untouched when nothing matches. A combo just
refilled rests on its first item, so there a miss means the first item. This is
deliberately **distinct** from ``ImportWizardWidget._set_combo``,
which is *unguarded* — the wizard wants a saved profile column that is absent from
the current file to clear the combo (forcing a re-pick), not silently keep a
stale selection.
"""

from __future__ import annotations

from typing import cast

from PySide6.QtCore import QCoreApplication, Qt, Slot
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtGui import Qt as QtGuiNamespace
from PySide6.QtWidgets import QComboBox, QLabel, QLineEdit

from finbreak.models import Account, Category, CategoryKind
from finbreak.services.password_strength import assess
from finbreak.ui.user_text import user_text

# One fixed translate context — ``"CategoryTypeLabels"`` — is shared by the
# section headers, the ``Name (Type)`` row tag, AND the category manager
# (FIBR-0123 INV-4/INV-6), so the Income / Expenditure strings have a single
# translation home. It is spelled out as a LITERAL at every call site and is
# deliberately not a constant: `lupdate` extracts only literal arguments
# (coding.md § 5.2), so passing a name would yield an empty catalog entry —
# which is the R3 shape. A `_LABEL_CONTEXT` constant did sit here, referenced
# by nothing but prose (FIBR-0313 L7).


class PasswordStrengthLabel(QLabel):
    """Advice on the master password being typed into ``field``. ADVISORY only
    (security-model T2): it never blocks a password. Every dialog that chooses a
    master password shows one."""

    def __init__(self, field: QLineEdit, object_name: str):
        super().__init__()
        self.setObjectName(object_name)
        self.setWordWrap(True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        field.textChanged.connect(self._show_advice)

    @Slot(str)
    def _show_advice(self, text: str) -> None:
        result = assess(text)
        self.setText(user_text(result.advice) if result.advice else "")
        self.setProperty("strength", result.strength.value)


def as_typed(text: str, white_space: Qt.WhiteSpaceMode) -> str:
    """``text`` escaped for a tooltip or a static ``QMessageBox``, which guess rich
    text and have no PlainText switch: it can hold an account name or a file name
    (FIBR-0493). ``WhiteSpaceNormal`` lets a long line wrap; ``WhiteSpacePre``
    keeps it on one line, every space kept."""
    return QtGuiNamespace.convertFromPlainText(text, white_space)


def select_combo_data(combo: QComboBox, value: object) -> None:
    """Select the item whose ``userData`` equals ``value``; if none matches
    (``findData`` returns -1) leave the current selection unchanged."""
    index = combo.findData(value)
    if index >= 0:
        combo.setCurrentIndex(index)


def account_label(account: Account) -> str:
    """How an account is named where the user picks or reads one among
    several: the name, plus the bank in brackets when one is recorded
    (FIBR-0283 § 4.3). With no bank it is the name exactly; a blank one, which
    only an edit outside the app can store, counts as none."""
    if not account.bank:
        return account.name
    return QCoreApplication.translate("AccountLabel", "{name} ({bank})").format(
        name=account.name, bank=account.bank
    )


def category_type_labels() -> dict[str, str]:
    """The Income / Expenditure display labels keyed by the untranslated
    ``CategoryKind`` token (FIBR-0123 INV-4). The token is the structural key;
    only the value is translated, under the one fixed ``"CategoryTypeLabels"``
    context."""
    return {
        CategoryKind.INCOME.value: QCoreApplication.translate(
            "CategoryTypeLabels", "Income"
        ),
        CategoryKind.EXPENDITURE.value: QCoreApplication.translate(
            "CategoryTypeLabels", "Expenditure"
        ),
    }


def add_grouped_categories(
    combo: QComboBox,
    grouped: list[tuple[str, list[Category]]],
    parent_names: dict[int, str] | None = None,
) -> None:
    """Append the grouped categories to ``combo`` (FIBR-0123 INV-1/INV-3): a
    disabled, bold section header per **non-empty** section (its text the plain
    ``category_type_labels()`` label), then a ``Name (Type)`` row per category
    carrying the category id as ``userData``. Rendered in the order given — the
    ordering / sort is the service's guarantee, not this helper's.

    ``parent_names`` (FIBR-0154 INV-4) breadcrumbs a Level-3 (grandchild) row so
    same-named sub-categories under different parents stay distinct: when a row's
    ``category.id`` is in the map, its name renders as ``"{parent} › {row}"``
    (translatable under the same ``"CategoryTypeLabels"`` context), e.g.
    ``"Groceries › Spar (Expenditure)"``. Default ``None`` = today's behaviour.

    Selection: a combo auto-rests on index 0, which may be a disabled header, so
    after populating, if the current row is not selectable the resting selection
    moves to the first enabled row; an already-selectable current (e.g. the
    picker's ``Uncategorised``) is left untouched."""
    labels = category_type_labels()
    row_tag = QCoreApplication.translate("CategoryTypeLabels", "{name} ({type})")
    breadcrumb = QCoreApplication.translate("CategoryTypeLabels", "{parent} › {row}")
    parent_names = parent_names or {}
    for token, categories in grouped:
        if not categories:
            continue  # a section with no categories contributes no header
        type_label = labels[token]
        combo.addItem(type_label, None)
        header = _combo_item(combo, combo.count() - 1)
        font = header.font()
        font.setBold(True)
        header.setFont(font)
        header.setFlags(Qt.ItemFlag.NoItemFlags)  # non-selectable, non-enabled
        for category in categories:
            name = category.name
            if category.id in parent_names:
                name = breadcrumb.format(parent=parent_names[category.id], row=name)
            combo.addItem(row_tag.format(name=name, type=type_label), category.id)
    _rest_on_first_selectable(combo)


def _combo_item(combo: QComboBox, index: int) -> QStandardItem:
    """The backing ``QStandardItem`` at ``index`` (just-added, so in-range).
    ``QComboBox.model()`` is typed ``QAbstractItemModel`` (no ``.item()``); the
    default model is a ``QStandardItemModel``, so the cast is safe and keeps
    mypy green without a runtime guard (matching the no-assert-in-src idiom)."""
    return cast(QStandardItemModel, combo.model()).item(index)


def _rest_on_first_selectable(combo: QComboBox) -> None:
    """If the current row is not selectable (a header), move the selection to the
    first enabled row; leave an already-selectable current alone."""
    model = cast(QStandardItemModel, combo.model())
    current = model.item(combo.currentIndex())
    if current is not None and current.flags() & Qt.ItemFlag.ItemIsEnabled:
        return
    for i in range(combo.count()):
        item = model.item(i)
        if item is not None and item.flags() & Qt.ItemFlag.ItemIsEnabled:
            combo.setCurrentIndex(i)
            return

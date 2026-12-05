"""
Contract tests for the boundary between locale-aware parsing,
validation-failure re-display, and numeric display formatting.

A fee form both accepts local number text typed by the user and
re-renders edit pages from saved ``Decimal`` objects. These two sources
must never be conflated, and display formatting must never rewrite the
bound business amount.
"""

from decimal import Decimal
from decimal import ROUND_UP

import pytest

from tests.common import DummyPostData
from wtforms.fields import DecimalField
from wtforms.fields import FormField
from wtforms.form import Form


def make_form(name="F", **fields):
    return type(str(name), (Form,), fields)


class LocaleForm(Form):
    class Meta:
        locales = ["de_DE"]

    amount = DecimalField(use_locale=True)


def build_locale_field(**kw):
    form = LocaleForm()
    return DecimalField(
        use_locale=True,
        name="amount",
        _form=form,
        _translations=form.meta.get_translations(form),
        **kw,
    )


def test_locale_rejects_explicit_precision_strategy():
    """Documented rejection: use_locale is incompatible with places/rounding."""
    with pytest.raises(TypeError):
        build_locale_field(places=2)

    with pytest.raises(TypeError):
        build_locale_field(places=None)

    with pytest.raises(TypeError):
        build_locale_field(rounding=ROUND_UP)

    # The default (unset) precision strategy remains legal.
    assert build_locale_field().use_locale


def test_user_text_and_saved_decimal_stay_separate():
    # Source 1: local number text typed by the user.
    form = LocaleForm(DummyPostData(amount="1.234,56"))
    assert form.validate()
    assert form.amount.data == Decimal("1234.56")
    assert form.amount.raw_data == ["1.234,56"]
    # The user's own text is echoed verbatim, not reformatted.
    assert form.amount._value() == "1.234,56"

    # Source 2: edit page re-rendered from a saved Decimal object.
    edit = LocaleForm(amount=Decimal("1234.56"))
    assert edit.amount.raw_data is None
    # No raw input exists, so the value is formatted from the data.
    assert edit.amount._value() == "1.234,56"
    assert edit.amount.data == Decimal("1234.56")


def test_failed_validation_redisplays_user_text():
    form = LocaleForm(DummyPostData(amount="12,34,56"))
    assert not form.validate()
    assert form.amount.data is None
    assert form.amount.raw_data == ["12,34,56"]
    # Re-display shows the rejected raw text, not a reformatted value.
    assert form.amount._value() == "12,34,56"
    assert form.amount.errors == ["Keine gültige Dezimalzahl."]


def test_plain_field_failure_redisplays_user_text():
    F = make_form(amount=DecimalField())
    form = F(DummyPostData(amount="2,1"), amount=Decimal("5"))
    assert not form.validate()
    assert form.amount.data is None
    # The bound object data must not resurface over the user's raw text.
    assert form.amount._value() == "2,1"


def test_display_formatting_never_rewrites_bound_data():
    F = make_form(quantized=DecimalField(places=2), raw=DecimalField(places=None))
    saved = Decimal("3.145")
    form = F(quantized=saved, raw=saved)

    # Quantization is a display concern only (default ROUND_HALF_EVEN).
    assert form.quantized._value() == "3.14"
    assert form.raw._value() == "3.145"

    # The bound business amount is untouched, object identity included.
    assert form.quantized.data is saved
    assert form.quantized.data == Decimal("3.145")


def test_locale_formatting_never_rewrites_bound_data():
    saved = Decimal("123456.789")
    form = LocaleForm(amount=saved)

    assert form.amount._value() == "123.456,789"
    assert form.amount.data is saved

    # Repeated rendering is side-effect free.
    form.amount._value()
    assert form.amount.data == Decimal("123456.789")


class ChildForm(Form):
    """Child form with its own locale-based number convention."""

    class Meta:
        locales = ["de_DE"]

    amount = DecimalField(use_locale=True)


class ParentForm(Form):
    """Parent form with the plain, locale-independent convention."""

    amount = DecimalField(places=2)
    child = FormField(ChildForm)


def test_parent_and_child_keep_their_own_conventions():
    post = DummyPostData(amount="1234.56", **{"child-amount": "1.234,56"})
    form = ParentForm(post)
    assert form.validate(), form.errors

    # The same business amount, each parsed by its own form's convention.
    assert form.amount.data == Decimal("1234.56")
    assert form.child.form.amount.data == Decimal("1234.56")

    # Raw text stays attached to the field that received it.
    assert form.amount.raw_data == ["1234.56"]
    assert form.child.form.amount.raw_data == ["1.234,56"]
    assert form.amount._value() == "1234.56"
    assert form.child.form.amount._value() == "1.234,56"


def test_parent_and_child_rerender_from_saved_decimals():
    form = ParentForm(
        amount=Decimal("1234.567"),
        child={"amount": Decimal("1234.56")},
    )
    assert form.amount.raw_data is None
    assert form.child.form.amount.raw_data is None

    # Each form formats its display by its own convention.
    assert form.amount._value() == "1234.57"
    assert form.child.form.amount._value() == "1.234,56"

    # Neither bound amount was rewritten by formatting.
    assert form.amount.data == Decimal("1234.567")
    assert form.child.form.amount.data == Decimal("1234.56")


def test_child_failure_does_not_leak_into_parent():
    post = DummyPostData(amount="42.5", **{"child-amount": "4,2,5"})
    form = ParentForm(post)
    assert not form.validate()

    # The parent's amount parsed fine and keeps its own raw text.
    assert form.amount.data == Decimal("42.5")
    assert form.amount.raw_data == ["42.5"]
    assert form.amount.errors == []

    # The child failed and re-displays its own rejected raw text.
    assert form.child.form.amount.data is None
    assert form.child.form.amount.raw_data == ["4,2,5"]
    assert form.child.form.amount._value() == "4,2,5"
    assert form.child.form.amount.errors

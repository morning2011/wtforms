"""Tests for the inspection-detail nested subform list semantics.

The domain is a巡检报告 (inspection report) whose明细 (details) are built as
``FieldList(FormField(InspectionItemForm))`` — a list of nested subforms.
Rows deleted in the browser leave non-consecutive numeric suffixes in the
submitted request names (for example ``details-0-...`` together with
``details-2-...`` after the row at page position 1 was removed).

The tests pin one shared list semantics across the whole association chain:

1. **Request name recognition** — the numeric suffix encoded in
   ``name="details-<N>-<field>"`` identifies which request keys belong to
   each row; the suffixes are sorted and the entries are rebuilt at
   consecutive compact positions ``0..N-1``.
2. **Subform validation** — ``FieldList.errors`` is a list aligned with
   ``entries`` (and with the compact positions), while each entry keeps the
   original request prefix of its already-processed subform.  Count limits
   (``max_entries``) and auto-supplemented blank rows (``min_entries``)
   therefore surface errors at the correct hierarchy level and the data of
   the rows that passed stays readable.
3. **Object write-back** — ``populate_obj`` writes the same ordered entries
   onto the business object graph, reusing the sub-objects bound during
   processing, creating missing ones through a ``FormField`` default
   factory, or raising ``TypeError`` when no object/default binding exists.

The page suffix is only a request-name mechanism.  It is never used as a
business primary key: business identity stays with the model objects (and
with the subform's own ``code`` hidden field), and object reuse follows the
existing WTForms ``obj=`` / ``populate_obj`` conventions exercised in
``tests/fields/test_list.py``.

Expectations are taken from the WTForms documentation for
:class:`~wtforms.fields.FieldList` and :class:`~wtforms.fields.FormField`
(``docs/fields.rst``) and from the established object back-population
conventions in the existing test suite.
"""

import pytest

from tests.common import DummyPostData
from wtforms import validators
from wtforms.fields import FieldList
from wtforms.fields import FormField
from wtforms.fields import HiddenField
from wtforms.fields import StringField
from wtforms.form import Form

REQUIRED = validators.DataRequired()


class DetailRecord:
    """Persisted inspection detail — the business object of one row.

    ``code`` is the real business key (e.g. ``"D-103"``).  It is unrelated
    to the numeric page suffix used in the HTML field names.
    """

    def __init__(self, code=None, part=None, result=None, note=""):
        self.code = code
        self.part = part
        self.result = result
        self.note = note


class InspectionRecord:
    """Root business object: an inspection report with its detail list."""

    def __init__(self, title="", details=None):
        self.title = title
        self.details = list(details or [])


class InspectionItemForm(Form):
    """Nested subform for one inspection detail row."""

    code = HiddenField()
    part = StringField("Component", validators=[REQUIRED])
    result = StringField("Result", validators=[REQUIRED])
    note = StringField("Note")


class CheckForm(Form):
    """A check line nested inside an inspection item (two levels of lists)."""

    check_code = StringField("Check code", validators=[REQUIRED])
    verdict = StringField("Verdict")


class InspectionCheckItemForm(Form):
    part = StringField("Component", validators=[REQUIRED])
    # Every item always renders three check rows; the tests feed either
    # three consecutive rows or a sparse set plus an auto blank.
    checks = FieldList(FormField(CheckForm), min_entries=3)


class DeepInspectionForm(Form):
    details = FieldList(FormField(InspectionCheckItemForm), min_entries=1)


def make_inspection_form(
    min_entries=0, max_entries=None, item_form=None, item_default=None
):
    """Build an :class:`InspectionForm` subclass with the given list limits."""
    item_form = item_form or InspectionItemForm
    form_field_kwargs = {}
    if item_default is not None:
        form_field_kwargs["default"] = item_default

    class InspectionForm(Form):
        title = StringField("Report title", validators=[REQUIRED])
        details = FieldList(
            FormField(item_form, **form_field_kwargs),
            min_entries=min_entries,
            max_entries=max_entries,
        )

    return InspectionForm


def make_postdata(rows, title="Roof inspection", prefix=""):
    """Build a :class:`DummyPostData` from ``(page_index, field_values)`` rows.

    Keys are emitted as ``[<prefix>-]details-<page_index>-<field>``, exactly
    like a serialized page whose row numbers may have gaps after deletion.
    """
    prefix_part = f"{prefix}-" if prefix else ""
    items = []
    if title is not None:
        items.append((f"{prefix_part}title", title))
    for page_index, values in rows:
        for field_name, value in values.items():
            items.append((f"{prefix_part}details-{page_index}-{field_name}", value))
    return DummyPostData(items)


REQUIRED_MESSAGE = "This field is required."


def test_sparse_page_indices_are_recognized_sorted_and_bound_to_their_rows():
    """Request names with gaps and scrambled wire order map to compact entries.

    The numeric suffix in each name is the only position signal; key arrival
    order must not matter.  After the round trip the entries carry consecutive
    compact names while each subform keeps reading its own row's values.
    """
    InspectionForm = make_inspection_form()
    pdata = DummyPostData(
        [
            # Deliberately scrambled wire order and a gap (no page row 1).
            ("details-2-code", "D-103"),
            ("details-2-part", "Beam C"),
            ("details-2-result", "bad"),
            ("title", "Roof inspection"),
            ("details-0-code", "D-101"),
            ("details-0-part", "Beam A"),
            ("details-0-result", "ok"),
        ]
    )

    form = InspectionForm(pdata)
    details = form.details

    assert [entry.index for entry in details.entries] == [0, 1]
    assert [entry.name for entry in details.entries] == [
        "details-0",
        "details-1",
    ]
    assert [entry.code.name for entry in details.entries] == [
        "details-0-code",
        "details-1-code",
    ]
    # Each compacted entry still holds the data of the row identified by its
    # original page suffix — no cross-row leakage.
    assert details[0].data == {
        "code": "D-101",
        "part": "Beam A",
        "result": "ok",
        "note": None,
    }
    assert details[1].data == {
        "code": "D-103",
        "part": "Beam C",
        "result": "bad",
        "note": None,
    }
    # The processed subform retains the original request prefix, which is the
    # observable link back to the request name.
    assert details[1].form._prefix == "details-2-"
    assert list(iter(details)) == details.entries
    assert len(details) == 2


def test_name_recognition_ignores_non_numeric_and_unrelated_keys():
    """Only ``details-<digits>-...`` keys open list entries."""
    InspectionForm = make_inspection_form()
    pdata = DummyPostData(
        [
            ("title", "Roof inspection"),
            ("details-0-part", "Beam A"),
            ("details-0-result", "ok"),
            ("details-extra-part", "must be ignored"),
            ("details-10x-part", "must be ignored"),
            ("details-", "bare prefix"),
            ("other-0-part", "foreign form"),
        ]
    )

    form = InspectionForm(pdata)

    assert [entry.name for entry in form.details.entries] == ["details-0"]
    assert form.details[0].part.data == "Beam A"
    assert form.details[0].result.data == "ok"


def test_max_entries_caps_recognized_rows_and_errors_use_compact_levels():
    """``max_entries`` truncates the sorted suffixes before building entries;

    validation error levels are then indexed by compact position, so the
    failure of the row that used to carry page number 2 lands at level 1.
    Non-failing rows remain fully identifiable.
    """
    InspectionForm = make_inspection_form(min_entries=1, max_entries=3)
    pdata = make_postdata(
        [
            (0, {"code": "D-101", "part": "P0", "result": "ok"}),
            (2, {"code": "D-102", "part": "", "result": "ok"}),
            (4, {"code": "D-103", "part": "P4", "result": "bad"}),
            # Page suffix 6 is beyond max_entries=3 and must be dropped.
            (6, {"code": "D-104", "part": "P6", "result": "ok"}),
        ]
    )

    form = InspectionForm(pdata)

    assert len(form.details) == 3
    assert [entry.name for entry in form.details.entries] == [
        "details-0",
        "details-1",
        "details-2",
    ]
    # Original request prefixes survive on the bound subforms.
    assert [entry.form._prefix for entry in form.details.entries] == [
        "details-0-",
        "details-2-",
        "details-4-",
    ]

    assert form.validate() is False
    assert form.details.errors == [
        {},
        {"part": [REQUIRED_MESSAGE]},
        {},
    ]
    # The root form exposes the same hierarchical list under the field name.
    assert form.errors["details"] == form.details.errors

    failed_row = form.details[1]
    assert failed_row.index == 1
    assert failed_row.part.data == ""
    assert failed_row.code.data == "D-102"

    # Rows that passed keep their submitted data at their compact levels.
    assert form.details[0].part.data == "P0"
    assert form.details[0].code.data == "D-101"
    assert form.details[2].part.data == "P4"
    assert form.details[2].code.data == "D-103"

    submitted_parts = [row.part.data for row in form.details]
    assert submitted_parts == ["P0", "", "P4"]
    assert "P6" not in submitted_parts
    assert all(row.code.data != "D-104" for row in form.details)


def test_min_entries_adds_genuinely_blank_rows_with_correct_error_levels():
    """Sparse submitted rows plus ``min_entries`` padding keep one level per

    entry.  The auto-supplemented row is blank (no matching request keys) and
    reports its required errors at the last compact level; the failed
    submitted row keeps its own data and original prefix at its level.
    """
    InspectionForm = make_inspection_form(min_entries=3)
    pdata = make_postdata(
        [
            # Page 0: valid row.
            (0, {"code": "D-101", "part": "Beam A", "result": "ok"}),
            # Page 3: required ``part`` missing (gap at pages 1 and 2).
            (3, {"code": "D-104", "part": "", "result": "bad"}),
        ]
    )

    form = InspectionForm(pdata)

    assert [entry.index for entry in form.details.entries] == [0, 1, 2]
    assert [entry.name for entry in form.details.entries] == [
        "details-0",
        "details-1",
        "details-2",
    ]
    assert form.validate() is False

    assert form.details.errors == [
        {},
        {"part": [REQUIRED_MESSAGE]},
        {
            "part": [REQUIRED_MESSAGE],
            "result": [REQUIRED_MESSAGE],
        },
    ]

    # Level 0 is the intact, non-failing row with recognizable data.
    valid_row = form.details[0]
    assert valid_row.errors == {}
    assert valid_row.data["part"] == "Beam A"
    assert valid_row.data["code"] == "D-101"

    # Level 1 is the failed submitted row, still traceable to page suffix 3.
    failed_row = form.details[1]
    assert failed_row.form._prefix == "details-3-"
    assert failed_row.data["code"] == "D-104"
    assert failed_row.part.errors == [REQUIRED_MESSAGE]
    assert failed_row.result.errors == []

    # Level 2 is the auto-supplemented blank row: defaults, not request data.
    blank_row = form.details[2]
    assert blank_row.form._prefix == "details-2-"
    assert blank_row.code.data is None
    assert blank_row.part.data is None
    assert blank_row.result.data is None
    assert blank_row.errors == {
        "part": [REQUIRED_MESSAGE],
        "result": [REQUIRED_MESSAGE],
    }


def test_min_entries_without_formdata_renders_blank_hierarchy():
    """A plain GET-style construction with ``min_entries`` yields blank rows

    whose validation errors are aligned one-to-one with the entries.
    """
    InspectionForm = make_inspection_form(min_entries=2)

    form = InspectionForm()

    assert len(form.details) == 2
    assert [entry.name for entry in form.details.entries] == [
        "details-0",
        "details-1",
    ]
    assert form.validate() is False
    expected = {
        "part": [REQUIRED_MESSAGE],
        "result": [REQUIRED_MESSAGE],
    }
    assert form.details.errors == [expected, expected]
    assert form.errors["details"] == [expected, expected]


def test_max_and_min_limits_coexist_in_one_configuration():
    """One form configured with both limits handles overflow and deficit.

    An over-long sparse submission is truncated to ``max_entries`` with
    compact levels; a short sparse submission is padded to ``min_entries``
    with the blank row at the final compact level.
    """
    InspectionForm = make_inspection_form(min_entries=2, max_entries=4)

    # Overflow: five sparse rows, max keeps the four lowest suffixes.
    overflow = make_postdata(
        [(i, {"part": f"P{i}", "result": "ok"}) for i in (0, 2, 4, 6, 8)],
        title="Limits",
    )
    form = InspectionForm(overflow)
    assert len(form.details) == 4
    assert [entry.index for entry in form.details.entries] == [0, 1, 2, 3]
    assert [entry.name for entry in form.details.entries] == [
        "details-0",
        "details-1",
        "details-2",
        "details-3",
    ]
    assert [entry.form._prefix for entry in form.details.entries] == [
        "details-0-",
        "details-2-",
        "details-4-",
        "details-6-",
    ]
    assert form.validate() is True
    assert form.errors == {}

    # Deficit: one sparse row (suffix 5) is compacted to level 0 and one
    # blank is appended at level 1.
    deficit = make_postdata(
        [(5, {"part": "Only row", "result": "ok"})],
        title="Limits",
    )
    short_form = InspectionForm(deficit)
    assert len(short_form.details) == 2
    assert [entry.name for entry in short_form.details.entries] == [
        "details-0",
        "details-1",
    ]
    assert [entry.form._prefix for entry in short_form.details.entries] == [
        "details-5-",
        "details-1-",
    ]
    assert short_form.validate() is False
    assert short_form.details.errors[0] == {}
    assert set(short_form.details.errors[1]) == {"part", "result"}


@pytest.mark.parametrize("prefix", ["", "p"])
def test_form_prefix_propagates_through_compaction_and_error_levels(prefix):
    """The outer form prefix is part of every request name and must survive

    the compact renumbering together with the error hierarchy.
    """
    InspectionForm = make_inspection_form(min_entries=1, max_entries=3)
    p = f"{prefix}-" if prefix else ""
    pdata = DummyPostData(
        [
            (f"{p}title", "Prefixed inspection"),
            (f"{p}details-0-code", "D-101"),
            (f"{p}details-0-part", "Beam A"),
            (f"{p}details-0-result", "ok"),
            (f"{p}details-2-code", "D-103"),
            (f"{p}details-2-part", ""),
            (f"{p}details-2-result", "bad"),
        ]
    )

    form = InspectionForm(pdata, prefix=prefix)

    assert [entry.name for entry in form.details.entries] == [
        f"{p}details-0",
        f"{p}details-1",
    ]
    assert [entry.code.name for entry in form.details.entries] == [
        f"{p}details-0-code",
        f"{p}details-1-code",
    ]
    assert not form.validate()
    assert form.details.errors == [
        {},
        {"part": [REQUIRED_MESSAGE]},
    ]
    # The failed row remains the one addressed by the original suffix.
    assert form.details[1].form._prefix == f"{p}details-2-"


def test_full_chain_name_recognition_validation_and_object_update():
    """Flagship end-to-end guard for the complete association.

    A report with three persisted child objects receives a sparse submission
    (page row 1 deleted; suffixes 0 and 2 update existing objects; suffix 4
    adds a new row beyond the collection).  The same compact list semantics
    drive processing order, validation and ``populate_obj``:

    * existing bound sub-objects are reused by identity and updated in place;
    * the out-of-range row has no bound object, so the FormField default
      factory creates the missing sub-object (consistent with binding);
    * the deleted middle object is dropped and left untouched;
    * business identity (``code`` / object identity) is never derived from
      the page suffix.
    """

    def new_detail():
        return DetailRecord(code=None)

    class ChainItemForm(Form):
        code = HiddenField()
        part = StringField(validators=[REQUIRED])
        result = StringField(validators=[REQUIRED])
        note = StringField()

    class InspectionChainForm(Form):
        title = StringField(validators=[REQUIRED])
        details = FieldList(FormField(ChainItemForm, default=new_detail))

    d101 = DetailRecord("D-101", "Beam A", "ok", "initial A note")
    d102 = DetailRecord("D-102", "Beam B", "ok", "initial B note")
    d103 = DetailRecord("D-103", "Beam C", "bad", "initial C note")
    report = InspectionRecord(title="Old title", details=[d101, d102, d103])

    pdata = DummyPostData(
        [
            ("title", "Roof inspection 2026-12"),
            # Surviving page row 0 -> existing D-101.
            ("details-0-code", "D-101"),
            ("details-0-part", "Beam A updated"),
            ("details-0-result", "ok"),
            ("details-0-note", "A note"),
            # Surviving page row 2 -> existing D-103 (page row 1 was deleted).
            ("details-2-code", "D-103"),
            ("details-2-part", "Beam C updated"),
            ("details-2-result", "bad"),
            ("details-2-note", "C note"),
            # Brand-new page row at suffix 4, beyond the existing collection.
            ("details-4-part", "Beam D new"),
            ("details-4-result", "ok"),
            ("details-4-note", "Newly added"),
        ]
    )

    form = InspectionChainForm(pdata, obj=report)

    # --- request name recognition -> compact list semantics ---
    assert [entry.name for entry in form.details.entries] == [
        "details-0",
        "details-1",
        "details-2",
    ]
    assert [entry.form._prefix for entry in form.details.entries] == [
        "details-0-",
        "details-2-",
        "details-4-",
    ]
    # Field binding aligned each sparse entry with the object at the matching
    # collection slot under WTForms' existing obj-binding convention.
    assert form.details[0].object_data is d101
    assert form.details[1].object_data is d103
    new_record = form.details[2].object_data
    assert isinstance(new_record, DetailRecord)
    assert new_record is not d101
    assert new_record is not d102
    assert new_record is not d103

    # --- subform validation passes for every row ---
    assert form.validate() is True
    assert form.errors == {}

    # --- write-back onto the business object graph ---
    form.populate_obj(report)

    assert report.title == "Roof inspection 2026-12"
    assert len(report.details) == 3

    # Reused existing objects are the very instances bound during processing.
    assert report.details[0] is d101
    assert report.details[1] is d103
    # The missing child was created from the FormField default factory and
    # is the same object the third entry was bound to.
    assert report.details[2] is new_record

    assert (d101.code, d101.part, d101.result, d101.note) == (
        "D-101",
        "Beam A updated",
        "ok",
        "A note",
    )
    assert (d103.code, d103.part, d103.result, d103.note) == (
        "D-103",
        "Beam C updated",
        "bad",
        "C note",
    )
    assert (new_record.code, new_record.part, new_record.result, new_record.note) == (
        None,
        "Beam D new",
        "ok",
        "Newly added",
    )

    # The deleted middle object (page row 1 / D-102) left the collection and
    # was not mutated.
    assert d102 not in report.details
    assert (d102.code, d102.part, d102.note) == (
        "D-102",
        "Beam B",
        "initial B note",
    )

    # Compact write-back positions are 0/1/2 while request suffixes were
    # 0/2/4: business identity followed object binding and the row's own code,
    # never the page number.
    assert [row.code for row in report.details] == ["D-101", "D-103", None]
    assert report.details[1] is d103


def test_existing_subobject_reuse_follows_binding_not_page_position():
    """A single sparse row (suffix 2) compacted to position 0 still updates

    the bound third business object (``D-103``); the rendered name uses the
    compact position while the business key travels as field value.
    """
    InspectionForm = make_inspection_form()
    d101 = DetailRecord("D-101", "Beam A", "ok")
    d102 = DetailRecord("D-102", "Beam B", "ok")
    d103 = DetailRecord("D-103", "Beam C", "bad")
    report = InspectionRecord(details=[d101, d102, d103])

    pdata = make_postdata(
        [(2, {"code": "D-103", "part": "Beam C updated", "result": "ok"})],
        title="Single sparse row",
    )
    form = InspectionForm(pdata, obj=report)

    row = form.details[0]
    assert row.name == "details-0"
    assert row.code.name == "details-0-code"
    assert row.code.data == "D-103"
    assert row.object_data is d103
    assert form.validate() is True

    form.populate_obj(report)

    assert report.details == [d103]
    assert report.details[0] is d103
    assert (d103.code, d103.part, d103.result) == (
        "D-103",
        "Beam C updated",
        "ok",
    )
    assert d101 not in report.details and d102 not in report.details
    assert d101.part == "Beam A" and d102.part == "Beam B"


def test_missing_subobject_without_binding_or_default_is_rejected():
    """When a submitted row has no bound business object and the FormField has

    no default factory, ``populate_obj`` follows the established convention
    and raises ``TypeError`` instead of inventing a target object.  This is
    the rejection counterpart of the factory-based creation above.
    """
    InspectionForm = make_inspection_form()
    pdata = make_postdata(
        [
            (0, {"part": "Row A", "result": "ok"}),
            (1, {"part": "Row B", "result": "ok"}),
        ],
        title="No objects",
    )
    form = InspectionForm(pdata)
    assert form.validate() is True

    report = InspectionRecord(details=[])
    with pytest.raises(TypeError, match="cannot find a value to populate"):
        form.populate_obj(report)


def test_nested_subform_errors_keep_hierarchy_at_two_list_levels():
    """Errors through ``FieldList(FormField(FieldList(FormField(...))))`` keep

    the full level path after the outer and inner gaps are compacted.
    """
    pdata = DummyPostData(
        [
            # Outer page row 0 with three consecutive valid check rows.
            ("details-0-part", "Beam A"),
            ("details-0-checks-0-check_code", "C-A1"),
            ("details-0-checks-0-verdict", "ok"),
            ("details-0-checks-1-check_code", "C-A2"),
            ("details-0-checks-1-verdict", "ok"),
            ("details-0-checks-2-check_code", "C-A3"),
            ("details-0-checks-2-verdict", "ok"),
            # Outer page row 2 -> compact outer position 1.  Its checks use
            # a sparse set [0, 3] plus min_entries=3 padding.
            ("details-2-part", "Beam C"),
            ("details-2-checks-0-check_code", "C-C0"),
            ("details-2-checks-0-verdict", "ok"),
            ("details-2-checks-3-check_code", ""),
        ]
    )

    form = DeepInspectionForm(pdata)

    assert [entry.name for entry in form.details.entries] == [
        "details-0",
        "details-1",
    ]
    outer_second = form.details[1]
    assert outer_second.name == "details-1"
    # The outer subform keeps the original outer prefix for its processed
    # fields...
    assert outer_second.form._prefix == "details-2-"

    checks = outer_second.checks
    # Inner sparse indices [0, 3] compact to [0, 1]; min padding adds level 2.
    assert [check.name for check in checks.entries] == [
        "details-1-checks-0",
        "details-1-checks-1",
        "details-1-checks-2",
    ]
    # Descendant field names were propagated through the outer renumbering.
    assert [check.check_code.name for check in checks.entries] == [
        "details-1-checks-0-check_code",
        "details-1-checks-1-check_code",
        "details-1-checks-2-check_code",
    ]

    assert form.validate() is False

    # Outer level 0 is fully valid (three supplied checks).
    assert form.details.errors[0] == {}
    # Outer level 1 carries the nested checks hierarchy:
    #   level 0: supplied valid check (page suffix 0)
    #   level 1: failed check from page suffix 3 (empty code)
    #   level 2: auto-supplemented blank check
    assert form.details.errors[1] == {
        "checks": [
            {},
            {"check_code": [REQUIRED_MESSAGE]},
            {"check_code": [REQUIRED_MESSAGE]},
        ]
    }
    assert checks.errors == [
        {},
        {"check_code": [REQUIRED_MESSAGE]},
        {"check_code": [REQUIRED_MESSAGE]},
    ]
    # The root form errors expose the same nested path.
    assert form.errors["details"] == [
        {},
        {
            "checks": [
                {},
                {"check_code": [REQUIRED_MESSAGE]},
                {"check_code": [REQUIRED_MESSAGE]},
            ]
        },
    ]

    # Data of the valid nested row is still recognizable at compact level 0;
    # the failed row keeps its empty value at level 1; the pad is blank.
    assert checks[0].check_code.data == "C-C0"
    assert checks[1].check_code.data == ""
    assert checks[2].check_code.data is None
    assert "details-1-checks-1-check_code" in str(checks[1].check_code())

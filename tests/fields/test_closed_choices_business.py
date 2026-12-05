"""Business scenario: dynamically generated, business-grouped multi-select
choices where some options are closed (retired) but must still be echoed
for old form data and remain valid legacy values.

These tests pin the contract described for the registration-materials
feature:

* closed options are echoed (selected, inside their business optgroup);
* closed values still validate on resubmission (grandfathered);
* identity is the coerced value, so equal labels with different values
  stay distinct;
* coercion is applied before the legal-value comparison;
* repeated submitted values are handled without duplicate error entries;
* values missing from every declared choice are rejected with the usual
  error message / callable contract;
* normal optgroup grouping and the existing message contract are kept.
"""

from tests.common import DummyPostData
from wtforms.fields import Choice
from wtforms.fields import SelectChoice
from wtforms.fields import SelectField
from wtforms.fields import SelectMultipleField
from wtforms.form import Form


def make_form(name="F", **fields):
    return type(str(name), (Form,), fields)


# A server-side choice provider: options are grouped by business line and
# carry a business ``closed`` status. Two options in different groups share
# the label "其他" but have distinct values.
def registration_choices(form, field):
    return [
        SelectChoice("contest-active", "竞赛报名-新项目", optgroup="业务分组：竞赛"),
        SelectChoice(
            "contest-closed",
            "竞赛报名-旧项目（已关闭）",
            optgroup="业务分组：竞赛",
            closed=True,
        ),
        SelectChoice("signup-other", "其他", optgroup="业务分组：报名"),
        SelectChoice(
            "report-other-closed",
            "其他",
            optgroup="业务分组：补报",
            closed=True,
        ),
        SelectChoice("service", "后勤保障", optgroup="业务分组：服务"),
    ]


def build_registration_form(**field_kwargs):
    return make_form(
        "RegistrationForm",
        reg=SelectMultipleField(choices=registration_choices, **field_kwargs),
    )


def test_closed_choices_echo_for_old_form_data():
    """Old saved data referencing closed options renders them selected."""
    F = build_registration_form()
    form = F(data={"reg": ["contest-closed", "report-other-closed", "service"]})

    choices = list(form.reg.iter_choices())
    selected = {c.value: c.selected for c in choices}
    assert selected == {
        "contest-active": False,
        "contest-closed": True,
        "signup-other": False,
        "report-other-closed": True,
        "service": True,
    }

    # The rendered output keeps the business optgroups and marks the closed
    # options as disabled while preserving their selected echo state.
    html = form.reg()
    assert '<optgroup label="业务分组：竞赛">' in html
    assert '<optgroup label="业务分组：报名">' in html
    assert '<optgroup label="业务分组：补报">' in html
    assert '<optgroup label="业务分组：服务">' in html

    contest_group = html.split('<optgroup label="业务分组：竞赛">')[1].split(
        "</optgroup>"
    )[0]
    assert '<option disabled selected value="contest-closed">' in contest_group

    report_group = html.split('<optgroup label="业务分组：补报">')[1].split(
        "</optgroup>"
    )[0]
    assert '<option disabled selected value="report-other-closed">其他</option>' in (
        report_group
    )


def test_closed_choice_carries_closed_flag_on_render_choice():
    F = build_registration_form()
    form = F(data={"reg": ["contest-closed"]})
    closed = [c for c in form.reg.iter_choices() if c.value == "contest-closed"][0]
    active = [c for c in form.reg.iter_choices() if c.value == "contest-active"][0]

    assert isinstance(closed, Choice)
    assert closed.closed is True
    assert closed[4] is True
    assert active.closed is False
    assert active[4] is False

    # The historical 4-tuple unpacking contract still works.
    value, label, selected, render_kw = closed
    assert (value, label, selected, render_kw) == (
        "contest-closed",
        "竞赛报名-旧项目（已关闭）",
        True,
        {},
    )


def test_closed_values_validate_on_resubmission():
    """A legacy closed value submitted again is still a legal choice."""
    F = build_registration_form()
    form = F(DummyPostData(reg=["contest-closed", "service"]))
    assert form.reg.data == ["contest-closed", "service"]
    assert form.validate()
    assert form.reg.errors == []


def test_duplicate_submitted_values_are_handled():
    """Repeated values in one submission do not break processing or
    validation and are reported once when they are unacceptable."""
    F = build_registration_form()

    valid_dupes = F(DummyPostData(reg=["contest-closed", "contest-closed", "service"]))
    assert valid_dupes.reg.data == [
        "contest-closed",
        "contest-closed",
        "service",
    ]
    assert valid_dupes.validate()
    assert valid_dupes.reg.errors == []

    invalid_dupes = F(DummyPostData(reg=["gone", "gone", "also-gone"]))
    assert not invalid_dupes.validate()
    # Distinct unacceptable values, first-seen order, plural contract.
    assert invalid_dupes.reg.errors == [
        "'gone', 'also-gone' are not valid choices for this field."
    ]


def test_same_label_different_values_are_distinguished_by_value():
    """Two choices labelled "其他" in different groups are distinct options
    keyed by value; selecting one never selects the other."""
    F = build_registration_form()

    form = F(data={"reg": ["signup-other"]})
    by_value = {c.value: c for c in form.reg.iter_choices()}
    assert by_value["signup-other"].label == "其他"
    assert by_value["report-other-closed"].label == "其他"
    assert by_value["signup-other"].selected is True
    assert by_value["report-other-closed"].selected is False

    post = F(DummyPostData(reg=["report-other-closed", "signup-other"]))
    assert post.validate()
    assert set(post.reg.data) == {"report-other-closed", "signup-other"}

    # The error message reports values, not the shared label.
    bad = F(DummyPostData(reg=["其他"]))
    assert not bad.validate()
    assert bad.reg.errors == ["'其他' is not a valid choice for this field."]


def test_coerced_values_are_used_for_legality():
    """With coerce=int the declared string values and submitted values are
    compared after coercion; closed numeric legacy values stay legal."""

    class NumericRegistration(Form):
        reg = SelectMultipleField(
            coerce=int,
            choices=[
                SelectChoice("1", "类别一", optgroup="业务分组"),
                SelectChoice("2", "类别二（已关闭）", optgroup="业务分组", closed=True),
                SelectChoice("3", "类别三", optgroup="业务分组"),
            ],
        )

    form = NumericRegistration(DummyPostData(reg=["2", "3", "2"]))
    assert form.reg.data == [2, 3, 2]
    assert form.validate()
    assert form.reg.errors == []

    echo = NumericRegistration(data={"reg": [2]})
    closed = [c for c in echo.reg.iter_choices() if c.value == "2"][0]
    assert closed.selected is True
    assert closed.closed is True
    assert '<option disabled selected value="2">' in echo.reg()

    unknown = NumericRegistration(DummyPostData(reg=["9"]))
    assert not unknown.validate()
    assert unknown.reg.data == [9]
    assert unknown.reg.errors == ["'9' is not a valid choice for this field."]


def test_truly_removed_values_are_rejected_with_message_contract():
    F = build_registration_form()

    single = F(DummyPostData(reg=["no-such-option"]))
    assert not single.validate()
    assert single.reg.errors == [
        "'no-such-option' is not a valid choice for this field."
    ]

    multiple = F(DummyPostData(reg=["alpha", "beta"]))
    assert not multiple.validate()
    assert multiple.reg.errors == [
        "'alpha', 'beta' are not valid choices for this field."
    ]


def test_custom_invalid_choice_message_contract_preserved():
    F = make_form(
        "CustomMessageForm",
        reg=SelectMultipleField(
            choices=[SelectChoice("a", "Active")],
            invalid_choice_message="请重新选择有效项目。",
        ),
    )
    form = F(DummyPostData(reg=["b"]))
    assert not form.validate()
    assert form.reg.errors == ["请重新选择有效项目。"]

    Fcallable = make_form(
        "CallableMessageForm",
        reg=SelectMultipleField(
            choices=[SelectChoice("a", "Active")],
            invalid_choice_message=lambda n: f"{n} invalid choice(s)",
        ),
    )
    form = Fcallable(DummyPostData(reg=["x", "x", "y"]))
    assert not form.validate()
    # Duplicates collapse before the count is handed to the callable.
    assert form.reg.errors == ["2 invalid choice(s)"]


def test_invalid_value_message_contract_preserved():
    F = make_form(
        "InvalidValueForm",
        reg=SelectMultipleField(
            coerce=int,
            choices=[SelectChoice(1, "One")],
            invalid_value_message="无法解析提交的选项。",
        ),
    )
    form = F(DummyPostData(reg=["not-an-int"]))
    assert not form.validate()
    assert form.reg.errors == ["无法解析提交的选项。"]


def test_grouped_iter_groups_keep_order_and_closed_flags():
    F = build_registration_form()
    form = F(data={"reg": ["contest-closed"]})

    groups = list(form.reg.iter_groups())
    assert [name for name, _ in groups] == [
        "业务分组：竞赛",
        "业务分组：报名",
        "业务分组：补报",
        "业务分组：服务",
    ]
    assert form.reg.has_groups() is True

    contest_name, contest_choices = groups[0]
    assert contest_name == "业务分组：竞赛"
    assert [c.value for c in contest_choices] == [
        "contest-active",
        "contest-closed",
    ]
    assert contest_choices[1].closed is True
    assert contest_choices[1].selected is True

    # The same label "其他" lives in two different groups and stays distinct.
    signup_group = groups[1]
    report_group = groups[2]
    assert signup_group[0] == "业务分组：报名"
    assert report_group[0] == "业务分组：补报"
    assert signup_group[1][0].value == "signup-other"
    assert report_group[1][0].value == "report-other-closed"
    assert report_group[1][0].closed is True


def test_closed_choices_parameter_supports_separate_legacy_list():
    """A separate ``closed_choices=`` list is merged for echo/validation
    while ``choices`` stays the active set."""
    F = make_form(
        "F",
        reg=SelectMultipleField(
            choices=[SelectChoice("active", "Active")],
            closed_choices=[
                SelectChoice("legacy", "Legacy", optgroup="已关闭分组"),
                "plain-legacy",
            ],
        ),
    )

    echo = F(data={"reg": ["legacy", "plain-legacy"]})
    html = echo.reg()
    assert '<optgroup label="已关闭分组">' in html
    assert '<option disabled selected value="legacy">Legacy</option>' in html
    assert (
        '<option disabled selected value="plain-legacy">plain-legacy</option>' in html
    )

    post = F(DummyPostData(reg=["legacy"]))
    assert post.validate()
    assert post.reg.errors == []

    gone = F(DummyPostData(reg=["removed"]))
    assert not gone.validate()
    assert gone.reg.errors == ["'removed' is not a valid choice for this field."]

    # The active choices attribute itself is untouched.
    assert [c.value for c in echo.reg.choices] == ["active"]


def test_closed_flag_alias_active_and_disabled():
    F = make_form(
        "F",
        reg=SelectMultipleField(
            choices=[
                SelectChoice("a", "A", active=False),
                SelectChoice("b", "B", disabled=True),
                SelectChoice("c", "C", active=True),
            ]
        ),
    )
    form = F(data={"reg": ["a", "b", "c"]})
    by_value = {c.value: c for c in form.reg.iter_choices()}
    assert by_value["a"].closed is True
    assert by_value["b"].closed is False
    assert by_value["c"].closed is False

    html = form.reg()
    assert '<option disabled selected value="a">A</option>' in html
    assert '<option disabled selected value="b">B</option>' in html
    assert '<option selected value="c">C</option>' in html

    # Alias-declared closed/legacy values still validate.
    post = F(DummyPostData(reg=["a", "b"]))
    assert post.validate(), post.reg.errors


def test_explicit_render_kw_can_override_closed_disabled_marker():
    F = make_form(
        "F",
        reg=SelectMultipleField(
            choices=[
                SelectChoice("old", "Old", closed=True, render_kw={"disabled": False})
            ]
        ),
    )
    html = F(data={"reg": ["old"]}).reg()
    assert html == (
        '<select id="reg" multiple name="reg">'
        '<option selected value="old">Old</option>'
        "</select>"
    )


def test_select_single_field_closed_echo_and_validation():
    F = make_form(
        "F",
        item=SelectField(
            choices=[
                SelectChoice("active", "Active"),
                SelectChoice("closed", "Closed", optgroup="G", closed=True),
            ]
        ),
    )

    echo = F(data={"item": "closed"})
    assert echo.item.data == "closed"
    expected = (
        '<optgroup label="G">'
        '<option disabled selected value="closed">Closed</option>'
        "</optgroup>"
    )
    assert expected in echo.item()

    post = F(DummyPostData(item=["closed"]))
    assert post.validate()
    assert post.item.errors == []

    bad = F(DummyPostData(item=["gone"]))
    assert not bad.validate()
    assert bad.item.errors == ["Not a valid choice."]


def test_empty_closed_and_active_choices_still_render_empty_select():
    F = make_form("EmptyForm", reg=SelectMultipleField(choices=[]))
    form = F(DummyPostData(reg=["whatever"]))
    assert not form.validate()
    assert form.reg() == '<select id="reg" multiple name="reg"></select>'


def test_choices_callable_receives_form_and_field_with_closed_flags():
    calls = []

    def choices(form, field):
        calls.append((form is not None, field.name))
        return [
            SelectChoice("a", "A"),
            SelectChoice("old", "Old", closed=True),
        ]

    F = make_form("CallableClosedForm", reg=SelectMultipleField(choices=choices))
    form = F(DummyPostData(reg=["old"]))
    assert form.validate()
    assert calls == [(True, "reg")]
    assert 'value="old"' in form.reg()

"""Contract tests for optional differential attachment updates.

These tests pin the behaviour described for the archive-attachment
editing feature:

* saved attachments and this request's uploads are distinct objects;
* callers express ``keep`` / ``append`` / ``clear``;
* conflicting or unresolvable updates are errors and leave the saved
  collection untouched;
* successful updates preserve file-object identity in submission order
  and never read or close caller-owned streams;
* a re-rendered failed page shows the existing attachments and the error,
  but never writes server files into the file input;
* plain :class:`~wtforms.fields.FileField` and
  :class:`~wtforms.fields.MultipleFileField` keep their legacy semantics.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from tests.common import DummyPostData
from wtforms.fields import AttachmentAction
from wtforms.fields import AttachmentField
from wtforms.fields import AttachmentUpdate
from wtforms.fields import AttachmentUpdateError
from wtforms.fields import FileField
from wtforms.fields import MultipleFileField
from wtforms.fields import resolve_attachment_update
from wtforms.fields import update_attachments
from wtforms.form import Form
from wtforms.widgets import AttachmentWidget


class RecordingStream:
    """A file object that records every stream operation performed on it."""

    def __init__(self, name: str, payload: bytes = b"payload") -> None:
        self.name = name
        self.filename = name
        self._payload = payload
        self.read_calls = 0
        self.close_calls = 0
        self.seek_calls = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        return self._payload

    def close(self) -> None:
        self.close_calls += 1

    def seek(self, offset: int, whence: int = 0) -> int:
        self.seek_calls += 1
        return offset


class EmptyFilePlaceholder:
    """Minimal stand-in for a framework FileStorage with no chosen file."""

    filename = ""


@dataclass
class SavedAttachment:
    id: int
    name: str
    url: str | None = None

    def __str__(self) -> str:
        return self.name


def make_form(**field_kwargs):
    class AttachmentForm(Form):
        attachments = AttachmentField(**field_kwargs)

    return AttachmentForm


def input_tag(html: str) -> str:
    match = re.search(r"<input\b[^>]*>", html)
    assert match is not None, html
    return match.group(0)


def saved_set() -> list[SavedAttachment]:
    return [
        SavedAttachment(1, "archive-a.pdf", "/files/a.pdf"),
        SavedAttachment(2, "archive-b.pdf"),
        SavedAttachment(3, "archive-c.pdf"),
    ]


# -- legacy compatibility ---------------------------------------------------


def test_legacy_file_field_semantics_are_unchanged():
    class SingleForm(Form):
        file = FileField()

    assert SingleForm(DummyPostData(file=["test.txt"])).file.data == "test.txt"
    assert SingleForm(DummyPostData()).file.data is None
    assert SingleForm(DummyPostData(file=["a.txt", "b.txt"])).file.data == "a.txt"

    html = SingleForm(DummyPostData(file=["test.txt"])).file()
    assert html == '<input id="file" name="file" type="file">'
    assert "value" not in input_tag(html)


def test_legacy_multiple_file_field_semantics_are_unchanged():
    class MultiForm(Form):
        files = MultipleFileField()

    assert MultiForm(DummyPostData(files=["a.txt"])).files.data == ["a.txt"]
    assert MultiForm(DummyPostData()).files.data == []
    assert MultiForm(DummyPostData(files=["a.txt", "b.txt"])).files.data == [
        "a.txt",
        "b.txt",
    ]
    html = MultiForm(DummyPostData(files=["a.txt"])).files()
    assert "multiple" in input_tag(html)
    assert "value" not in input_tag(html)


def test_attachment_field_is_opt_in_subclass():
    assert issubclass(AttachmentField, FileField)
    form = make_form()()
    assert isinstance(form.attachments.widget, AttachmentWidget)


# -- successful updates ------------------------------------------------------


def test_append_preserves_identity_order_and_never_touches_streams():
    saved = [
        RecordingStream("old-a.pdf", b"old-a"),
        RecordingStream("old-b.pdf", b"old-b"),
    ]
    uploads = [
        RecordingStream("new-c.pdf", b"new-c"),
        RecordingStream("new-d.pdf", b"new-d"),
    ]
    form = make_form()(
        DummyPostData(attachments=uploads, attachments_action="append"),
        attachments=saved,
    )

    assert form.validate() is True
    data = form.attachments.data

    assert len(data) == 4
    expected = saved + uploads
    assert [obj is wanted for obj, wanted in zip(data, expected, strict=True)] == [
        True,
        True,
        True,
        True,
    ]
    assert [obj.filename for obj in data] == [
        "old-a.pdf",
        "old-b.pdf",
        "new-c.pdf",
        "new-d.pdf",
    ]

    for stream in saved + uploads:
        assert stream.read_calls == 0
        assert stream.close_calls == 0
        assert stream.seek_calls == 0


def test_uploads_without_explicit_action_default_to_append():
    saved = saved_set()
    upload = RecordingStream("incoming.pdf")
    form = make_form()(
        DummyPostData(attachments=[upload]),
        attachments=saved,
    )
    assert form.validate()
    data = form.attachments.data
    assert [item.id for item in data[:3]] == [1, 2, 3]
    assert data[-1] is upload


def test_missing_field_key_means_keep_all_saved():
    saved = saved_set()
    form = make_form()(DummyPostData(other_field="x"), attachments=saved)
    assert form.validate()
    data = form.attachments.data
    assert data == saved
    assert all(data[i] is saved[i] for i in range(len(saved)))


@pytest.mark.parametrize("placeholder", ["", None, EmptyFilePlaceholder()])
def test_empty_file_placeholder_keeps_saved_set(placeholder):
    saved = saved_set()
    form = make_form()(
        DummyPostData(attachments=[placeholder]),
        attachments=saved,
    )
    assert form.validate(), form.attachments.errors
    assert form.attachments.data == saved


def test_explicit_keep_all():
    saved = saved_set()
    form = make_form()(
        DummyPostData(attachments_action="keep"),
        attachments=saved,
    )
    assert form.validate()
    assert all(form.attachments.data[i] is saved[i] for i in range(3))


def test_keep_subset_by_index_and_reorder():
    saved = saved_set()
    form = make_form()(
        DummyPostData(attachments_action="keep", attachments_keep=["2", "0"]),
        attachments=saved,
    )
    assert form.validate(), form.attachments.errors
    data = form.attachments.data
    assert [item.id for item in data] == [3, 1]
    assert data[0] is saved[2]
    assert data[1] is saved[0]


def test_keep_subset_by_business_key():
    saved = saved_set()
    form = make_form(attachment_key=lambda attachment: attachment.id)(
        DummyPostData(attachments_action="keep", attachments_keep=[2, 1]),
        attachments=saved,
    )
    assert form.validate(), form.attachments.errors
    assert [item.id for item in form.attachments.data] == [2, 1]


def test_keep_subset_by_object_identity():
    saved = saved_set()
    form = make_form()(
        DummyPostData(attachments_action="keep", attachments_keep=[saved[1]]),
        attachments=saved,
    )
    assert form.validate(), form.attachments.errors
    assert form.attachments.data == [saved[1]]
    assert form.attachments.data[0] is saved[1]


def test_clear_empties_the_collection():
    saved = saved_set()
    form = make_form()(
        DummyPostData(attachments_action="clear"),
        attachments=saved,
    )
    assert form.validate(), form.attachments.errors
    assert form.attachments.data == []
    html = str(form.attachments)
    assert "<ul" not in html
    assert 'type="file"' in input_tag(html)


def test_append_with_empty_keep_selection_replaces_collection():
    saved = saved_set()
    replacement = RecordingStream("replacement.pdf")
    form = make_form()(
        DummyPostData(
            attachments=[replacement],
            attachments_action="append",
            attachments_keep=[],
        ),
        attachments=saved,
    )
    assert form.validate(), form.attachments.errors
    assert form.attachments.data == [replacement]


# -- conflicts and atomic failure -------------------------------------------


@pytest.mark.parametrize(
    "postdata",
    [
        DummyPostData(attachments_action="clear", attachments_keep=[0]),
        DummyPostData(
            attachments_action="clear",
            attachments=[RecordingStream("x.pdf")],
        ),
        DummyPostData(
            attachments_action="keep",
            attachments=[RecordingStream("x.pdf")],
        ),
        DummyPostData(attachments_action="keep", attachments_keep=[9]),
        DummyPostData(attachments_action="keep", attachments_keep=["missing"]),
        DummyPostData(attachments_action="explode"),
    ],
)
def test_conflicting_or_unacceptable_updates_error_and_keep_saved(postdata):
    saved = saved_set()
    form = make_form(attachment_key=lambda a: a.id)(postdata, attachments=saved)

    assert form.validate() is False
    assert form.attachments.errors
    assert isinstance(form.attachments.process_errors, list)
    assert form.attachments.process_errors

    # The field data still expresses the saved collection with identity.
    data = form.attachments.data
    assert [item.id for item in data] == [1, 2, 3]
    assert all(data[i] is saved[i] for i in range(3))
    # The caller's own collection was never mutated.
    assert [item.id for item in saved] == [1, 2, 3]


def test_duplicate_keep_reference_is_rejected():
    saved = saved_set()
    form = make_form()(
        DummyPostData(
            attachments_action="keep",
            attachments_keep=[saved[0], saved[0]],
        ),
        attachments=saved,
    )
    assert form.validate() is False
    assert "more than once" in form.attachments.errors[0]
    assert all(form.attachments.data[i] is saved[i] for i in range(3))


def test_failed_page_shows_existing_attachments_and_error_but_empty_input():
    saved = saved_set()
    incoming = RecordingStream("incoming-secret.pdf")
    # clear + uploads is a conflict; the upload must not leak into the
    # re-rendered upload control or the attachment list.
    form = make_form()(
        DummyPostData(
            attachments_action="clear",
            attachments=[incoming],
        ),
        attachments=saved,
    )
    assert form.validate() is False

    html = str(form.attachments)
    rendered_input = input_tag(html)

    # Existing attachments are still expressed on the page...
    for attachment in saved:
        assert attachment.name in html
    # ...and the operation result (the error) is available for the page.
    error_text = " ".join(form.attachments.errors)
    assert "conflicts" in error_text

    # The browser upload control carries no value and no server file name.
    assert "value" not in rendered_input
    for attachment in saved:
        assert attachment.name not in rendered_input
    assert "incoming-secret.pdf" not in rendered_input

    # A full page composition (label + field + errors) stays coherent.
    page = f"{form.attachments.label} {html} {error_text}"
    assert "archive-a.pdf" in page
    assert "conflicts" in page


def test_render_never_echoes_a_value_even_when_caller_passes_one():
    saved = saved_set()
    form = make_form()(DummyPostData(), attachments=saved)
    html = form.attachments(value="server-file.pdf")
    assert "server-file.pdf" not in html
    assert "value" not in input_tag(html)


def test_render_escapes_attachment_names_and_builds_links():
    evil = SavedAttachment(
        7,
        "<script>alert(1)</script>.pdf",
        url="/files/<x>.pdf",
    )
    form = make_form()(DummyPostData(), attachments=[evil])
    html = str(form.attachments)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;.pdf" in html
    assert "<script>alert(1)</script>" not in html
    assert 'href="/files/&lt;x&gt;.pdf"' in html


def test_single_attachment_mode_renders_without_multiple_attribute():
    saved = [SavedAttachment(1, "only.pdf")]
    form = make_form(multiple=False)(DummyPostData(), attachments=saved)
    rendered_input = input_tag(str(form.attachments))
    assert "multiple" not in rendered_input
    assert 'type="file"' in rendered_input


def test_custom_action_and_keep_keys_are_honoured():
    saved = saved_set()
    upload = RecordingStream("custom.pdf")

    class CustomForm(Form):
        attachments = AttachmentField(action_key="op", keep_key="retain")

    form = CustomForm(
        DummyPostData(
            op="append",
            retain=[0, 2],
            attachments=[upload],
        ),
        attachments=saved,
    )
    assert form.validate(), form.errors
    data = form.attachments.data
    assert [item.id for item in data[:2]] == [1, 3]
    assert data[2] is upload


def test_prefix_companion_keys_use_prefixed_field_name():
    saved = saved_set()
    upload = RecordingStream("prefixed.pdf")

    class PrefixForm(Form):
        attachments = AttachmentField()

    form = PrefixForm(
        DummyPostData(
            {"edit-attachments": [upload], "edit-attachments.action": "append"}
        ),
        prefix="edit-",
        attachments=saved,
    )
    assert form.validate(), form.errors
    data = form.attachments.data
    assert [item.id for item in data[:3]] == [1, 2, 3]
    assert data[-1] is upload
    assert 'name="edit-attachments"' in input_tag(str(form.attachments))


# -- programmatic API and core resolver -------------------------------------


def test_attachment_update_constructors_and_validation():
    assert AttachmentUpdate.keep().action == AttachmentAction.KEEP
    assert AttachmentUpdate.keep(1, 2).keep_refs == (1, 2)
    appended = AttachmentUpdate.append("f1", "f2", keep=[0])
    assert appended.action == AttachmentAction.APPEND
    assert appended.files == ("f1", "f2")
    assert appended.keep_refs == (0,)
    assert AttachmentUpdate.clear().action == AttachmentAction.CLEAR

    with pytest.raises(AttachmentUpdateError):
        AttachmentUpdate("bogus")
    with pytest.raises(AttachmentUpdateError):
        AttachmentUpdate(AttachmentAction.CLEAR, files=("f",))
    with pytest.raises(AttachmentUpdateError):
        AttachmentUpdate(AttachmentAction.KEEP, files=("f",))
    assert issubclass(AttachmentUpdateError, ValueError)


def test_resolve_core_identity_and_order():
    old = [RecordingStream("a"), RecordingStream("b")]
    new = RecordingStream("c")
    result = update_attachments(old, AttachmentAction.APPEND, files=[new], keep=[0])
    assert result == [old[0], new]
    assert result[0] is old[0]
    assert result[1] is new
    # The input collection is not mutated.
    assert len(old) == 2


def test_resolve_core_conflict_raises_without_touching_input():
    old = [SavedAttachment(1, "a")]
    with pytest.raises(AttachmentUpdateError):
        resolve_attachment_update(
            old,
            AttachmentUpdate(AttachmentAction.CLEAR, keep_refs=[0]),
        )
    assert old == [SavedAttachment(1, "a")]


def test_field_imperative_methods_and_failed_apply_is_atomic():
    saved = saved_set()
    form = make_form()(attachments=saved)  # no formdata: GET-style binding

    result = form.attachments.append(RecordingStream("added.pdf"), keep=[0, 2])
    assert [item.id for item in result[:2]] == [1, 3]
    assert isinstance(result[2], RecordingStream)
    assert form.attachments.data is result

    bad = AttachmentUpdate(AttachmentAction.KEEP, keep_refs=[99])
    with pytest.raises(AttachmentUpdateError):
        form.attachments.apply_update(bad)
    # The previous successful result is untouched by the failed apply.
    current = form.attachments.data
    assert [item.id for item in current[:2]] == [1, 3]
    assert isinstance(current[2], RecordingStream)

    cleared = form.attachments.clear()
    assert cleared == []
    assert form.attachments.data == []


def test_attachment_update_object_in_formdata_is_authoritative():
    saved = saved_set()
    directive = AttachmentUpdate.append(RecordingStream("directive.pdf"))
    form = make_form()(
        DummyPostData(attachments_action=directive),
        attachments=saved,
    )
    assert form.validate(), form.errors
    assert len(form.attachments.data) == 4
    assert form.attachments.data[-1] is directive.files[0]

    # A directive embedded among the field values is also honoured.
    upload = RecordingStream("embedded.pdf")
    directive2 = AttachmentUpdate.append(upload)
    form2 = make_form()(
        DummyPostData(attachments=[directive2, RecordingStream("ignored.pdf")]),
        attachments=saved,
    )
    assert form2.validate(), form2.errors
    assert form2.attachments.data[-1] is upload
    assert all(obj is not directive2 for obj in form2.attachments.data)


# -- write-back and widget plumbing -----------------------------------------


def test_populate_obj_writes_result_with_identity():
    saved = saved_set()
    upload = RecordingStream("writeback.pdf")
    form = make_form()(
        DummyPostData(attachments=[upload], attachments_action="append"),
        attachments=saved,
    )
    assert form.validate()
    record = SimpleNamespace(attachments=object())
    form.populate_obj(record)
    assert record.attachments is form.attachments.data
    assert record.attachments[-1] is upload


def test_attachment_widget_rejects_unknown_list_tag():
    with pytest.raises(ValueError):
        AttachmentWidget(list_tag="table")


def test_widget_renders_existing_list_and_file_input_together():
    saved = [SavedAttachment(1, "one.pdf", url="/one")]
    form = make_form()(DummyPostData(), attachments=saved)
    html = str(form.attachments.widget(form.attachments))
    assert '<ul id="attachments-attachments">' in html
    assert 'href="/one"' in html
    assert 'id="attachments"' in html
    assert 'type="file"' in html
    assert "value" not in input_tag(html)

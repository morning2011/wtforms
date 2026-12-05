"""Optional differential updates for attachment collections.

An :class:`AttachmentField` keeps two kinds of objects strictly apart:

* the **saved attachments** already persisted for the archive record,
  passed as object data (``obj=`` or ``data=``);
* the **files uploaded with the current request**, carried by the file
  control's form values.

The caller expresses a delta with an :class:`AttachmentUpdate` (or through
the small form-data protocol understood by the field):

* ``keep`` -- retain the saved collection, optionally as an ordered
  subset or reordering of references;
* ``append`` -- retain the saved collection (or a chosen ordered subset)
  and add the uploaded files in submission order;
* ``clear`` -- remove every saved attachment.

Resolution builds a brand-new result list and only assigns it after the
whole update has been validated, so a conflicting or unresolvable update
raises :class:`AttachmentUpdateError` (recorded as a field processing error
inside a form) and leaves the previously saved collection untouched. File
objects are carried by identity; this module never reads, seeks or closes
the streams they hold.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .. import widgets
from ..utils import unset_value
from .simple import FileField

__all__ = (
    "AttachmentAction",
    "AttachmentOperation",
    "AttachmentUpdate",
    "AttachmentDelta",
    "AttachmentUpdateError",
    "AttachmentError",
    "AttachmentConflictError",
    "resolve_attachment_update",
    "update_attachments",
    "AttachmentField",
    "AttachmentListField",
    "AttachmentFileField",
    "FileAttachmentField",
)


class AttachmentUpdateError(ValueError):
    """An attachment delta is conflicting or cannot be resolved.

    Subclasses :class:`ValueError` so that failures raised while a field
    processes form data are collected as ordinary WTForms processing
    errors.
    """


class AttachmentAction:
    """The three differential attachment operations."""

    KEEP = "keep"
    """Retain the saved attachments (all of them, or a chosen ordered set)."""

    APPEND = "append"
    """Retain saved attachments and add this request's uploads."""

    CLEAR = "clear"
    """Remove every saved attachment."""

    _VALUES = (KEEP, APPEND, CLEAR)


@dataclass(frozen=True)
class AttachmentUpdate:
    """A caller-expressed differential attachment update.

    Use the :meth:`keep`, :meth:`append` and :meth:`clear` constructors
    rather than building the dataclass directly.

    :param action: One of :class:`AttachmentAction`.
    :param keep_refs: Ordered references to saved attachments to retain.
        ``None`` means every saved attachment in stored order; an empty
        tuple means retaining none. References are resolved against the
        saved collection with the field's ``attachment_key`` callable,
        then by object identity/equality, then as positional indices.
    :param files: Newly uploaded file objects to add, in submission order.
        The objects are stored as-is; their streams are never touched.
    """

    action: str
    keep_refs: tuple[Any, ...] | None = None
    files: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        if self.action not in AttachmentAction._VALUES:
            raise AttachmentUpdateError(
                f"Unknown attachment update action: {self.action!r}; "
                f"expected one of {', '.join(AttachmentAction._VALUES)}."
            )

        keep_refs = None if self.keep_refs is None else tuple(self.keep_refs)
        files = tuple(self.files)
        object.__setattr__(self, "keep_refs", keep_refs)
        object.__setattr__(self, "files", files)

        if self.action == AttachmentAction.CLEAR and (keep_refs or files):
            raise AttachmentUpdateError(
                "A clear update cannot also keep references or add files; "
                "use append with an empty keep selection to replace the set."
            )
        if self.action == AttachmentAction.KEEP and files:
            raise AttachmentUpdateError(
                "A keep update cannot also add uploaded files; use append."
            )

    @classmethod
    def keep(cls, *references: Any) -> AttachmentUpdate:
        """Keep all saved attachments (no arguments) or the given ordered
        references."""
        return cls(
            AttachmentAction.KEEP,
            keep_refs=tuple(references) if references else None,
        )

    @classmethod
    def append(
        cls,
        *files: Any,
        keep: Sequence[Any] | None = None,
    ) -> AttachmentUpdate:
        """Keep the saved collection (``keep=None`` for all of it, or an
        ordered sequence of references) and append ``files`` in order."""
        return cls(
            AttachmentAction.APPEND,
            keep_refs=None if keep is None else tuple(keep),
            files=tuple(files),
        )

    @classmethod
    def clear(cls) -> AttachmentUpdate:
        """Clear the whole saved attachment collection."""
        return cls(AttachmentAction.CLEAR)


def _is_empty_placeholder(value: Any) -> bool:
    """Return whether a submitted file entry is the browser's empty
    placeholder (no file chosen).

    Only metadata attributes are inspected; content streams are never
    read.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    filename = getattr(value, "filename", None)
    return filename is not None and filename == ""


def _resolve_reference(
    reference: Any,
    existing: Sequence[Any],
    key: Callable[[Any], Any] | None,
) -> Any:
    """Resolve one keep reference to an object in ``existing``."""
    if key is not None:
        for attachment in existing:
            try:
                if key(attachment) == reference:
                    return attachment
            except Exception:  # pragma: no cover - user key callable guard
                continue

    for attachment in existing:
        if reference is attachment or reference == attachment:
            return attachment

    index: int | None = None
    if isinstance(reference, bool):
        index = None
    elif isinstance(reference, int):
        index = reference
    elif isinstance(reference, str) and reference.strip().lstrip("-").isdigit():
        index = int(reference.strip())

    if index is not None:
        if -len(existing) <= index < len(existing):
            return existing[index]

    raise AttachmentUpdateError(
        f"Attachment reference {reference!r} does not match any saved attachment."
    )


def _resolve_keep(
    keep: tuple[Any, ...] | None,
    existing: Sequence[Any],
    key: Callable[[Any], Any] | None,
) -> list[Any]:
    if keep is None:
        return list(existing)

    resolved: list[Any] = []
    for reference in keep:
        attachment = _resolve_reference(reference, existing, key)
        if any(attachment is kept for kept in resolved):
            raise AttachmentUpdateError(
                f"Attachment reference {reference!r} appears more than once "
                "in the keep selection."
            )
        resolved.append(attachment)
    return resolved


def resolve_attachment_update(
    existing: Sequence[Any] | None,
    update: AttachmentUpdate,
    key: Callable[[Any], Any] | None = None,
) -> list[Any]:
    """Resolve ``update`` against the saved ``existing`` collection.

    Returns a new list containing the same attachment/upload objects in
    the resulting submission order. Raises :class:`AttachmentUpdateError`
    without touching ``existing`` when the update is conflicting or a
    reference cannot be resolved. No stream methods are invoked.
    """
    saved = list(existing or ())

    if not isinstance(update, AttachmentUpdate):
        raise AttachmentUpdateError(
            f"update must be an AttachmentUpdate instance, got {type(update).__name__}."
        )

    if update.action == AttachmentAction.CLEAR:
        return []

    if update.action == AttachmentAction.KEEP:
        return _resolve_keep(update.keep_refs, saved, key)

    # APPEND: retained saved objects first (in the expressed order), then
    # the uploaded objects in their submission order.
    result = _resolve_keep(update.keep_refs, saved, key)
    result.extend(update.files)
    return result


def update_attachments(
    existing: Sequence[Any] | None,
    action: str,
    *,
    files: Sequence[Any] = (),
    keep: Sequence[Any] | None = None,
    key: Callable[[Any], Any] | None = None,
) -> list[Any]:
    """Functional convenience wrapper around :func:`resolve_attachment_update`.

    ``action`` is one of :class:`AttachmentAction` values.
    """
    if action == AttachmentAction.KEEP:
        update = AttachmentUpdate(AttachmentAction.KEEP, keep_refs=keep)
    elif action == AttachmentAction.APPEND:
        update = AttachmentUpdate(
            AttachmentAction.APPEND,
            keep_refs=keep,
            files=tuple(files),
        )
    elif action == AttachmentAction.CLEAR:
        update = AttachmentUpdate.clear()
    else:
        raise AttachmentUpdateError(
            f"Unknown attachment update action: {action!r}; expected one "
            f"of {', '.join(AttachmentAction._VALUES)}."
        )
    return resolve_attachment_update(existing, update, key)


class AttachmentField(FileField):
    """A :class:`~wtforms.fields.FileField` with optional differential
    attachment updates.

    This field is opt-in: plain :class:`~wtforms.fields.FileField` and
    :class:`~wtforms.fields.MultipleFileField` keep their original data
    and rendering semantics.

    The saved attachment collection is supplied as object data (the
    ``obj`` attribute or the matching ``data``/keyword value). On form
    processing the delta is read from the form-data protocol:

    * the field's own key (default ``<name>``) holds the uploaded file
      objects; empty placeholders (``""``, ``None`` or a file object
      with an empty ``filename``) are ignored;
    * ``<name>_action`` (also accepted as ``<name>-action``,
      ``<name>.action`` or plain ``action``) holds ``keep``, ``append``
      or ``clear``, or an :class:`AttachmentUpdate` instance when
      formdata carries Python objects;
    * ``<name>_keep`` (same suffix alternatives) holds the ordered
      references selecting which saved attachments to retain.

    When no action is expressed, a missing field key means *keep all*
    (the request did not address this field); present uploads imply
    *append*; an empty file placeholder implies *keep all*.

    Conflict/unresolvable updates become entries in
    :attr:`process_errors` (and therefore :attr:`errors` after
    validation); :attr:`data` keeps the saved collection. The widget
    renders the current collection as a list and always renders the file
    input without a value.

    :param multiple: Render a multiple-file input. Defaults to ``True``
        because archive attachments are a collection; pass ``False`` for
        a single attachment slot.
    :param attachment_key: Optional callable mapping a saved attachment
        to a stable business key used to resolve keep references.
    :param attachment_name: Optional callable returning the display name
        of a saved attachment for the rendered list.
    :param attachment_url: Optional callable returning a URL for a saved
        attachment's rendered link.
    :param action_key: Override the form-data key carrying the action.
    :param keep_key: Override the form-data key carrying keep references.
    """

    widget = widgets.AttachmentWidget(multiple=True)

    def __init__(
        self,
        label: str | None = None,
        validators: Sequence[Any] | None = None,
        *,
        multiple: bool = True,
        attachment_key: Callable[[Any], Any] | None = None,
        attachment_name: Callable[[Any], str] | None = None,
        attachment_url: Callable[[Any], str | None] | None = None,
        action_key: str | None = None,
        keep_key: str | None = None,
        widget: Any = None,
        **kwargs: Any,
    ) -> None:
        if widget is None:
            widget = widgets.AttachmentWidget(multiple=multiple)
        super().__init__(label, validators, widget=widget, **kwargs)

        self.multiple = multiple
        self.attachment_key = attachment_key
        self.attachment_name = attachment_name
        self.attachment_url = attachment_url
        self.action_key = action_key
        self.keep_key = keep_key

        #: The normalized saved collection captured from object data.
        self.saved_attachments: list[Any] = []
        self._attachment_formdata: Any = None

    # -- data capture -------------------------------------------------------

    def process_data(self, value: Any) -> None:
        if value is None:
            self.saved_attachments = []
            self.data = []
        else:
            # A private copy of the collection; the caller's list is never
            # mutated, and the member objects keep their identity.
            self.saved_attachments = list(value)
            self.data = list(value)

    def process(
        self,
        formdata: Any,
        data: Any = unset_value,
        extra_filters: Sequence[Callable[..., Any]] | None = None,
    ) -> None:
        # Remember the raw multidict so process_formdata can read the
        # companion action/keep keys.
        self._attachment_formdata = formdata
        super().process(formdata, data, extra_filters)

    # -- delta resolution --------------------------------------------------

    def _companion_keys(
        self,
        explicit: str | None,
        suffixes: tuple[str, ...],
    ) -> list[str]:
        keys = []
        if explicit is not None:
            keys.append(explicit)
        for suffix in suffixes:
            keys.append(f"{self.name}{suffix}")
        keys.append(suffixes[-1].lstrip("_."))
        # De-duplicate while preserving order.
        seen: set[str] = set()
        unique = []
        for key in keys:
            if key not in seen:
                seen.add(key)
                unique.append(key)
        return unique

    def _read_action(self) -> Any:
        fd = self._attachment_formdata
        if fd is None:
            return None
        for key in self._companion_keys(
            self.action_key, ("_action", "-action", ".action")
        ):
            if key in fd:
                values = fd.getlist(key)
                return values[0] if values else None
        return None

    def _read_keep(self) -> tuple[Any, ...] | None:
        fd = self._attachment_formdata
        if fd is None:
            return None
        for key in self._companion_keys(self.keep_key, ("_keep", "-keep", ".keep")):
            if key in fd:
                return tuple(fd.getlist(key))
        return None

    def _build_update(self, valuelist: Sequence[Any]) -> AttachmentUpdate:
        # A directive handed over as a Python object in the file values is
        # authoritative (used by tests and framework integrations).
        for value in valuelist:
            if isinstance(value, AttachmentUpdate):
                return value

        uploads = [
            value
            for value in valuelist
            if not _is_empty_placeholder(value)
            and not isinstance(value, AttachmentUpdate)
        ]

        action_value = self._read_action()
        if isinstance(action_value, AttachmentUpdate):
            return action_value
        action = action_value if isinstance(action_value, str) else None
        keep_refs = self._read_keep()

        if action is None:
            if uploads:
                # Files were submitted without an explicit verb: extend the
                # saved collection (the usual edit-page upload flow).
                return AttachmentUpdate(
                    AttachmentAction.APPEND,
                    keep_refs=keep_refs,
                    files=tuple(uploads),
                )
            if keep_refs is not None:
                # A keep selection was submitted without a verb.
                return AttachmentUpdate(
                    AttachmentAction.KEEP,
                    keep_refs=keep_refs,
                )
            # The field key was absent or only carried empty placeholders:
            # the saved collection is left untouched.
            return AttachmentUpdate.keep()

        if action == AttachmentAction.KEEP:
            if uploads:
                raise AttachmentUpdateError(
                    "Attachment action 'keep' conflicts with uploaded file(s); "
                    "use 'append' to add them."
                )
            return AttachmentUpdate(AttachmentAction.KEEP, keep_refs=keep_refs)

        if action == AttachmentAction.APPEND:
            return AttachmentUpdate(
                AttachmentAction.APPEND,
                keep_refs=keep_refs,
                files=tuple(uploads),
            )

        if action == AttachmentAction.CLEAR:
            if keep_refs:
                raise AttachmentUpdateError(
                    "Attachment action 'clear' conflicts with retained "
                    "attachment references; omit the keep selection."
                )
            if uploads:
                raise AttachmentUpdateError(
                    "Attachment action 'clear' conflicts with uploaded "
                    "file(s); use 'append' with an empty keep selection "
                    "to replace the collection."
                )
            return AttachmentUpdate.clear()

        raise AttachmentUpdateError(
            f"Unknown attachment update action: {action!r}; expected one "
            f"of {', '.join(AttachmentAction._VALUES)}."
        )

    def process_formdata(self, valuelist: Sequence[Any]) -> None:
        update = self._build_update(valuelist)
        # Resolution completes before self.data is assigned, so a failure
        # leaves the process_data capture (the saved collection) intact.
        self.data = resolve_attachment_update(
            self.saved_attachments,
            update,
            self.attachment_key,
        )

    # -- imperative caller API --------------------------------------------

    def apply_update(self, update: AttachmentUpdate) -> list[Any]:
        """Resolve an explicit :class:`AttachmentUpdate` and store the
        result as :attr:`data`.

        Raises :class:`AttachmentUpdateError` on conflict or an
        unresolvable reference; :attr:`data` is not modified in that
        case. Returns the new ordered collection.
        """
        result = resolve_attachment_update(
            self.saved_attachments,
            update,
            self.attachment_key,
        )
        self.data = result
        return result

    def keep(self, *references: Any) -> list[Any]:
        """Imperative form of ``keep`` (see :meth:`AttachmentUpdate.keep`)."""
        return self.apply_update(AttachmentUpdate.keep(*references))

    def append(self, *files: Any, keep: Sequence[Any] | None = None) -> list[Any]:
        """Imperative form of ``append`` (see
        :meth:`AttachmentUpdate.append`)."""
        return self.apply_update(AttachmentUpdate.append(*files, keep=keep))

    def clear(self) -> list[Any]:
        """Imperative form of ``clear``."""
        return self.apply_update(AttachmentUpdate.clear())

    # -- rendering helpers used by AttachmentWidget ------------------------

    def attachment_label(self, attachment: Any) -> str:
        """Return the escaped-safe display name for a rendered attachment."""
        if self.attachment_name is not None:
            return str(self.attachment_name(attachment))
        for attr in ("name", "filename", "original_name", "title"):
            value = getattr(attachment, attr, None)
            if value:
                return str(value)
        return str(attachment)

    def attachment_href(self, attachment: Any) -> str | None:
        """Return a URL for the rendered attachment link, if any."""
        if self.attachment_url is not None:
            href = self.attachment_url(attachment)
            return None if href is None else str(href)
        for attr in ("url", "href"):
            value = getattr(attachment, attr, None)
            if isinstance(value, str) and value:
                return value
        return None


# Readable aliases for callers that prefer the "delta"/"operation"/"list"
# vocabulary. The canonical API is AttachmentAction / AttachmentUpdate /
# AttachmentUpdateError / AttachmentField.
AttachmentOperation = AttachmentAction
AttachmentDelta = AttachmentUpdate
AttachmentError = AttachmentUpdateError
AttachmentConflictError = AttachmentUpdateError
AttachmentListField = AttachmentField
AttachmentFileField = AttachmentField
FileAttachmentField = AttachmentField

# SPDX-License-Identifier: MIT
# Copyright The Muster Authors

"""Public channel messages and the optional structured projection of a message."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self, cast

from pydantic import BaseModel, PrivateAttr, ValidationError, model_serializer, model_validator

from muster_bridge import models
from muster_bridge.mentions import replace_mentions
from muster_bridge.problems import encode_json, json_pointer

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import ModelWrapValidatorHandler, SerializationInfo, SerializerFunctionWrapHandler

    # The outer filter names message fields. Indexes belong to nested collections.
    _FieldFilter = set[str] | dict[str, Any] | None

# PageLayout is exactly CompactLayout, with no channel fields. Both Page constructors
# require this subclass. Keep the original shared Layout and its direct field access
# instead of exposing a generated ChannelLayout.root to existing messengers.
Layout = models.PageLayout
STRUCTURED_KEYS = frozenset({"blocks", "show_number", "show_status_word"})


def _has_null(value: object) -> bool:
    if isinstance(value, BaseModel):
        return any(_has_null(getattr(value, key)) for key in value.model_fields_set)
    if isinstance(value, list):
        return any(_has_null(item) for item in value)
    return value is None


def _usable(blocks: models.StructuredBlocks) -> bool:
    seen: set[str] = set()
    for block in blocks.root:
        if block.id in seen or not block.fallback.strip() or _has_null(block):
            return False
        seen.add(block.id)
        if any(row.resolved and not (row.resolved_emoji or "").strip() for row in block.rows or []):
            return False
    return bool(seen)


def render_blocks(
    body: str,
    blocks: models.StructuredBlocks | None,
    render: Callable[[models.StructuredBlock], str | None] | None = None,
) -> str:
    """Render validated occurrences in order, or return the complete body once for an unusable layout.

    Return None from render for an unfamiliar kind or format to use that occurrence's
    CommonMark fallback. Omitting render uses every fallback.
    """
    if blocks is None or not _usable(blocks):
        return body
    parts: list[str] = []
    for block in blocks.root:
        text = render(block) if render else None
        parts.append(block.fallback if text is None else text)
    return "\n\n".join(parts)


def _split_root(raw: dict[str, Any]) -> tuple[Layout | None, models.StructuredRootLayout | None]:
    if STRUCTURED_KEYS.isdisjoint(raw):
        return Layout.model_validate_json(encode_json(raw), strict=True), None
    ordered = models.StructuredRootLayout.model_validate_json(
        encode_json({key: value for key, value in raw.items() if key in STRUCTURED_KEYS}), strict=True
    )
    if not _usable(ordered.blocks):
        raise ValueError("unusable blocks")
    compact = {key: value for key, value in raw.items() if key not in STRUCTURED_KEYS}
    return (Layout.model_validate_json(encode_json(compact), strict=True) if compact else None), ordered


class _LayoutView(BaseModel):
    # Retain the wire field so Pydantic applies the caller's complete filter, including
    # collection indexes and __all__, to each view before they share a JSON object.
    layout: Layout | models.StructuredRootLayout | models.ThreadLayout


def _pack_layout(
    result: dict[str, Any],
    info: SerializationInfo,
    ordered: models.StructuredRootLayout | models.ThreadLayout | None,
    compact: Layout | None = None,
) -> None:
    result.pop("layout", None)
    for part in (compact, ordered):
        if part is None:
            continue
        view = _LayoutView(layout=part).model_dump(
            mode=info.mode,
            include=cast("_FieldFilter", info.include),
            exclude=cast("_FieldFilter", info.exclude),
            exclude_unset=True,
            exclude_none=info.exclude_none,
            exclude_defaults=info.exclude_defaults,
        )
        if "layout" in view:
            result.setdefault("layout", {}).update(view["layout"])


class MessageContent(models.MessageContent):
    """Root or test content. The optional Compact and ordered views describe the same message."""

    # The public attribute keeps its v1 type. The generated wire union would add a .root
    # to every old accessor and allow a blocks-only message to masquerade as Compact.
    layout: Layout | None = None  # type: ignore[assignment]
    _ordered: models.StructuredRootLayout | None = PrivateAttr(default=None)

    @property
    def structured_layout(self) -> models.StructuredRootLayout | None:
        """Return the ordered blocks and heading visibility, including on a blocks-only message."""
        return self._ordered

    @model_validator(mode="wrap")
    @classmethod
    def _unpack(cls, data: Any, handler: ModelWrapValidatorHandler[Self]) -> Self:
        raw = data.get("layout") if isinstance(data, dict) else None
        if not isinstance(raw, dict) or STRUCTURED_KEYS.isdisjoint(raw):
            return handler(data)
        compact, ordered = _split_root(raw)
        content = handler({**data, "layout": compact})
        content._ordered = ordered
        return content

    @model_serializer(mode="wrap")
    def _pack(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo) -> dict[str, Any]:
        result: dict[str, Any] = handler(self)
        if self._ordered is not None:
            _pack_layout(result, info, self._ordered, self.layout)
        return result


# Retain the generated input constraints and the public MessageContent.layout view above.
class MessageInput(MessageContent, models.MessageInput):
    """MessageContent with a channel, message kind, Mentions and notification mode."""


class _Reply(BaseModel):
    layout: models.ThreadLayout | None = None

    @model_serializer(mode="wrap")
    def _pack(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo) -> dict[str, Any]:
        result: dict[str, Any] = handler(self)
        _pack_layout(result, info, self.layout)
        return result


class ThreadReplyInput(_Reply, models.ThreadReplyInput):
    """Content of a new Thread reply with an optional ordered layout."""


class ThreadReplyEditInput(_Reply, models.ThreadReplyEditInput):
    """A Quiet edit of one existing reply at its original address."""


def layout_mismatch(message: MessageContent | models.DirectMessageInput | models.EditDirectMessageInput) -> str | None:
    """Check Compact and Page requirements that the generated models cannot express."""
    if "layout" in message.model_fields_set and message.layout is None:
        return "/layout: must be absent, not null"
    layout = message.layout
    if layout is None:
        return None
    if not layout.status.word.strip():
        return "/layout/status/word: must not be blank"
    if "order" in layout.model_fields_set and layout.order is None:
        return "/layout/order: must be absent, not null"
    if layout.order is not None and len(set(layout.order)) != len(layout.order):
        return "/layout/order: the items are not unique"
    people = [("owner", layout.owner), *((f"assignees/{i}", who) for i, who in enumerate(layout.assignees))]
    for where, who in people:
        if who is not None and "team" in who.model_fields_set and who.team is None:
            return f"/layout/{where}/team: must be absent, not null"
    return None


def attach_layout(
    message: MessageContent | ThreadReplyInput | ThreadReplyEditInput, raw: object, *, structured: bool
) -> str | None:
    """Attach the complete validated layout, or leave it absent and return a safe warning."""
    if raw is None:
        return "/layout: must be absent, not null"
    if not isinstance(raw, dict):
        return "/layout: must be an object"
    if not structured and (not isinstance(message, MessageContent) or not STRUCTURED_KEYS.isdisjoint(raw)):
        return None
    try:
        if isinstance(message, MessageContent):
            compact, ordered = _split_root(raw)
            if compact is not None:
                candidate = message.model_copy(update={"layout": compact})
                if mismatch := layout_mismatch(candidate):
                    return mismatch
            message.layout = compact
            message._ordered = ordered
        else:
            layout = models.ThreadLayout.model_validate_json(encode_json(raw), strict=True)
            if not _usable(layout.blocks):
                return "/layout/blocks: unusable blocks"
            if isinstance(message, ThreadReplyEditInput) and any(
                replace_mentions(b.fallback, [], None) != b.fallback for b in layout.blocks.root
            ):
                return "/layout/blocks: Mention in a reply edit"
            message.layout = layout
    except ValidationError as error:
        first = error.errors(include_url=False, include_input=False, include_context=False)[0]
        if STRUCTURED_KEYS.isdisjoint(raw):
            return f"/layout{json_pointer(first['loc'])}: {first['msg']}"
        return "/layout: invalid structured layout"
    except (ValueError, RecursionError):
        return "/layout: invalid content"
    return None

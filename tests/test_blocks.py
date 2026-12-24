# SPDX-License-Identifier: MIT
# Copyright The Muster Authors

import hashlib
import json
import os
import runpy
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import (
    EDIT_BODY,
    POST_BODY,
    REPLY_BODY,
    TOKEN_MAIN,
    TOKEN_OTHER,
    Call,
    FakeMessenger,
    Harness,
    MakeBridge,
    MinimalMessenger,
    make_config,
    problem_of,
    with_body,
    with_buttons,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Mount, Route
from test_app import DIRECT, PAGE_BODY, PAGE_EDIT_BODY, PageMessenger, live_client, page_capabilities
from test_layout import LAYOUT, with_layout

from muster_bridge import (
    BridgeApp,
    Capabilities,
    DirectMessageInput,
    EditDirectMessageInput,
    Layout,
    Limits,
    MessageContent,
    MessageEdited,
    MessageInput,
    StructuredBlock,
    StructuredBlocks,
    ThreadReplyEditInput,
    ThreadReplyEditor,
    ThreadReplyInput,
    render_blocks,
)

pytestmark = pytest.mark.anyio

EDIT_REPLY = "/v1/thread-replies/r1"
EDIT_REPLY_BODY = '{"channel_id":"alerts","message_id":"m1","thread_ref":"t-m1","body":"b","buttons":[]}'
OPERATIONS = {
    "postMessage": ("POST", "/v1/messages", POST_BODY, 201),
    "editMessage": ("PATCH", "/v1/messages/m1", EDIT_BODY, 200),
    "replyInThread": ("POST", "/v1/messages/m1/thread-replies", REPLY_BODY, 201),
    "editThreadReply": ("PATCH", EDIT_REPLY, EDIT_REPLY_BODY, 200),
}
ROOT = {"postMessage", "editMessage"}
BLOCKS: list[dict[str, Any]] = [
    {"id": "a", "kind": "labels", "format": "inline", "fallback": "a: 1", "items": [{"name": "a", "count": 1}]},
    {"id": "b", "kind": "future", "format": "next", "fallback": "**B**"},
    {"id": "c", "kind": "labels", "format": "inline", "fallback": "c: 2", "items": [{"name": "c", "count": 2}]},
]
DAMAGED = [*BLOCKS, {"id": "d", "kind": "alerts", "format": "b", "rows": [{"resolved": "false"}], "fallback": "d"}]


def profile_layout(op: str, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    if op in ROOT:
        return {"blocks": blocks, "show_number": False, "show_status_word": False}
    return {"blocks": blocks}


def profiles(*, blocks: bool = True, editor: bool = True) -> Capabilities:
    caps = page_capabilities()
    caps.structured_blocks = blocks
    caps.edit_thread_replies = editor
    return caps


class ReplyMessenger(PageMessenger):
    async def edit_thread_reply(self, bot: str, reply_id: str, reply: ThreadReplyEditInput) -> MessageEdited:
        await self._record(Call("edit_thread_reply", bot, reply_id, reply))
        if self.edit_error is not None:
            raise self.edit_error
        return MessageEdited()


@pytest.mark.parametrize("blocks", [False, True], ids=["00", "10"])
async def test_old_messenger(make_bridge: MakeBridge, *, blocks: bool) -> None:
    caps = Capabilities(structured_blocks=blocks, edit_thread_replies=False)
    old = MinimalMessenger()
    assert not isinstance(old, ThreadReplyEditor)
    app = BridgeApp(make_config(user_lookup="none", capabilities=caps), old)
    headers = {"Authorization": f"Bearer {TOKEN_MAIN}"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge", headers=headers) as client:
        info = (await client.get("/v1/info")).json()["capabilities"]
        assert info["structured_blocks"] is blocks
        assert info["edit_thread_replies"] is False
        for op, (method, path, plain, status) in OPERATIONS.items():
            if op == "editThreadReply":
                problem_of(await client.patch(path, json=json.loads(plain)), 404, "invalid")
                continue
            for index, body in enumerate((plain, with_layout(plain, profile_layout(op, BLOCKS)))):
                key = {"Idempotency-Key": f"{op}{index}"}
                response = await client.request(method, path, json=json.loads(body), headers=key)
                assert response.status_code == status, response.text
    await app.aclose()

    # The original recording messenger also has no editor. Inspect the values passed to it.
    messenger = FakeMessenger()
    bridge = await make_bridge(messenger=messenger, capabilities=caps, user_lookup="none")
    for op, (method, path, plain, status) in OPERATIONS.items():
        if op == "editThreadReply":
            problem_of(await bridge.call(method, path, body=plain), 404, "invalid")
            continue
        for index, variant in enumerate((None, BLOCKS, DAMAGED)):
            body = with_layout(plain, profile_layout(op, variant)) if variant is not None else plain
            response = await bridge.call(method, path, key=f"{op}{index}", body=body)
            assert response.status_code == status, response.text
            value = messenger.calls[-1].payload
            assert isinstance(value, MessageContent | ThreadReplyInput)
            assert value.body == "b"
            structured = value.structured_layout if isinstance(value, MessageContent) else value.layout
            assert (structured is not None) == (blocks and variant is BLOCKS)
        if op in ROOT:
            response = await bridge.call(method, path, key=f"{op}-legacy", body=with_layout(plain))
            assert response.status_code == status
            value = messenger.calls[-1].payload
            assert isinstance(value, MessageContent)
            assert isinstance(value.layout, Layout)
            assert value.layout.number == 42
            assert value.layout.owner is not None
            assert value.layout.owner.name == "Alice Smith"
            assert value.layout.model_dump(mode="json") == LAYOUT
            assert value.model_dump(mode="json") == json.loads(with_layout(plain))
            assert value.structured_layout is None
    assert len(messenger.calls) == 11


def test_render_blocks_in_order_and_validate_the_last_before_display() -> None:
    blocks = StructuredBlocks.model_validate(BLOCKS)
    seen: list[str] = []

    def render(block: StructuredBlock) -> str | None:
        seen.append(block.id)
        if block.kind != "labels" or block.format != "inline":
            return None
        assert block.items
        return f"{block.items[0].name}={block.items[0].count}"

    assert render_blocks("whole", blocks, render) == "a=1\n\n**B**\n\nc=2"
    assert seen == ["a", "b", "c"]
    assert render_blocks("whole", blocks) == "a: 1\n\n**B**\n\nc: 2"
    seen.clear()
    blocks.root[-1].fallback = "  "
    assert render_blocks("whole", blocks, render) == "whole"
    assert not seen
    assert render_blocks("whole", None, render) == "whole"


@pytest.mark.parametrize("op", OPERATIONS)
async def test_model_roundtrip(make_bridge: MakeBridge, op: str) -> None:
    method, path, plain, status = OPERATIONS[op]
    messenger = ReplyMessenger()
    bridge = await make_bridge(messenger=messenger, capabilities=profiles())
    layout = profile_layout(op, BLOCKS)
    layouts = [layout, {**LAYOUT, **layout}] if op in ROOT else [layout]
    for i, item in enumerate(layouts):
        body = with_layout(plain, item)
        response = await bridge.call(method, path, key=f"k{i}", body=body)
        assert response.status_code == status, response.text
        value = messenger.calls[i].payload
        assert isinstance(value, MessageContent | ThreadReplyInput | ThreadReplyEditInput)
        if isinstance(value, MessageContent):
            assert isinstance(value, MessageInput) == (op == "postMessage")
            assert (value.layout is not None) == bool(i)
            assert value.structured_layout is not None
            assert value.structured_layout.show_number is False
        else:
            assert value.layout is not None
        expected = json.loads(body)
        assert value.model_dump(mode="json") == expected
        assert value.model_dump(mode="json", exclude_unset=True) == expected
        assert type(value).model_validate(value.model_dump()) == value
        assert type(value).model_validate_json(value.model_dump_json()) == value
        assert "layout" not in value.model_dump(exclude={"layout"})
        assert value.model_dump(include={"body"}) == {"body": "b"}


@pytest.mark.parametrize("op", OPERATIONS)
async def test_isolate_layout(make_bridge: MakeBridge, op: str) -> None:
    method, path, plain, status = OPERATIONS[op]
    bridge = await make_bridge(messenger=ReplyMessenger(), capabilities=profiles())
    broken: list[dict[str, Any] | str] = [
        "null",
        "[]",
        profile_layout(op, []),
        profile_layout(op, DAMAGED),
        profile_layout(op, [*BLOCKS, BLOCKS[0]]),
        profile_layout(op, [*BLOCKS, {"kind": "new", "id": "d", "format": "other"}]),
        profile_layout(op, [{**BLOCKS[0], "text": None}]),
        profile_layout(op, [{**BLOCKS[0], "rows": [{"resolved": True}]}]),
        profile_layout(op, [{**BLOCKS[0], "fallback": "  "}]),
    ]
    if op in ROOT:
        broken.extend(
            [
                {**LAYOUT, **profile_layout(op, DAMAGED)},
                {**LAYOUT, "blocks": BLOCKS},
                {**LAYOUT, "status": {"key": "firing", "word": ""}},
                {"blocks": BLOCKS, "show_number": True},
            ]
        )
    else:
        broken.append({**profile_layout(op, BLOCKS), "number": 42})
    if op == "editThreadReply":
        broken.append(profile_layout(op, [*BLOCKS, {**BLOCKS[0], "id": "d", "fallback": "[@user](muster-mention:a1)"}]))
    for i, row in enumerate(broken):
        response = await bridge.call(method, path, key=f"k{i}", body=with_layout(plain, row))
        assert response.status_code == status, response.text
        value = bridge.messenger.calls[i].payload
        assert isinstance(value, MessageContent | ThreadReplyInput | ThreadReplyEditInput)
        assert value.layout is None
        assert value.body == "b"
        assert "layout" not in value.model_dump(exclude_unset=True)
        if isinstance(value, MessageContent):
            assert value.structured_layout is None
    for envelope in (
        plain.replace('"body":"b",', ""),
        plain.replace('"buttons":[]', '"buttons":null'),
        with_body(plain, "界" * 501),
        with_buttons(plain, 4, "valid"),
    ):
        body = with_layout(envelope, profile_layout(op, DAMAGED))
        problem_of(await bridge.call(method, path, key="bad", body=body), 400, "invalid")
    assert len(bridge.messenger.calls) == len(broken)


def test_original_layout_can_still_be_passed_to_both_page_constructors() -> None:
    layout = Layout.model_validate(json.loads(PAGE_BODY)["layout"])
    page = DirectMessageInput(user_external_id="alice", body="b", layout=layout)
    edit = EditDirectMessageInput(chat_id="chat-alice", body="b", layout=layout)
    assert page.layout == edit.layout == layout


async def test_pages_do_not_accept_channel_fields(make_bridge: MakeBridge) -> None:
    bridge = await make_bridge(messenger=ReplyMessenger(), capabilities=profiles())
    for method, path, plain in (("POST", DIRECT, PAGE_BODY), ("PUT", DIRECT + "/d1", PAGE_EDIT_BODY)):
        for key, value in profile_layout("postMessage", BLOCKS).items():
            data = json.loads(plain)
            data["layout"][key] = value
            problem_of(await bridge.call(method, path, key="page", body=json.dumps(data)), 400, "invalid")
    assert not bridge.messenger.calls


async def test_original_reply_address_and_quiet_content(make_bridge: MakeBridge) -> None:
    messenger = ReplyMessenger()
    bridge = await make_bridge(messenger=messenger, capabilities=Capabilities(edit_thread_replies=True))
    path = "/v1/thread-replies/r%2F%252F%20%E2%9C%85"
    body = with_layout(EDIT_REPLY_BODY, profile_layout("editThreadReply", BLOCKS))
    for _ in range(2):
        response = await bridge.call("PATCH", path, token=TOKEN_OTHER, body=body)
        assert response.status_code == 200
    for bad in (
        EDIT_REPLY_BODY.replace('"channel_id":"alerts",', ""),
        EDIT_REPLY_BODY.replace('"message_id":"m1",', ""),
        EDIT_REPLY_BODY.replace('"thread_ref":"t-m1"', '"thread_ref":null'),
        EDIT_REPLY_BODY.replace('"buttons":[]', '"buttons":[],"notify":false'),
        EDIT_REPLY_BODY.replace('"buttons":[]', '"buttons":[],"mentions":[]'),
        with_body(EDIT_REPLY_BODY, "[@user](muster-mention:a1)"),
        with_buttons(EDIT_REPLY_BODY, 1, "valid"),
    ):
        problem_of(await bridge.call("PATCH", path, body=with_layout(bad, "null")), 400, "invalid")
    assert len(messenger.calls) == 2
    for call in messenger.calls:
        assert call.method == "edit_thread_reply"
        assert call.bot == "other"
        assert call.message_id == "r/%2F ✅"
        assert call.key is None
        assert isinstance(call.payload, ThreadReplyEditInput)
        assert call.payload.model_dump(mode="json") == json.loads(EDIT_REPLY_BODY)


@pytest.mark.parametrize("enabled", [None, False])
async def test_dormant_editor(make_bridge: MakeBridge, enabled: bool | None) -> None:
    caps = Capabilities(structured_blocks=True)
    if enabled is not None:
        caps.edit_thread_replies = enabled
    bridge = await make_bridge(messenger=ReplyMessenger(), capabilities=caps)
    info = (await bridge.call("GET", "/v1/info")).json()["capabilities"]
    assert info.get("edit_thread_replies") is enabled
    problem_of(await bridge.call("PATCH", EDIT_REPLY, body=EDIT_REPLY_BODY), 404, "invalid")
    assert not bridge.messenger.calls


JSON_LIMIT = 4_194_304
BODY_LIMITS = (500, 4000, 100_000)
TITLE_LIMIT = 512
CORPUS_SHA256 = "597e8c05b0ea9ac98d78c0d81e98bfb522d09c3eacdf19e0e96756875ef8cc11"
Content = MessageContent | ThreadReplyInput | ThreadReplyEditInput


def sized_request(op: str, size: int) -> str:
    """Size a real request in bytes, including JSON escapes and an unknown block extension."""
    method, _, plain, _ = OPERATIONS[op]
    data = json.loads(with_buttons(plain, 1, "ack.1.signed"))
    text = '界🔔<"&>\n'
    if method == "POST":
        data["mentions"] = [{"ref": "a1", "external_id": "alice", "display_name": "Alice"}]
        text += "[@Alice](muster-mention:a1)"
    data["body"] = text
    block = {"kind": "future", "format": "v2", "id": "x", "fallback": text, "extra": ""}
    data["layout"] = profile_layout(op, [block])
    raw = json.dumps(data, ensure_ascii=False)
    n, tail = divmod(size - len(raw.encode()), 6)
    raw = raw.replace('"extra": ""', '"extra": "' + r"\u003c" * n + "x" * tail + '"')
    assert len(raw.encode()) == size
    assert r"\u003c" in raw
    return raw


async def check_limit(bridge: Harness, op: str, raw: str, key: str, *, fits: bool) -> None:
    method, path, _, status = OPERATIONS[op]
    before = len(bridge.messenger.calls)
    response = await bridge.call(method, path, key=key, body=raw)
    if not fits:
        problem_of(response, 400, "invalid")
        assert len(bridge.messenger.calls) == before
        return
    assert response.status_code == status, response.text
    [call] = bridge.messenger.calls[before:]
    assert isinstance(call.payload, Content)
    want = json.loads(raw)
    want["layout"]["blocks"][0].pop("extra", None)
    assert call.payload.model_dump(mode="json", exclude_unset=True) == want


@pytest.mark.parametrize("op", OPERATIONS)
async def test_profile_limits(make_bridge: MakeBridge, op: str) -> None:
    _, _, plain, _ = OPERATIONS[op]
    bridge = await make_bridge(messenger=ReplyMessenger(), capabilities=profiles())
    for size in (JSON_LIMIT - 1, JSON_LIMIT, JSON_LIMIT + 1):
        await check_limit(bridge, op, sized_request(op, size), f"wire-{size}", fits=size <= JSON_LIMIT)
    if op in ROOT:
        for size in (TITLE_LIMIT - 1, TITLE_LIMIT, TITLE_LIMIT + 1):
            data = json.loads(plain)
            data.update(title="🔔" * size, body="界" * 500, emoji="🔴", layout=profile_layout(op, BLOCKS))
            await check_limit(bridge, op, json.dumps(data), f"title-{size}", fits=size <= TITLE_LIMIT)
    for limit in BODY_LIMITS:
        limits = Limits(max_body_length=limit, edit_max_age_seconds=None)
        bridge = await make_bridge(messenger=ReplyMessenger(), capabilities=profiles(), limits=limits)
        for size in (limit - 1, limit, limit + 1):
            raw = with_layout(with_body(plain, "界🔔&<\n" + "я" * (size - 5)), profile_layout(op, BLOCKS))
            await check_limit(bridge, op, raw, f"body-{size}", fits=size <= limit)


async def check_features(make_bridge: MakeBridge, messenger: ReplyMessenger, row: dict[str, Any]) -> None:
    caps = Capabilities(structured_blocks=row["structured_blocks"], edit_thread_replies=row["edit_thread_replies"])
    bridge = await make_bridge(messenger=messenger, capabilities=caps)
    info = (await bridge.call("GET", "/v1/info")).json()["capabilities"]
    assert info == {"structured_blocks": row["structured_blocks"], "edit_thread_replies": row["edit_thread_replies"]}
    for op, (method, path, plain, status) in OPERATIONS.items():
        if "case" in row and op != "editThreadReply":
            continue
        before = len(messenger.calls)
        raw = with_layout(plain, profile_layout(op, BLOCKS))
        response = await bridge.call(method, path, key=op, body=raw)
        if op == "editThreadReply" and not row["patch"]:
            problem_of(response, 404, "invalid")
            assert len(messenger.calls) == before
            continue
        assert response.status_code == status, response.text
        [call] = messenger.calls[before:]
        assert isinstance(call.payload, Content)
        key = "root_layout" if op in ROOT else "thread_layout"
        if op == "editThreadReply":
            key = "patch_layout"
        expected = raw if row[key] else plain
        assert call.payload.model_dump(mode="json", exclude_unset=True) == json.loads(expected)


def expected_display(value: Content, row: dict[str, Any]) -> None:
    fallback_ids: list[str] = []

    def render(block: StructuredBlock) -> str | None:
        if (block.kind, block.format) == ("labels", "inline"):
            assert block.items
            [item] = block.items
            assert item.values
            [entry] = item.values
            return f"{item.name}: {entry.value}"
        if (block.kind, block.format) == ("service", "plain"):
            assert block.text
            return block.text
        if (block.kind, block.format) == ("alerts", "b"):
            # The wire comparison covers all typed rows, emoji and links. Keep the original CommonMark here.
            assert block.rows
            return block.fallback
        fallback_ids.append(block.id)
        return None

    if row["expected"] == "legacy":
        assert isinstance(value, MessageContent)
        assert value.layout is not None
        shown = value.layout.summary
    else:
        layout = value.structured_layout if isinstance(value, MessageContent) else value.layout
        assert (layout is not None) == (row["expected"] == "blocks")
        shown = render_blocks(value.body, layout.blocks if layout else None, render)
    assert shown == "\n\n".join(row["display"]), row["name"]
    assert fallback_ids == row.get("fallback_ids", []), row["name"]


async def replay_case(bridge: Harness, corpus: dict[str, Any], op: str, row: dict[str, Any]) -> None:
    method, path, _, status = OPERATIONS[op]
    assert corpus["success"][op] == status
    request = dict(corpus["requests"][op])
    layout = dict(corpus["legacy"]) if row.get("legacy") else {}
    if "blocks" in row:
        layout.update(profile_layout(op, row["blocks"]))
    if layout:
        request["layout"] = layout
    for key in ("body", "buttons", "layout"):
        if key in row:
            request[key] = row[key]
    if "omit" in row:
        del request[row["omit"]]
    before = len(bridge.messenger.calls)
    response = await bridge.call(method, path, key=f"{op}-{row['name']}", body=json.dumps(request))
    if row["expected"] == "reject":
        problem_of(response, row["status"], "invalid")
        assert len(bridge.messenger.calls) == before
        assert not row["display"]
        return
    assert response.status_code == status, response.text
    [call] = bridge.messenger.calls[before:]
    assert isinstance(call.payload, Content)
    if row["expected"] == "body":
        request.pop("layout", None)
    assert call.payload.model_dump(mode="json", exclude_unset=True) == request, row["name"]
    expected_display(call.payload, row)


@pytest.mark.skipif(os.environ.get("MUSTER_TEST_CORPUS") != "1", reason="make test-corpus supplies the pinned cases")
async def test_profile_corpus(make_bridge: MakeBridge) -> None:
    raw = (Path(__file__).parents[1] / "bin" / "profile-blocks.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == CORPUS_SHA256
    corpus = json.loads(raw)
    assert corpus["version"] == 1
    assert len(corpus["features"]) == 4
    assert len(corpus["refresh"]) == 2
    assert set(corpus["requests"]) == set(OPERATIONS)
    assert corpus["limits"] == {
        "json_bytes": [{"size": JSON_LIMIT + d, "fits": d <= 0} for d in (-1, 0, 1)],
        "title_code_points": [{"size": TITLE_LIMIT + d, "fits": d <= 0} for d in (-1, 0, 1)],
        "body_code_points": list(BODY_LIMITS),
    }
    for op in OPERATIONS:
        bridge = await make_bridge(messenger=ReplyMessenger(), capabilities=profiles())
        for row in corpus["cases"]:
            if not row.get("root_only") or op in ROOT:
                await replay_case(bridge, corpus, op, row)
    for row in corpus["features"]:
        await check_features(make_bridge, ReplyMessenger(), row)
    for row in corpus["refresh"]:
        messenger = ReplyMessenger()
        await check_features(make_bridge, messenger, corpus["features"][-1])
        await check_features(make_bridge, messenger, row)


async def check_address(client: httpx.AsyncClient, path: str, edit: dict[str, Any]) -> None:
    for override, status, error in (
        ({"channel_id": "nobot"}, 403, "forbidden"),
        ({"channel_id": "ops"}, 400, "invalid"),
        ({"message_id": "another"}, 400, "invalid"),
        ({"thread_ref": "another"}, 400, "invalid"),
    ):
        problem_of(await client.patch(path, json={**edit, **override}), status, error)
    other = {"Authorization": f"Bearer {TOKEN_OTHER}"}
    problem_of(await client.patch(path, headers=other, json=edit), 400, "invalid")
    problem_of(await client.patch("/v1/thread-replies/unknown", json=edit), 400, "invalid")
    problem_of(await client.patch(f"/v1/thread-replies/{edit['message_id']}", json=edit), 400, "invalid")


def memory_example() -> tuple[Starlette, Any]:
    demo = runpy.run_path(str(Path(__file__).parents[1] / "examples" / "memory_bridge.py"))
    people = demo["parse_users"]("alice:Alice")
    chat = demo["MemoryChat"](channels={"alerts", "ops"}, people=people, private=True, native=True)
    caps = demo["capabilities"](set(demo["FEATURES"]))
    app = BridgeApp(make_config(capabilities=caps), chat)

    async def press(request: Request) -> Response:
        result: Response = await chat.demo_press(request, app)
        return result

    host = Starlette(routes=[Route("/demo/press", press, methods=["POST"]), Mount("/", app=app)], lifespan=app.lifespan)
    return host, chat


async def memory_root(client: httpx.AsyncClient, chat: Any) -> tuple[str, dict[str, Any]]:
    root = json.loads(POST_BODY)
    item = {"name": "pod", "values": [{"value": "east_1"}]}
    label = {**BLOCKS[0], "items": [item], "fallback": r"pod: east\_1"}
    root.update(title="Disk full", layout=profile_layout("postMessage", [label, *BLOCKS[1:]]))
    result = await client.post("/v1/messages", headers={"Idempotency-Key": "root"}, json=root)
    assert result.status_code == 201, result.text
    parent = result.json()["message_id"]
    assert chat.messages[parent].title == "Disk full"
    assert chat.messages[parent].body == "pod: east_1\n\n**B**\n\nc: 2"
    update = json.loads(with_layout(EDIT_BODY, profile_layout("editMessage", DAMAGED)))
    assert (await client.patch(f"/v1/messages/{parent}", json=update)).status_code == 200
    assert chat.messages[parent].body == "b"
    return parent, label


async def test_memory_profile_edits() -> None:
    host, chat = memory_example()
    async with live_client(host) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN_MAIN}"
        parent, label = await memory_root(client, chat)
        reply = json.loads(with_buttons(REPLY_BODY, 1, "first"))
        reply.update(layout={"blocks": BLOCKS})
        result = await client.post(
            f"/v1/messages/{parent}/thread-replies", headers={"Idempotency-Key": "reply"}, json=reply
        )
        assert result.status_code == 201, result.text
        reply_id = result.json()["message_id"]
        ref = result.json()["thread_ref"]
        assert reply_id != parent
        path = f"/v1/thread-replies/{reply_id}"
        edit = json.loads(with_buttons(EDIT_REPLY_BODY, 1, "second"))
        edit.update(message_id=parent, thread_ref=ref, layout={"blocks": [label]})
        await check_address(client, path, edit)
        problem_of(await client.patch(f"/v1/messages/{reply_id}", json=json.loads(EDIT_BODY)), 400, "invalid")
        assert chat.messages[reply_id].body == "a: 1\n\n**B**\n\nc: 2"

        button = {"user": "alice", "message_id": reply_id}
        assert (await client.post("/demo/press", json=button)).status_code == 204
        for _ in range(2):
            assert (await client.patch(path, json=edit)).status_code == 200
        assert chat.messages[reply_id].body == "pod: east_1"
        assert (await client.post("/demo/press", json=button)).status_code == 204
        edit.update(body="Final", buttons=[], layout={"blocks": DAMAGED})
        assert (await client.patch(path, json=edit)).status_code == 200
        assert chat.messages[reply_id].body == "Final"
        assert (await client.post("/demo/press", json=button)).status_code == 400
        events = (await client.get("/v1/events?wait=0")).json()["events"]
        assert [(event["message_id"], event["data"]) for event in events] == [(reply_id, "first"), (reply_id, "second")]
        assert (await client.delete(f"/v1/messages/{reply_id}")).status_code == 204
        problem_of(await client.patch(path, json=edit), 404, "gone")
        assert set(chat.messages) == {reply_id, parent}
        assert chat.messages[parent].body == "b"


@pytest.mark.parametrize("lost", ["root", "parent"])
async def test_memory_nested_reply(lost: str) -> None:
    host, chat = memory_example()
    async with live_client(host) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN_MAIN}"
        root, _ = await memory_root(client, chat)
        parent = root
        reply = json.loads(REPLY_BODY)
        for key in ("first", "nested"):
            response = await client.post(
                f"/v1/messages/{parent}/thread-replies", headers={"Idempotency-Key": key}, json=reply
            )
            assert response.status_code == 201
            parent = response.json()["message_id"]
            reply["thread_ref"] = response.json()["thread_ref"]
        nested = parent
        path = f"/v1/thread-replies/{nested}"
        edit = dict(json.loads(EDIT_REPLY_BODY), message_id=root, thread_ref=reply["thread_ref"], body="Edited")
        problem_of(await client.patch(path, json=edit), 400, "invalid")
        parent = chat.messages[nested].parent
        assert parent != root
        edit["message_id"] = parent
        assert (await client.patch(path, json=edit)).status_code == 200
        removed = root if lost == "root" else parent
        assert (await client.delete(f"/v1/messages/{removed}")).status_code == 204
        problem_of(await client.patch(path, json={**edit, "body": "Lost"}), 404, "gone")
        assert chat.messages[nested].body == "Edited"
        assert set(chat.messages) == {root, parent, nested}

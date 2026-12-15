"""Unit tests for the `presidio_anonymize` action.

Covers the gaps left by `test_presidio.py` (which tests `PresidioClient`):
- action-level `json_paths` batch write-back + both services called in order
- write-back across JSONPath flavours: recursive `$..`, wildcard `[*]`, filter `[?()]`
- non-string / empty leaves skipped
- duplicate strings in a response: one round trip per distinct value
- ADF reconstruction: one `/analyze` per field, one `/anonymize` per node,
  structure preserved, boundary-straddle, no-entity no-op, whitespace-node skip
- ADF text joining (adjacent inline nodes concatenate; blocks and breaks separate)
- ADF attributes: mention names, link targets and card URLs

The Presidio HTTP boundary is mocked with `httpx.MockTransport`; the mock
anonymizer performs real span replacement so surrounding text is asserted too.
"""

import json

import httpx
import pytest

import guardette.default_actions  # noqa: F401  (registers presidio_anonymize)
from guardette.actions import action_registry

PERSON = "PERSON"


def _handler(analyze_results, calls):
    """Mock /analyze (returns fixed results) and /anonymize (span-replaces)."""

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/analyze":
            return httpx.Response(200, json=[dict(r) for r in analyze_results])
        body = json.loads(request.content)
        text = body["text"]
        for r in sorted(body.get("analyzer_results", []), key=lambda x: x["start"], reverse=True):
            text = text[: r["start"]] + "[REDACTED]" + text[r["end"] :]
        return httpx.Response(200, json={"text": text, "items": []})

    return handler


def _patch_shared_client(monkeypatch, handler):
    monkeypatch.setattr(
        "guardette.default_actions.presidio_anonymize.get_shared_client",
        lambda _config: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _action(**kwargs):
    return action_registry.get_action_cls("presidio_anonymize").model_validate(kwargs, strict=True)


def _text_node(text):
    return {"type": "text", "text": text}


def _adf_doc(*texts):
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [_text_node(t) for t in texts]}],
    }


def _nodes(doc):
    return doc["content"][0]["content"]


@pytest.mark.anyio
async def test_json_path_anonymizes_and_calls_both_in_order(action_context, monkeypatch):
    calls = []
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 11, "end": 13, "score": 0.9}], calls))
    action_context.response.json_data = {"summary": "My name is Jo"}

    await _action(json_paths=["$.summary"]).response(action_context)

    assert action_context.response.json_data["summary"] == "My name is [REDACTED]"
    assert calls == ["/analyze", "/anonymize"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("data", "path", "redacted", "untouched"),
    [
        pytest.param(
            {"a": {"summary": "Jo"}, "b": {"c": {"summary": "Al"}}},
            "$..summary",
            [("a", "summary"), ("b", "c", "summary")],
            [],
            id="recursive-descent",
        ),
        pytest.param(
            {"issues": [{"fields": {"summary": "Jo"}}, {"fields": {"summary": "Al"}}]},
            "$.issues[*].fields.summary",
            [("issues", 0, "fields", "summary"), ("issues", 1, "fields", "summary")],
            [],
            id="wildcard",
        ),
        pytest.param(
            {"items": [{"k": "x", "v": "Jo"}, {"k": "y", "v": "Al"}]},
            '$.items[?(@.k=="x")].v',
            [("items", 0, "v")],
            [("items", 1, "v", "Al")],
            id="filter",
        ),
    ],
)
async def test_json_path_write_back_flavours(action_context, monkeypatch, data, path, redacted, untouched):
    calls = []
    # A full-span PERSON for the 2-char values ("Jo"/"Al").
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 2, "score": 0.9}], calls))
    action_context.response.json_data = data

    await _action(json_paths=[path]).response(action_context)

    def _get(keys):
        node = action_context.response.json_data
        for k in keys:
            node = node[k]
        return node

    for keys in redacted:
        assert _get(keys) == "[REDACTED]"
    for *keys, expected in untouched:
        assert _get(keys) == expected


@pytest.mark.anyio
async def test_non_string_and_empty_leaves_skip_http(action_context, monkeypatch):
    calls = []
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 2, "score": 0.9}], calls))
    action_context.response.json_data = {"empty": "", "blank": "   ", "num": 123, "nothing": None}

    await _action(json_paths=["$.empty", "$.blank", "$.num", "$.nothing"]).response(action_context)

    assert calls == []
    assert action_context.response.json_data == {"empty": "", "blank": "   ", "num": 123, "nothing": None}


@pytest.mark.anyio
async def test_duplicate_strings_call_presidio_once_per_distinct_value(action_context, monkeypatch):
    calls = []
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 2, "score": 0.9}], calls))
    action_context.response.json_data = {
        "changelog": {
            "histories": [
                {"items": [{"fromString": "Jo said", "toString": "Al said"}]},
                {"items": [{"fromString": "Al said", "toString": "Jo said"}]},
            ]
        }
    }

    await _action(
        json_paths=["$.changelog.histories[*].items[*].fromString", "$.changelog.histories[*].items[*].toString"]
    ).response(action_context)

    assert calls.count("/analyze") == 2
    assert calls.count("/anonymize") == 2
    items = [i for h in action_context.response.json_data["changelog"]["histories"] for i in h["items"]]
    assert [(i["fromString"], i["toString"]) for i in items] == [("[REDACTED] said", "[REDACTED] said")] * 2


@pytest.mark.anyio
async def test_duplicate_strings_all_redacted_when_presidio_fails(action_context, monkeypatch):
    _patch_shared_client(monkeypatch, _presidio_down)
    action_context.response.json_data = {"a": {"summary": "My name is Jo"}, "b": {"summary": "My name is Jo"}}

    await _action(json_paths=["$..summary"]).response(action_context)

    token = action_context.config.REDACT_TOKEN
    assert action_context.response.json_data == {"a": {"summary": token}, "b": {"summary": token}}


@pytest.mark.anyio
async def test_adf_reconstruction_one_analyze_per_field_one_anonymize_per_node(action_context, monkeypatch):
    calls = []
    # Adjacent inline nodes join directly, so the text is "JohnSmith"; a PERSON straddles both nodes (0..9).
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 9, "score": 0.9}], calls))
    doc = _adf_doc("John", "Smith")
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert calls.count("/analyze") == 1
    assert calls.count("/anonymize") == 2
    nodes = _nodes(action_context.response.json_data["fields"]["description"])
    assert [n["text"] for n in nodes] == ["[REDACTED]", "[REDACTED]"]
    assert len(nodes) == 2  # structure preserved


@pytest.mark.anyio
async def test_adf_entity_in_single_node_leaves_other_node(action_context, monkeypatch):
    calls = []
    # Entity covers only "John" (0..4) within "JohnSmith".
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 4, "score": 0.9}], calls))
    doc = _adf_doc("John", "Smith")
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert calls.count("/analyze") == 1
    assert calls.count("/anonymize") == 2
    assert [n["text"] for n in _nodes(action_context.response.json_data["fields"]["description"])] == [
        "[REDACTED]",
        "Smith",
    ]


@pytest.mark.anyio
async def test_adf_no_entities_is_noop_but_still_calls_services(action_context, monkeypatch):
    calls = []
    _patch_shared_client(monkeypatch, _handler([], calls))
    doc = _adf_doc("John", "Smith")
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert calls.count("/analyze") == 1
    assert calls.count("/anonymize") == 2
    assert [n["text"] for n in _nodes(action_context.response.json_data["fields"]["description"])] == ["John", "Smith"]


@pytest.mark.anyio
async def test_adf_whitespace_node_is_skipped(action_context, monkeypatch):
    calls = []
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 4, "score": 0.9}], calls))
    doc = _adf_doc("John", "   ")
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert calls.count("/analyze") == 1
    assert calls.count("/anonymize") == 1  # whitespace node not sent
    assert [n["text"] for n in _nodes(action_context.response.json_data["fields"]["description"])] == [
        "[REDACTED]",
        "   ",
    ]


@pytest.mark.anyio
async def test_requires_at_least_one_target():
    with pytest.raises(ValueError, match="at least one of json_paths or adf_paths"):
        _action()


def _presidio_down(_request):
    return httpx.Response(503)


def test_fail_mode_defaults_to_closed(action_context):
    assert action_context.config.PRESIDIO_FAIL_MODE == "closed"


@pytest.mark.anyio
async def test_presidio_failure_redacts_json_and_adf_fields_by_default(action_context, monkeypatch):
    _patch_shared_client(monkeypatch, _presidio_down)
    action_context.response.json_data = {
        "fields": {"summary": "My name is Jo", "description": _adf_doc("John", "Smith")}
    }

    await _action(json_paths=["$.fields.summary"], adf_paths=["$.fields.description"]).response(action_context)

    token = action_context.config.REDACT_TOKEN
    fields = action_context.response.json_data["fields"]
    assert fields["summary"] == token
    assert [n["text"] for n in _nodes(fields["description"])] == [token, token]
    assert "Jo" not in json.dumps(action_context.response.json_data)


@pytest.mark.anyio
async def test_presidio_failure_passes_through_when_fail_mode_open(action_context, monkeypatch):
    _patch_shared_client(monkeypatch, _presidio_down)
    monkeypatch.setattr(action_context.config, "PRESIDIO_FAIL_MODE", "open")
    action_context.response.json_data = {"fields": {"summary": "My name is Jo", "description": _adf_doc("John")}}

    await _action(json_paths=["$.fields.summary"], adf_paths=["$.fields.description"]).response(action_context)

    fields = action_context.response.json_data["fields"]
    assert fields["summary"] == "My name is Jo"
    assert [n["text"] for n in _nodes(fields["description"])] == ["John"]


def _recording_handler(analyze_results, analyzed):
    """Like `_handler`, but records the text sent to /analyze."""
    inner = _handler(analyze_results, [])

    def handler(request):
        if request.url.path == "/analyze":
            analyzed.append(json.loads(request.content)["text"])
        return inner(request)

    return handler


@pytest.mark.anyio
async def test_adf_entity_split_by_formatting_is_analyzed_as_written(action_context, monkeypatch):
    analyzed = []
    email = "jane.doe@example.com"
    _patch_shared_client(
        monkeypatch,
        _recording_handler([{"entity_type": "EMAIL_ADDRESS", "start": 0, "end": len(email), "score": 1.0}], analyzed),
    )
    doc = _adf_doc("jane", ".doe@example.com")
    doc["content"][0]["content"][0]["marks"] = [{"type": "strong"}]
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert analyzed == [email]
    assert [n["text"] for n in _nodes(action_context.response.json_data["fields"]["description"])] == [
        "[REDACTED]",
        "[REDACTED]",
    ]


@pytest.mark.anyio
async def test_adf_blocks_and_hard_breaks_are_separated(action_context, monkeypatch):
    analyzed = []
    _patch_shared_client(monkeypatch, _recording_handler([], analyzed))
    doc = {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [_text_node("first"), {"type": "hardBreak"}, _text_node("line")]},
            {"type": "paragraph", "content": [_text_node("second")]},
        ],
    }
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert analyzed == ["first\nline\nsecond"]


@pytest.mark.anyio
async def test_adf_mention_names_and_link_targets_are_anonymized(action_context, monkeypatch):
    calls = []
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 3, "score": 0.9}], calls))
    mention = {"type": "mention", "attrs": {"id": "557058:abc", "text": "@Jane Doe", "accessLevel": ""}}
    link_text = {
        "type": "text",
        "text": "mail",
        "marks": [{"type": "link", "attrs": {"href": "mailto:jane@example.com", "title": "Jane"}}],
    }
    card = {"type": "inlineCard", "attrs": {"url": "https://example.com/u/jane"}}
    doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [mention, link_text, card]}]}
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    # The mock analyzer flags characters 0..3 of every string it is sent; mention names are sent without the "@".
    assert mention["attrs"] == {"id": "557058:abc", "text": "@[REDACTED]e Doe", "accessLevel": ""}
    assert link_text["marks"][0]["attrs"] == {"href": "[REDACTED]lto:jane@example.com", "title": "[REDACTED]e"}
    assert card["attrs"]["url"] == "[REDACTED]ps://example.com/u/jane"
    assert link_text["text"] == "[REDACTED]l"


@pytest.mark.anyio
async def test_adf_attributes_fail_closed(action_context, monkeypatch):
    def handler(request):
        return httpx.Response(503)

    _patch_shared_client(monkeypatch, handler)
    mention = {"type": "mention", "attrs": {"id": "557058:abc", "text": "@Jane Doe"}}
    doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [mention]}]}
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert mention["attrs"] == {"id": "557058:abc", "text": "@" + action_context.config.REDACT_TOKEN}


@pytest.mark.anyio
async def test_adf_mention_name_is_analyzed_without_the_at_sign(action_context, monkeypatch):
    analyzed = []
    _patch_shared_client(monkeypatch, _recording_handler([], analyzed))
    mention = {"type": "mention", "attrs": {"id": "557058:abc", "text": "@Jane Doe"}}
    doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [mention]}]}
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert analyzed == ["Jane Doe"]
    assert mention["attrs"]["text"] == "@Jane Doe"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("node", "attr"),
    [
        ({"type": "status", "attrs": {"text": "Jane's", "color": "blue", "localId": "s1"}}, "text"),
        ({"type": "placeholder", "attrs": {"text": "Jane's"}}, "text"),
        ({"type": "mediaInline", "attrs": {"id": "m1", "collection": "c", "alt": "Jane's"}}, "alt"),
        ({"type": "inlineExtension", "attrs": {"extensionKey": "k", "extensionType": "t", "text": "Jane's"}}, "text"),
    ],
)
async def test_adf_inline_free_text_attributes_are_anonymized(action_context, monkeypatch, node, attr):
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 4, "score": 0.9}], []))
    identifiers = {k: v for k, v in node["attrs"].items() if k != attr}
    doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [node]}]}
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert node["attrs"][attr] == "[REDACTED]'s"
    assert {k: v for k, v in node["attrs"].items() if k != attr} == identifiers


@pytest.mark.anyio
async def test_adf_block_titles_and_nested_attributes_are_anonymized(action_context, monkeypatch):
    _patch_shared_client(monkeypatch, _handler([{"entity_type": PERSON, "start": 0, "end": 4, "score": 0.9}], []))
    expand = {"type": "expand", "attrs": {"title": "Jane's notes"}, "content": [{"type": "paragraph"}]}
    card = {"type": "blockCard", "attrs": {"data": {"@type": "Document", "name": "Jane's doc", "tags": ["Jane"]}}}
    extension = {
        "type": "extension",
        "attrs": {
            "extensionKey": "toc",
            "extensionType": "com.example.macro",
            "parameters": {"macroParams": {"title": {"value": "Jane's page"}}},
        },
    }
    doc = {"type": "doc", "version": 1, "content": [expand, card, extension]}
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description"]).response(action_context)

    assert expand["attrs"]["title"] == "[REDACTED]'s notes"
    assert card["attrs"]["data"] == {"@type": "[REDACTED]ment", "name": "[REDACTED]'s doc", "tags": ["[REDACTED]"]}
    assert extension["attrs"]["parameters"] == {"macroParams": {"title": {"value": "[REDACTED]'s page"}}}
    assert (extension["attrs"]["extensionKey"], extension["attrs"]["extensionType"]) == ("toc", "com.example.macro")


@pytest.mark.anyio
async def test_adf_path_to_an_inline_node_list_joins_adjacent_nodes(action_context, monkeypatch):
    analyzed = []
    email = "jane.doe@example.com"
    _patch_shared_client(
        monkeypatch,
        _recording_handler([{"entity_type": "EMAIL_ADDRESS", "start": 0, "end": len(email), "score": 1.0}], analyzed),
    )
    doc = _adf_doc("jane", ".doe@example.com")
    action_context.response.json_data = {"fields": {"description": doc}}

    await _action(adf_paths=["$.fields.description.content[0].content"]).response(action_context)

    assert analyzed == [email]
    assert [n["text"] for n in _nodes(action_context.response.json_data["fields"]["description"])] == [
        "[REDACTED]",
        "[REDACTED]",
    ]

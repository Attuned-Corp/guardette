import asyncio
import logging
from collections import Counter

from pydantic import ConfigDict, Field, model_validator

from guardette.actions import Action, ActionContext, action_registry
from guardette.presidio import PresidioClient, get_shared_client

logger = logging.getLogger("guardette")

# ADF attributes that can hold free text, names or addresses (from the ADF JSON schema). Identifiers, colours,
# layout values and emoji codes are left alone, for example a mention's `id` or an extension's `extensionKey`.
_ADF_NODE_TEXT_ATTRS = {
    "mention": ("text",),
    "status": ("text",),
    "placeholder": ("text",),
    "expand": ("title",),
    "nestedExpand": ("title",),
    "inlineCard": ("url",),
    "blockCard": ("url",),
    "embedCard": ("url",),
    "media": ("alt", "url"),
    "mediaInline": ("alt", "url"),
    "extension": ("text",),
    "bodiedExtension": ("text",),
    "inlineExtension": ("text",),
}
# Attributes whose value is an arbitrary object (link metadata, extension parameters): every string inside is
# anonymized, whatever its shape.
_ADF_NODE_NESTED_ATTRS = {
    "inlineCard": ("data",),
    "blockCard": ("data", "datasource"),
    "extension": ("parameters",),
    "bodiedExtension": ("parameters",),
    "inlineExtension": ("parameters",),
}
_ADF_MARK_TEXT_ATTRS = {"link": ("href", "title"), "fragment": ("name",)}


def _collect_strings(container, key, attr_targets):
    value = container[key]
    if isinstance(value, str):
        attr_targets.append((container, key))
    elif isinstance(value, dict):
        for child_key in value:
            _collect_strings(value, child_key, attr_targets)
    elif isinstance(value, list):
        for index in range(len(value)):
            _collect_strings(value, index, attr_targets)


def _collect_text_attrs(item, text_attrs_by_type, attr_targets, nested_attrs_by_type=None):
    attrs = item.get("attrs")
    if not isinstance(attrs, dict):
        return
    item_type = item.get("type")
    for key in text_attrs_by_type.get(item_type, ()):
        if isinstance(attrs.get(key), str):
            attr_targets.append((attrs, key))
    for key in (nested_attrs_by_type or {}).get(item_type, ()):
        if key in attrs:
            _collect_strings(attrs, key, attr_targets)


def _walk_adf(node, segments, attr_targets, *, in_content_list=False):
    """Collect an ADF value's text nodes and text-bearing attributes.

    `segments` gets (text_node, separator) pairs. Adjacent text nodes in the same `content` list are one run
    of inline text split only by formatting, so they join with no separator; anything else (another block,
    a hard break, a mention) separates with a newline.
    `attr_targets` gets (container, key) pairs for the free-text attributes listed above.
    """
    if isinstance(node, list):
        previous_was_text = False
        for child in node:
            if isinstance(child, dict) and isinstance(child.get("text"), str):
                segments.append((child, "" if (in_content_list and previous_was_text) else "\n"))
                previous_was_text = True
            else:
                previous_was_text = False
            _walk_adf(child, segments, attr_targets, in_content_list=False)
        return
    if not isinstance(node, dict):
        return
    _collect_text_attrs(node, _ADF_NODE_TEXT_ATTRS, attr_targets, _ADF_NODE_NESTED_ATTRS)
    for mark in node.get("marks") or []:
        if isinstance(mark, dict):
            _collect_text_attrs(mark, _ADF_MARK_TEXT_ATTRS, attr_targets)
    content = node.get("content")
    if isinstance(content, list):
        _walk_adf(content, segments, attr_targets, in_content_list=True)


@action_registry.register("presidio_anonymize")
class PresidioAnonymize(Action):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    json_paths: list[str] = Field(default_factory=list)
    adf_paths: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_targets(self):
        if not self.json_paths and not self.adf_paths:
            raise ValueError("presidio_anonymize requires at least one of json_paths or adf_paths")
        return self

    async def response(self, ctx: ActionContext):
        client = PresidioClient(ctx.config)
        http = get_shared_client(ctx.config)
        sem = asyncio.Semaphore(ctx.config.PRESIDIO_MAX_CONCURRENCY)
        fail_closed = ctx.config.PRESIDIO_FAIL_MODE == "closed"

        outcomes: Counter[str] = Counter()

        def record(outcome):
            outcomes[outcome] += 1

        async def run(text):
            async with sem:
                return await client.anonymize_text(http, text, fail_closed=fail_closed, on_outcome=record)

        # Jira repeats text heavily (e.g. changelog fromString/toString), so each distinct string makes
        # one round trip through both Presidio services per response and every copy gets that result.
        pending: dict[str, asyncio.Task[str]] = {}

        def anonymize_once(value):
            if not isinstance(value, str):
                return run(value)
            if value not in pending:
                pending[value] = asyncio.ensure_future(run(value))
            return pending[value]

        for path in self.json_paths:

            async def batch(values):
                return await asyncio.gather(*(anonymize_once(v) for v in values))

            await ctx.update_json_path_async(ctx.response.json_data, path, batch)

        for path in self.adf_paths:
            await _anonymize_adf_fields(ctx, path, client, http, sem, fail_closed, record)

        if outcomes:
            logger.debug("presidio_anonymize processed fields", extra={"outcomes": dict(outcomes)})


def _collect_adf(container):
    segments, attr_targets = [], []
    if isinstance(container, list):
        # The matched value is itself a content list, such as a paragraph's inline nodes.
        _walk_adf(container, segments, attr_targets, in_content_list=True)
    else:
        # Wrapped so that a matched bare text node is still collected.
        _walk_adf([container], segments, attr_targets)
    return segments, attr_targets


async def _anonymize_adf_fields(ctx, path, client, http, sem, fail_closed, record):
    expr = ctx.get_json_path_expr(path)
    containers = [m.value for m in expr.find(ctx.response.json_data)]
    for container in containers:
        segments, attr_targets = _collect_adf(container)

        async def anon_attr(attrs, key):
            value = attrs[key]
            # Mention names are stored as "@Name"; the "@" stops Presidio recognising the name.
            prefix = "@" if value.startswith("@") else ""
            async with sem:
                anonymized = await client.anonymize_text(
                    http, value[len(prefix) :], fail_closed=fail_closed, on_outcome=record
                )
            attrs[key] = prefix + anonymized

        await asyncio.gather(*(anon_attr(attrs, key) for attrs, key in attr_targets))

        if not segments:
            continue

        # Reconstruct the field's text as it reads, and record each node's window in it.
        nodes = [node for node, _ in segments]
        parts, spans, cursor = [], [], 0
        for index, (node, separator) in enumerate(segments):
            if index:
                parts.append(separator)
                cursor += len(separator)
            text = node["text"]
            spans.append((cursor, cursor + len(text)))
            parts.append(text)
            cursor += len(text)
        full = "".join(parts)

        try:
            async with sem:
                results = await client.analyze(http, full)
        except Exception:
            outcome = "failure" if fail_closed else "fail_open_passthrough"
            for node in nodes:
                if not node["text"].strip():
                    continue
                if fail_closed:
                    node["text"] = ctx.config.REDACT_TOKEN
                record(outcome)
            continue  # fail-open: leave the field untouched

        async def anon_node(node, window, _results=results):
            if not node["text"].strip():
                return
            ns, ne = window
            local = [
                {
                    "entity_type": r["entity_type"],
                    "start": max(r["start"], ns) - ns,
                    "end": min(r["end"], ne) - ns,
                    "score": r["score"],
                }
                for r in _results
                if r["start"] < ne and r["end"] > ns
            ]
            async with sem:
                try:
                    node["text"] = await client.anonymize(http, node["text"], local)
                except Exception:
                    if fail_closed:
                        node["text"] = ctx.config.REDACT_TOKEN
                        record("failure")
                    else:
                        record("fail_open_passthrough")
                else:
                    record("success")

        await asyncio.gather(*(anon_node(n, w) for n, w in zip(nodes, spans, strict=True)))

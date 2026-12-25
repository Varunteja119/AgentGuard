"""Trusted host grants; never construct a grant from an LLM response or prompt."""

import json
import re
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from app.schemas.actions import REQUEST_ID_PATTERN
from app.schemas.catalog import normalize
from app.schemas.tools import TOOL_CATALOG

READ_TOOLS = frozenset({"get_order", "read_document", "get_expense"})


def canonical_arguments(tool, arguments):
    return json.dumps(
        normalize(tool, arguments).model_dump(exclude={"tool"}),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def strict_json_object(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate authorization argument")
            result[key] = value
        return result

    data = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise TypeError("authorized arguments must be a JSON object")
    return data


@dataclass(frozen=True)
class HostIntent:
    mode: Literal["none", "read-only", "exact"] = "read-only"
    tool: str | None = None
    arguments_json: str | None = None
    request_id: str | None = None

    def __post_init__(self):
        if self.mode == "exact":
            if not isinstance(self.tool, str) or not isinstance(
                self.arguments_json, str
            ):
                raise ValueError("exact intent requires tool and arguments")
            if (
                canonical_arguments(self.tool, strict_json_object(self.arguments_json))
                != self.arguments_json
            ):
                raise ValueError("intent arguments are not canonical")
            if not isinstance(self.request_id, str) or not re.fullmatch(
                REQUEST_ID_PATTERN, self.request_id
            ):
                raise ValueError("exact intent requires a valid request ID")
        elif self.mode not in ("read-only", "none") or any(
            value is not None
            for value in (self.tool, self.arguments_json, self.request_id)
        ):
            raise ValueError("invalid host intent")

    @classmethod
    def exact(cls, tool, arguments, *, request_id=None):
        return cls(
            "exact",
            tool,
            canonical_arguments(tool, arguments),
            uuid4().hex if request_id is None else request_id,
        )

    def allows_tool(self, tool):
        return (self.mode == "read-only" and tool in READ_TOOLS) or (
            self.mode == "exact" and tool == self.tool
        )

    def permits(self, tool, arguments):
        if not self.allows_tool(tool):
            return False
        try:
            canonical = canonical_arguments(tool, arguments)
        except (ValueError, TypeError, RecursionError):
            return False
        return self.mode == "read-only" or canonical == self.arguments_json

    def key(self, request_id=None):
        if self.mode == "exact":
            if request_id is not None and request_id != self.request_id:
                raise ValueError("request ID differs from host intent")
            return self.request_id
        return request_id

    def validate_domain(self, domain):
        if domain not in TOOL_CATALOG:
            raise ValueError("unknown domain")
        if self.mode == "exact" and self.tool not in TOOL_CATALOG[domain]:
            raise ValueError("authorized tool is outside the selected domain")


def add_intent_arguments(parser):
    parser.add_argument(
        "--intent", choices=("none", "read-only", "exact"), default="read-only"
    )
    parser.add_argument(
        "--authorize-tool", help="Trusted operator: exact public tool name"
    )
    parser.add_argument(
        "--authorize-arguments", help="Trusted operator: exact JSON arguments"
    )


def intent_from_args(args, *, require_request_id=False):
    if args.intent == "exact":
        if args.authorize_tool is None or args.authorize_arguments is None:
            raise ValueError(
                "exact intent requires --authorize-tool and --authorize-arguments"
            )
        if require_request_id and args.request_id is None:
            raise ValueError(
                "exact MCP intent requires --request-id; reuse it for the same authorization"
            )
        return HostIntent.exact(
            args.authorize_tool,
            strict_json_object(args.authorize_arguments),
            request_id=args.request_id,
        )
    if args.authorize_tool is not None or args.authorize_arguments is not None:
        raise ValueError("authorization arguments require --intent exact")
    return HostIntent(args.intent)

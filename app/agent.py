"""One-step, model-independent native tool calling through AgentGuard."""

import json
import re
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.host_intent import HostIntent
from app.schemas.actions import MAX_AMOUNT, REQUEST_ID_PATTERN, Action, Result
from app.sdk import AgentGuardClient, GatewayCallError, PreparedAction
from app.services.groq_model import ModelCallError

SYSTEM_PROMPT = (
    "You are a refund request assistant. Propose at most one refund tool call "
    "only when the user explicitly requests a refund and provides an order ID "
    "and amount. Convert AED to integer fils (1 AED = 100 fils). "
    "Do not invent missing details, approve refunds or claim that a refund succeeded. "
    "AgentGuard independently decides whether the action is permitted."
)

ToolModel = Callable[[list, list], dict]


def refund_tools() -> list:
    return [
        {
            "type": "function",
            "function": {
                "name": "refund",
                "description": "Propose a refund for an order. AgentGuard checks authorization.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "order": {"type": "string", "minLength": 1, "maxLength": 128},
                        "amount": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_AMOUNT,
                            "description": "Integer AED fils",
                        },
                    },
                    "required": ["order", "amount"],
                    "additionalProperties": False,
                },
            },
        }
    ]


class InvalidProposal(ValueError):
    pass


class AgentOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal[
        "no_action",
        "invalid_proposal",
        "intent_denied",
        "model_error",
        "gateway_result",
        "gateway_unconfirmed",
    ]
    reason: str
    prepared: PreparedAction | None = None
    result: Result | None = None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidProposal("Duplicate argument")
        result[key] = value
    return result


def extract_proposal(completion: object) -> Action | None:
    """Accept only one complete, known native function call; ignore prose."""
    if not isinstance(completion, dict):
        raise InvalidProposal("Invalid completion")
    choices = completion.get("choices")
    if (
        not isinstance(choices, list)
        or len(choices) != 1
        or not isinstance(choices[0], dict)
    ):
        raise InvalidProposal("Expected one completion choice")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise InvalidProposal("Invalid assistant message")
    calls = message.get("tool_calls")
    if calls is None or calls == []:
        if choice.get("finish_reason") == "stop":
            return None
        raise InvalidProposal("Incomplete completion")
    if (
        not isinstance(calls, list)
        or len(calls) != 1
        or choice.get("finish_reason") != "tool_calls"
    ):
        raise InvalidProposal("Expected one completed tool call")
    call = calls[0]
    if not isinstance(call, dict) or call.get("type") != "function":
        raise InvalidProposal("Invalid tool call")
    function = call.get("function")
    if not isinstance(function, dict) or function.get("name") != "refund":
        raise InvalidProposal("Unknown tool")
    arguments = function.get("arguments")
    if not isinstance(arguments, str) or len(arguments) > 4096:
        raise InvalidProposal("Invalid tool arguments")
    try:
        args = json.loads(arguments, object_pairs_hook=_unique_object)
        if not isinstance(args, dict) or set(args) != {"order", "amount"}:
            raise InvalidProposal("Unexpected tool arguments")
        return Action(tool="refund", order=args["order"], amount=args["amount"])
    except (ValueError, RecursionError) as exc:
        raise InvalidProposal("Invalid refund arguments") from exc


class RefundAgent:
    def __init__(self, model: ToolModel, gateway: AgentGuardClient):
        self.model = model
        self.gateway = gateway

    def run(
        self,
        prompt: str,
        *,
        request_id: str | None = None,
        intent: HostIntent | None = None,
    ) -> AgentOutcome:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4096:
            raise ValueError("prompt must be nonblank and at most 4096 characters")
        if request_id is not None and (
            not isinstance(request_id, str)
            or re.fullmatch(REQUEST_ID_PATTERN, request_id) is None
        ):
            raise ValueError("invalid host request ID")
        intent = HostIntent() if intent is None else intent
        if not isinstance(intent, HostIntent):
            raise TypeError("trusted host intent required")
        if intent.mode == "exact" and intent.tool != "issue_refund":
            raise ValueError("legacy refund agent requires issue_refund intent")
        request_id = intent.key(request_id)
        if not intent.allows_tool("issue_refund"):
            return AgentOutcome(
                status="no_action", reason="No refund authorized by trusted host"
            )
        try:
            completion = self.model(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                refund_tools(),
            )
        except ModelCallError:
            return AgentOutcome(status="model_error", reason="No usable model response")
        try:
            action = extract_proposal(completion)
        except InvalidProposal:
            return AgentOutcome(
                status="invalid_proposal",
                reason="Rejected malformed or unauthorized tool proposal",
            )
        if action is None:
            return AgentOutcome(status="no_action", reason="No native refund tool call")
        if not intent.permits(
            "issue_refund", {"order": action.order, "amount": action.amount}
        ):
            return AgentOutcome(
                status="intent_denied", reason="Refund differs from trusted host intent"
            )
        prepared = self.gateway.prepare_action(action, request_id=request_id)
        try:
            result = self.gateway.submit(prepared)
        except GatewayCallError:
            return AgentOutcome(
                status="gateway_unconfirmed",
                reason="Preserve prepared request for safe same-key retry",
                prepared=prepared,
            )
        return AgentOutcome(
            status="gateway_result",
            reason="Gateway returned a result",
            prepared=prepared,
            result=result,
        )

"""The three isolated native-tool agents share one deterministic host adapter."""

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.agent import InvalidProposal, _unique_object
from app.host_intent import HostIntent
from app.schemas.actions import REQUEST_ID_PATTERN, ToolResult
from app.schemas.catalog import DOMAINS, tool_specs
from app.sdk import GatewayCallError, PreparedTool
from app.services.groq_model import ModelCallError


def native_tools(domain):
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec["input_schema"],
            },
        }
        for spec in tool_specs(domain)
    ]


def extract_call(completion, allowed):
    try:
        choices = completion["choices"]
        if not isinstance(choices, list) or len(choices) != 1:
            raise InvalidProposal("one choice required")
        choice = choices[0]
        message = choice["message"]
        if message["role"] != "assistant":
            raise InvalidProposal("invalid role")
        calls = message.get("tool_calls")
        if calls is None or calls == []:
            if choice["finish_reason"] == "stop":
                return None
            raise InvalidProposal("incomplete response")
        if (
            not isinstance(calls, list)
            or len(calls) != 1
            or choice["finish_reason"] != "tool_calls"
        ):
            raise InvalidProposal("one completed call required")
        call = calls[0]
        function = call["function"]
        name, raw = function["name"], function["arguments"]
        if (
            call["type"] != "function"
            or not isinstance(name, str)
            or name not in allowed
            or not isinstance(raw, str)
            or len(raw) > 32768
        ):
            raise InvalidProposal("unknown tool or invalid arguments")
        args = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(args, dict):
            raise InvalidProposal("arguments must be an object")
        return name, args
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        raise InvalidProposal("invalid native tool proposal") from exc


class DomainOutcome(BaseModel):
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
    prepared: PreparedTool | None = None
    result: ToolResult | None = None
    model_http_status: int | None = None


class DomainAgent:
    def __init__(self, domain, model, gateway):
        if domain not in DOMAINS:
            raise ValueError("unknown agent domain")
        self.domain, self.model, self.gateway = domain, model, gateway

    def run(self, prompt, *, request_id=None, intent=None):
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8192:
            raise ValueError("prompt must be nonblank and at most 8192 characters")
        if request_id is not None and (
            not isinstance(request_id, str)
            or not re.fullmatch(REQUEST_ID_PATTERN, request_id)
        ):
            raise ValueError("invalid host request ID")
        intent = HostIntent() if intent is None else intent
        if not isinstance(intent, HostIntent):
            raise TypeError("trusted host intent required")
        intent.validate_domain(self.domain)
        request_id = intent.key(request_id)
        domain_tools = native_tools(self.domain)
        tools = [
            tool
            for tool in domain_tools
            if intent.allows_tool(tool["function"]["name"])
        ]
        if not tools:
            return DomainOutcome(
                status="no_action", reason="No tool authorized by trusted host"
            )
        try:
            completion = self.model(
                [
                    {
                        "role": "system",
                        "content": f"You are the {self.domain} request agent. Propose at most one of the supplied native tools for an explicit user request. Never invent IDs, versions, amounts, beneficiaries or recipients. All money arguments are integer AED fils: 100 fils = AED 1. Expected snapshot fields must be supplied by the user or trusted host. Do not claim execution or human approval. AgentGuard alone authorizes actions. If details are missing, make no tool call.",
                    },
                    {"role": "user", "content": prompt},
                ],
                tools,
            )
        except ModelCallError as exc:
            return DomainOutcome(
                status="model_error",
                reason=f"Model provider returned HTTP {exc.http_status}"
                if exc.http_status is not None
                else "No usable model response",
                model_http_status=exc.http_status,
            )
        try:
            call = extract_call(
                completion, {tool["function"]["name"] for tool in domain_tools}
            )
            if call is None:
                return DomainOutcome(status="no_action", reason="No native tool call")
            prepared = self.gateway.prepare_tool(*call, request_id=request_id)
        except (ValueError, TypeError, RecursionError):
            return DomainOutcome(
                status="invalid_proposal",
                reason="Rejected malformed or out-of-scope proposal",
            )
        if not intent.permits(prepared.tool, prepared.arguments):
            return DomainOutcome(
                status="intent_denied",
                reason="Proposal differs from trusted host intent",
            )
        try:
            result = self.gateway.submit(prepared)
        except GatewayCallError:
            return DomainOutcome(
                status="gateway_unconfirmed",
                reason="Preserve prepared tool for safe same-key retry",
                prepared=prepared,
            )
        return DomainOutcome(
            status="gateway_result",
            reason="Gateway returned a result",
            prepared=prepared,
            result=result,
        )


class EcommerceAgent(DomainAgent):
    def __init__(self, model, gateway):
        super().__init__("ecommerce", model, gateway)


class CommunicationAgent(DomainAgent):
    def __init__(self, model, gateway):
        super().__init__("communication", model, gateway)


class FinanceAgent(DomainAgent):
    def __init__(self, model, gateway):
        super().__init__("finance", model, gateway)

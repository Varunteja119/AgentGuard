"""Tenant-scoped local order tools. No carrier or payment-provider side effects."""

from types import MappingProxyType

from pydantic import ValidationError

from app.models import Order
from app.schemas.actions import Result
from app.schemas.tools import (
    CancelOrderCommand,
    GetOrderCommand,
    OrderResultData,
    UpdateAddressCommand,
)
from app.services.local_tools import LocalToolHandler
from app.services.policy_engine import authorize_tool_policy
from app.services.postgres import evaluate_command


class OrderHandler(LocalToolHandler):
    def decide(self, db, actor, action, active):
        verdict = authorize_tool_policy(actor, self.name, active)
        if verdict.decision == "deny":
            return verdict
        order = db.get(
            Order,
            (actor.tenant_id, action.order),
            with_for_update=True,
            populate_existing=True,
        )
        if order is None:
            return Result(decision="deny", reason="order unavailable")
        try:
            self.data(order)
        except ValidationError:
            return Result(decision="deny", reason="invalid order state")
        if self.name != "get_order":
            if order.status != "processing":
                return Result(decision="deny", reason="order not editable")
            if order.version != action.expected_version:
                return Result(decision="deny", reason="stale order version")
        # A configured role or approval never bypasses the resource checks.
        return verdict

    @staticmethod
    def data(order):
        # Do not broadcast shipping addresses or customer details to the model.
        return OrderResultData(
            order=order.order_id,
            status=order.status,
            version=order.version,
            paid_amount=order.paid_amount,
            currency=order.currency,
        ).model_dump()

    def apply_allowed(self, db, key, action, queued):
        order = db.get(Order, (key["tenant_id"], action.order))
        if self.name == "cancel_order":
            order.status = "cancelled"
            order.version += 1
        elif self.name == "update_address":
            order.shipping_address = action.address
            order.version += 1
        return self.persist_receipt(db, key, self.data(order))

    def validate_receipt(self, action, data):
        data = OrderResultData.model_validate(data).model_dump()
        if data["order"] != action.order:
            return None
        if self.name != "get_order" and (
            data["version"] != action.expected_version + 1
            or data["status"]
            != ("cancelled" if self.name == "cancel_order" else "processing")
        ):
            return None
        return data


ORDER_HANDLERS = MappingProxyType(
    {
        "get_order": OrderHandler("get_order", GetOrderCommand),
        "cancel_order": OrderHandler("cancel_order", CancelOrderCommand),
        "update_address": OrderHandler("update_address", UpdateAddressCommand),
    }
)


def submit_order_tool(sessions, identity, request_id, action, *, queued=False):
    handler = ORDER_HANDLERS[action.tool]
    with sessions.begin() as db:
        return evaluate_command(
            db, identity, request_id, action, handler, queued=queued
        )

"""Registered local handlers available to trusted reviewers."""

from types import MappingProxyType

from app.services.communication import COMMUNICATION_HANDLERS
from app.services.ecommerce import ORDER_HANDLERS
from app.services.finance import FINANCE_HANDLERS

LOCAL_HANDLERS = MappingProxyType(
    {**ORDER_HANDLERS, **COMMUNICATION_HANDLERS, **FINANCE_HANDLERS}
)

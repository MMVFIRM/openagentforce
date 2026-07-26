"""Salesforce-native integration for OpenAgentForce, within Cognitive Agent Platform."""

from .client import SalesforceClient, SalesforceApiError
from .schema import SalesforceSchemaCatalog, SchemaValidationError
from .graph import SalesforceGraphStore
from .auth import SalesforceTokenManager, SalesforceAuthConfig, SalesforceToken

__all__ = [
    "SalesforceClient", "SalesforceApiError", "SalesforceSchemaCatalog",
    "SchemaValidationError", "SalesforceGraphStore", "SalesforceTokenManager",
    "SalesforceAuthConfig", "SalesforceToken",
]

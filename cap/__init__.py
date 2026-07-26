"""OpenAgentForce implementation package.

The internal module name remains ``cap`` for compatibility with prior Cognitive
Agent Platform releases.
"""
from .branding import PRODUCT_NAME, PRODUCT_VERSION, ASSISTANT_NAME, PLATFORM_NAME, COGNITIVE_ENGINE_NAME

__all__ = ["PRODUCT_NAME", "PRODUCT_VERSION", "ASSISTANT_NAME", "PLATFORM_NAME", "COGNITIVE_ENGINE_NAME"]
__version__ = PRODUCT_VERSION

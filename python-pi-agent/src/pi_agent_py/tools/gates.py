"""Compatibility re-export for ``pi_agent_py.tools.policy.gates``."""

from .policy.gates import DeclaredSideEffectGate, TrustedToolExecutionGate

__all__ = ["DeclaredSideEffectGate", "TrustedToolExecutionGate"]

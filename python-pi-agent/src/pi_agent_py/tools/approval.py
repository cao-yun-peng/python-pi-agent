"""Compatibility re-export for ``pi_agent_py.tools.policy.approval``."""

from .policy.approval import DenyByDefaultApprovalPolicy, StaticApprovalPolicy

__all__ = ["DenyByDefaultApprovalPolicy", "StaticApprovalPolicy"]

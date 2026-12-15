"""Canonical free-form model instructions used by the AEGIS backend."""

from server.prompts.agent import (
    build_native_context_messages,
    build_native_agent_system_prompt,
)
from server.prompts.context import build_compacted_history_summary

__all__ = [
    "build_compacted_history_summary",
    "build_native_context_messages",
    "build_native_agent_system_prompt",
]

from __future__ import annotations


from server.services.llm.openai_provider import OpenAIProvider
from server.domain.llm.types import LLMToolDefinition


###############################################################################
def _tool() -> LLMToolDefinition:
    return LLMToolDefinition(
        name="discover_geospatial_capabilities",
        description="List catalog",
        parameters_json_schema={"type": "object", "properties": {}},
    )


###############################################################################
def test_openai_converts_tool_definitions() -> None:
    schema = OpenAIProvider.tool_to_openai_schema(_tool())
    assert schema == {
        "type": "function",
        "name": "discover_geospatial_capabilities",
        "description": "List catalog",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "strict": True,
    }


###############################################################################
def test_openai_converts_assistant_tool_calls_and_tool_results() -> None:
    messages = OpenAIProvider.normalize_tool_messages(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "name": "discover_geospatial_capabilities",
                        "arguments": {"limit": 5},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "name": "discover_geospatial_capabilities",
                "content": '{"ok":true}',
            },
        ]
    )

    assert messages[0]["type"] == "function_call"
    assert messages[0]["name"] == "discover_geospatial_capabilities"
    assert messages[0]["arguments"] == '{"limit":5}'
    assert messages[1] == {
        "type": "function_call_output",
        "call_id": "call-1",
        "output": '{"ok":true}',
    }

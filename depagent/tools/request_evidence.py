"""Describe the decision-step action that routes a request to one of this task's read tools."""

MORE = "request_evidence"


def more_schema(tools):
    properties = {
        "reason": {"type": "string", "description": "Which uncertainty about this failure prevents an edit?"},
        "tool": {"type": "string", "enum": [tool.name for tool in tools]},
    }
    for tool in tools:
        properties.update(tool.parameters["properties"])
    return {"type": "function", "function": {
        "name": MORE, "description": "Request one specific piece of evidence before changing the current failing code.",
        "parameters": {"type": "object", "additionalProperties": False, "required": ["reason", "tool"], "properties": properties},
    }}

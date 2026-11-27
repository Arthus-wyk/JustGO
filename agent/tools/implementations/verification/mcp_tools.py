"""Register the MCP tool for verifying previous tool results."""
from agent.tools.schemas.inputs import ToolSpec
from agent.tools.schemas.verification import VerifyLastToolResultInput, VerifyLastToolResultOutput
from service.mcp.server import verify_last_tool_result

TOOL_NAME = "verify_last_tool_result"
TOOL_DOMAINS = {TOOL_NAME: set()}


def specs() -> list[ToolSpec]:
    return [ToolSpec(
        name=TOOL_NAME,
        description=verify_last_tool_result.__doc__ or TOOL_NAME,
        input_contract=VerifyLastToolResultInput,
        handler=verify_last_tool_result,
        output_model=VerifyLastToolResultOutput,
        replay_safe=True,
    )]

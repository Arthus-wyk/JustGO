"""Instrumentation for the project's non-streaming model transport."""
from functools import wraps

from observability import span


def observe_model_call(call):
    @wraps(call)
    async def observed(client, **kwargs):
        if kwargs.get("stream"):
            return await call(client, **kwargs)
        with span("model_request", kind="generation", model=kwargs.get("model"),
                  input=kwargs.get("messages")) as observation:
            result = await call(client, **kwargs)
            try:
                message = result.message
                calls = [item.model_dump(mode="json") if hasattr(item, "model_dump") else item
                         for item in (message.tool_calls or [])]
                usage = {}
                fields = getattr(result, "usage_fields", None)
                if (fields is None or "input" in fields) and getattr(result, "prompt_eval_count", None) is not None:
                    usage["input"] = int(result.prompt_eval_count)
                if (fields is None or "output" in fields) and getattr(result, "eval_count", None) is not None:
                    usage["output"] = int(result.eval_count)
                observation.update(output={"content": message.content, "tool_calls": calls},
                                   **({"usage_details": usage} if usage else {}))
            except Exception:
                # Telemetry extraction is never allowed to change the model response.
                pass
            return result
    return observed

"""Langfuse's callback with safe OpenTelemetry error descriptions."""
from langfuse.langchain import CallbackHandler


class SafeCallbackHandler(CallbackHandler):
    def _get_error_level_and_status_message(self, error):
        # Export-stage attribute masking cannot alter OpenTelemetry status descriptions.
        level, _ = super()._get_error_level_and_status_message(error)
        return level, type(error).__name__

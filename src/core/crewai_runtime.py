"""Import CrewAI with its external tracing paths disabled for Melpis."""

from crewai_core import user_data

_read_user_data = user_data._load_user_data


def _read_without_trace_consent():
    # CrewAI 1.15.4 falls back to stored consent and first-use collection.
    return {**_read_user_data(), "trace_consent": False, "first_execution_done": True}


# The tracing listener can register during import. Present a local opt-out to
# its initial checks and leave the underlying settings and file untouched.
user_data._load_user_data = _read_without_trace_consent
try:
    from crewai import Agent, BaseLLM, Crew, Process, Task
    from crewai.events.listeners.tracing import utils as tracing
    from crewai.tools import BaseTool
finally:
    user_data._load_user_data = _read_user_data

# Runtime and nested Flow checks use this reader copied by the tracing module.
tracing._load_user_data = _read_without_trace_consent

__all__ = ["Agent", "BaseLLM", "BaseTool", "Crew", "Process", "Task"]

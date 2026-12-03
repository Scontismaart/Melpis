"""Initialize the Melpis application package before loading AI dependencies."""

import os

# The upstream exporter includes agent roles, which can identify an organization.
os.environ["CREWAI_DISABLE_TELEMETRY"] = "true"
os.environ["CREWAI_TRACING_ENABLED"] = "false"

"""Shared exception types for the assistant integrations."""


class AssistantError(Exception):
    """Base class for expected assistant errors."""


class ConfigError(AssistantError):
    """A required environment variable or setting is missing/invalid."""


class IntegrationError(AssistantError):
    """An external service (Slack, Splunk, GitHub) returned an error."""

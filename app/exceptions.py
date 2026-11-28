"""Expected failures. Callers should catch these types instead of Exception."""


class AppError(Exception):
    """Base error for failures this application can explain."""


class ConfigurationError(AppError):
    """Settings are missing or invalid."""


class WebhookAuthError(AppError):
    """Webhook signature or sender verification failed."""


class ExternalServiceError(AppError):
    """A WhatsApp, Anthropic, or Google Sheets request failed."""


class StateError(AppError):
    """Session or database state cannot be read or applied."""

class InputError(ValueError):
    """Local input cannot be analyzed."""


class MediaToolError(RuntimeError):
    """Required media tooling is unavailable or failed."""


class ProviderError(RuntimeError):
    """Provider call or generated evidence validation failed."""

"""Public exceptions for requests refused before runtime dispatch."""


class InputValidationError(ValueError):
    """Invalid local command input; no console command has been dispatched."""

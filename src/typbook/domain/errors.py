class TypbookError(Exception):
    """Base exception for typbook operations."""


class ScanOnlyPdfError(TypbookError):
    """The source has insufficient machine-readable text."""

    def __init__(self, message, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics


class StorageError(TypbookError):
    """The SQLite IR could not be read or updated."""


class RenderError(TypbookError):
    """The manuscript could not be rendered or its PDF failed preflight."""


class PrefixInvariantError(TypbookError):
    """A prefix snapshot violates the book or chapter boundary."""


class BatchAlignmentError(TypbookError):
    """A response does not contain one nonempty translation per requested ID."""

"""Custom exception types for source-specific error handling."""

from __future__ import annotations


class SourceError(Exception):
    """Base exception for all data source errors."""

    def __init__(self, source: str, message: str):
        self.source = source
        self.message = message
        super().__init__(f"{source}: {message}")


class SourceNetworkError(SourceError):
    """Connection, timeout, or transport failure."""


class SourceParseError(SourceError):
    """HTML, XML, or JSON parsing failure."""


class SourceBlockedError(SourceError):
    """Blocked by robots.txt, rate limiting, or IP ban."""


class SourceAuthError(SourceError):
    """Invalid or missing API credentials."""


class BulkError(Exception):
    """Base exception for bulk dataset ingest errors."""

    def __init__(self, dataset: str, message: str):
        self.dataset = dataset
        self.message = message
        super().__init__(f"{dataset}: {message}")


class BulkFetchError(BulkError):
    """Download, extraction, or link-discovery failure for a bulk dataset."""


class BulkSchemaError(BulkError):
    """A required column could not be matched in a bulk file.

    Raised instead of loading nulls: government files rename columns, and a
    silent partial load is worse than a failed sync.
    """


class WarehouseUnavailable(Exception):
    """There is no database to answer from: missing, empty, damaged, or locked.

    Its own type because it must never be mistaken for an answer. A lookup
    that finds nothing and a lookup that could not look produce the same empty
    fields, so whoever catches a failed lookup lets this one through.
    """

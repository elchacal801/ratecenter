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

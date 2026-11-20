"""phonenum-osint: Enrich US/CA phone numbers from open sources."""

from importlib.metadata import PackageNotFoundError, version

try:
    # One source of truth: the version the package was built with. A literal
    # here drifted a release behind pyproject and went out in the User-Agent.
    __version__ = version("phonenum-osint")
except PackageNotFoundError:  # running from a checkout that was never installed
    __version__ = "0+unknown"

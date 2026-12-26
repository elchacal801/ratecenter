"""ratecenter: offline telecom intelligence for US and Canadian phone numbers."""

from importlib.metadata import PackageNotFoundError, version

try:
    # One source of truth: the version the package was built with. A literal
    # here drifted a release behind pyproject and went out in the User-Agent.
    __version__ = version("ratecenter")
except PackageNotFoundError:  # running from a checkout that was never installed
    __version__ = "0+unknown"

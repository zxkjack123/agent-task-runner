"""agent-task-runner — PM-driven review-loop orchestrator for AI coding agents."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _version


def _package_version() -> str:
    """Installed distribution version, or a source-tree marker.

    Running ``python3 src/loop_kit/dispatch.py`` (PM #5503 acceptance) imports
    the package straight from ``src/`` without installation, where no
    distribution metadata exists. That must not turn the CLI into a traceback,
    so an uninstalled source tree reports ``0.0.0+source`` instead.
    """
    try:
        return _version("agent-task-runner")
    except PackageNotFoundError:
        return "0.0.0+source"


__version__ = _package_version()

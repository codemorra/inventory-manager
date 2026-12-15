"""Storage preparation before SQLite is opened, ported from ``storage.ts``."""

from collections.abc import Callable

from .paths import LocalPaths
from .relocation import complete_storage_relocation
from .restores import recover_restore
from .settings import Settings, initialize_settings


def prepare_storage(
    base: LocalPaths, on_failure: Callable[[Exception], None] | None = None, *, create: bool = True,
) -> LocalPaths:
    """Resolve the stored locations, finish interrupted restores and moves, and create missing directories.

    Args:
        base: The configured locations without stored directories.
        on_failure: Receives handled restore cleanup and relocation failures.
        create: Whether to create the managed directories.

    Returns:
        The active locations.

    Raises:
        DomainError: The settings document is unavailable.
        ValueError: Stored or configured locations overlap or are invalid.
        OSError: Recovery or directory creation fails.
    """
    initialize_settings(base.settings)
    settings = Settings(base.settings)
    before = base.located(settings.read_storage_state()["storage"])
    before.validate()
    # An interrupted restore of either backend is rolled back or completed first.
    recover_restore(before, on_failure)
    complete_storage_relocation(base, on_failure)
    paths = base.located(settings.read_storage_state()["storage"])
    paths.validate()
    if create:
        paths.create_directories()
    return paths

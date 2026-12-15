"""Account-scoped persistence of the inventory domain on the server schema (SQLite and PostgreSQL).

A second implementation of the ports in ``inventory_domain.ports``: the domain rules run unchanged;
every query and write is bound to one account.
"""

from .store import ServerStore, ServerTransaction

__all__ = ["ServerStore", "ServerTransaction"]

"""Inventory rules shared by every persistence adapter.

The package holds typed records, input validation, numbering, ordering and
revision rules. It never issues SQL or touches the file system: adapters
implement the ports in :mod:`inventory_domain.ports` and own transactions.
"""

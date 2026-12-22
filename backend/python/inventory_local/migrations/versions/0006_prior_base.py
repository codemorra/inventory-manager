"""The live base a remote deletion replaced while local changes were pending (``sync_base.prior_document``).

The Local client sends it as ``base`` override with every batch whose changes reference that object, so
the server merges them against the base the device really had (contract section 11.5): a row edited
offline in an inventory that another device deleted becomes a deletion case of the inventory. Additive;
existing rows keep ``NULL``.
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

STATEMENTS = ("ALTER TABLE sync_base ADD prior_document text",)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("The Local schema is never downgraded.")

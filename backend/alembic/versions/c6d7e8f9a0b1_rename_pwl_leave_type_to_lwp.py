"""rename the PWL leave type to LWP (Leave Without Pay)

Revision ID: c6d7e8f9a0b1
Revises: b5c6d7e8f9a0
Create Date: 2026-12-07 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'c6d7e8f9a0b1'
down_revision = 'b5c6d7e8f9a0'
branch_labels = None
depends_on = None


def _rename(old: str, new: str) -> None:
    conn = op.get_bind()
    taken = {r.company_id for r in conn.execute(
        sa.text("SELECT company_id FROM leave_types WHERE code = :c"), {"c": new}
    ).fetchall()}
    rows = conn.execute(
        sa.text("SELECT id, company_id FROM leave_types WHERE code = :c"), {"c": old}
    ).fetchall()
    renamed = 0
    for row in rows:
        if row.company_id in taken:  # company already has one — leave both alone
            print(f"Company {row.company_id} already has {new}, skipping")
            continue
        conn.execute(
            sa.text("UPDATE leave_types SET code = :new, name = 'Leave Without Pay' WHERE id = :id"),
            {"new": new, "id": row.id},
        )
        renamed += 1
    print(f"Renamed {renamed} {old} leave type(s) to {new}")


def upgrade() -> None:
    _rename('PWL', 'LWP')


def downgrade() -> None:
    _rename('LWP', 'PWL')

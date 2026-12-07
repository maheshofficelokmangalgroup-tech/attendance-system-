"""copy YRK Ventures holidays (1 Nov 2026 onwards) to the other companies

Revision ID: b5c6d7e8f9a0
Revises: a4b5c6d7e8f9
Create Date: 2026-12-02 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'b5c6d7e8f9a0'
down_revision = 'a4b5c6d7e8f9'
branch_labels = None
depends_on = None

FROM_DATE = '2026-11-01'


def upgrade() -> None:
    conn = op.get_bind()

    # Unpaid leave must exist wherever CL/SL does, otherwise the monthly cap
    # has nowhere to put the extra days.
    missing = conn.execute(sa.text("""
        SELECT DISTINCT c.company_id
        FROM leave_types c
        WHERE c.code IN ('CL', 'SL')
          AND NOT EXISTS (
              SELECT 1 FROM leave_types p WHERE p.company_id = c.company_id AND p.code IN ('PWL', 'LWP')
          )
    """)).fetchall()
    for row in missing:
        conn.execute(sa.text("""
            INSERT INTO leave_types
                (company_id, name, code, days_per_year, accrual_type, carry_forward,
                 max_carry_forward_days, is_paid, is_active)
            VALUES (:c, 'Leave Without Pay', 'PWL', 0, 'UPFRONT', 0, 0, 0, 1)
        """), {"c": row.company_id})
        print(f"Added PWL leave type to company {row.company_id}")

    # The YRK company that actually holds the calendar; a no-op on databases
    # without one (dev/fresh installs).
    source = conn.execute(sa.text("""
        SELECT c.id, c.name, COUNT(h.id) AS holiday_count
        FROM companies c
        JOIN holidays h ON h.company_id = c.id AND h.date >= :d
        WHERE UPPER(c.name) LIKE '%YRK%'
        GROUP BY c.id, c.name
        ORDER BY holiday_count DESC, c.id
    """), {"d": FROM_DATE}).fetchone()
    if not source:
        print("Holiday copy: no YRK company with holidays found, skipping")
        return
    source_id = source.id

    holidays = conn.execute(sa.text(
        "SELECT name, date, type FROM holidays WHERE company_id = :c AND date >= :d ORDER BY date"
    ), {"c": source_id, "d": FROM_DATE}).fetchall()
    targets = conn.execute(sa.text(
        "SELECT id, name FROM companies WHERE id != :c AND is_active = 1"
    ), {"c": source_id}).fetchall()
    print(f"Holiday copy: {len(holidays)} holiday(s) from {source.name}")

    for target in targets:
        added = 0
        for h in holidays:
            exists = conn.execute(sa.text(
                "SELECT id FROM holidays WHERE company_id = :c AND date = :d"
            ), {"c": target.id, "d": h.date}).fetchone()
            if exists:
                continue
            conn.execute(sa.text(
                "INSERT INTO holidays (company_id, name, date, type) VALUES (:c, :n, :d, :t)"
            ), {"c": target.id, "n": h.name, "d": h.date, "t": h.type})
            added += 1
        print(f"Holiday copy: added {added} holiday(s) to {target.name}")


def downgrade() -> None:
    # Not reversible — copied rows can't be told apart from manual entries.
    pass

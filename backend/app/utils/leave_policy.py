"""
Monthly paid-leave policy: each employee gets one paid day of CL *or* SL per
calendar month (shown as OL in the muster roll). Every further CL/SL day in
that month is Leave Without Pay (LWP), shown as A. Comp Off (COL) and other
leave types are outside this cap.
"""
from __future__ import annotations
from datetime import date
from typing import Dict, Iterable, Set, Tuple

from app.models.attendance import AttendanceStatusEnum

LWP_CODE = "LWP"
UNPAID_CODES = ("LWP", "PWL")  # PWL was the old code for LWP
MONTHLY_CAPPED_CODES = ("CL", "SL")
MONTHLY_PAID_LEAVE_LIMIT = 1.0
LEAVE_STATUSES = (AttendanceStatusEnum.ON_LEAVE, AttendanceStatusEnum.LWP)


def classify_leave_days(attendance_rows: Iterable, holiday_dates: Set[date]) -> Dict[date, Tuple[str, float, bool]]:
    """
    date -> (code, days, is_paid) for every approved leave day: code is the
    paid leave type (CL/SL/COL...) or LWP when unpaid. Sundays and
    holidays are never leave days. Rows must cover each month from its 1st,
    otherwise the month's one paid day can't be identified.

    Computed when reports are read, so leave approved before the cap existed
    is counted correctly without rewriting any stored record.
    """
    result: Dict[date, Tuple[str, float, bool]] = {}
    paid_used: Dict[Tuple[int, int], float] = {}

    for att in sorted(attendance_rows, key=lambda a: a.date):
        d = att.date
        if att.status not in LEAVE_STATUSES or d.weekday() == 6 or d in holiday_dates:
            continue

        leave = att.leave
        code = leave.leave_type.code if leave and leave.leave_type else None
        days = 1.0
        if leave and leave.from_date == leave.to_date and 0 < float(leave.total_days) < 1:
            days = float(leave.total_days)  # half-day leave

        if att.status == AttendanceStatusEnum.LWP or code in UNPAID_CODES:
            result[d] = (LWP_CODE, days, False)
        elif code is None or code in MONTHLY_CAPPED_CODES:
            key = (d.year, d.month)
            if paid_used.get(key, 0.0) + days <= MONTHLY_PAID_LEAVE_LIMIT:
                paid_used[key] = paid_used.get(key, 0.0) + days
                result[d] = (code or "OL", days, True)
            else:
                result[d] = (LWP_CODE, days, False)
        else:
            result[d] = (code, days, True)

    return result

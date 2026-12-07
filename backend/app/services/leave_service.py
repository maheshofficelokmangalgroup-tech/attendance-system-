"""
Leave Service — Balances, Accruals, Multi-Stage Approval Chain, LWP Fallback, Team Calendar.
"""
from __future__ import annotations
import math
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models.leave import (
    Leave, LeaveBalance, LeaveType, LeaveStatusEnum,
    LeaveApprovalStatusEnum, CompOff, AccrualTypeEnum, Holiday,
)
from app.models.attendance import Attendance, AttendanceStatusEnum
from app.models.notification import Notification
from app.repository.leave_repo import LeaveRepository
from app.repository.employee_repo import EmployeeRepository
from app.repository.company_repo import CompanyRepository
from app.repository.audit_repo import AuditRepository
from app.schemas.leave import (
    ApplyLeaveRequest, LeaveResponse, LeaveBalanceResponse,
    TeamCalendarLeaveItem, LeaveEmployeeSummary, LeaveTypeResponse,
    LeaveBalanceAdjustRequest,
)
from app.schemas.common import PaginatedResponse
from app.utils.leave_policy import MONTHLY_CAPPED_CODES, MONTHLY_PAID_LEAVE_LIMIT, UNPAID_CODES
from app.utils.timezone import today_ist


class LeaveService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = LeaveRepository(db)
        self.employee_repo = EmployeeRepository(db)
        self.company_repo = CompanyRepository(db)
        self.audit_repo = AuditRepository(db)

    # ------------------------------------------------------------------
    # Balances & Accruals
    # ------------------------------------------------------------------

    @staticmethod
    def _balance_period(leave_type: LeaveType, ref_date: date) -> int:
        """COL (Comp Off Leave) balances are scoped to the single month
        they're earned in — use within that month or they're forfeited.
        Every other leave type stays scoped to the whole year (month=0)."""
        return ref_date.month if leave_type.code == "COL" else 0

    def get_my_balances(self, employee_id: int, year: Optional[int] = None) -> List[LeaveBalanceResponse]:
        today = today_ist()
        if year is None:
            year = today.year

        employee = self.employee_repo.get(employee_id)
        if not employee:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

        # Auto-initialize balances for active leave types if not yet created
        # for this year (and, for COL, the current month specifically — only
        # meaningful when viewing the current year).
        leave_types = (
            self.db.query(LeaveType)
            .filter(LeaveType.company_id == employee.company_id, LeaveType.is_active == True)  # noqa
            .all()
        )
        current_month = today.month if year == today.year else 0
        for lt in leave_types:
            if lt.code == "COL" and year != today.year:
                continue
            month = current_month if lt.code == "COL" else 0
            self.repo.get_or_create_balance(employee_id, lt.id, year, float(lt.days_per_year), month=month)
        self.db.commit()

        balances = self.repo.get_balances(employee_id, year, current_month=current_month)
        results = []
        for b in balances:
            res = LeaveBalanceResponse.model_validate(b)
            if b.leave_type:
                res.leave_type_name = b.leave_type.name
                res.leave_type_code = b.leave_type.code
                res.is_paid = b.leave_type.is_paid
                res.max_consecutive_days = b.leave_type.max_consecutive_days
            results.append(res)
        return results

    def adjust_balance(
        self,
        employee_id: int,
        leave_type_id: int,
        payload: LeaveBalanceAdjustRequest,
        actor_user_id: int,
    ) -> LeaveBalanceResponse:
        """
        Admin/HR correction to a balance number only — no leave application
        record is created, changed, or touched, so nothing shows up in any
        leave request list. Used for one-off corrections (e.g. crediting a
        day back without reversing the approved leave that used it).
        """
        today = today_ist()
        year = payload.year or today.year
        lt = self.db.get(LeaveType, leave_type_id)
        if not lt or lt.company_id != self.employee_repo.get(employee_id).company_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid leave type")

        if payload.month is not None:
            month = payload.month
        elif lt.code == "COL":
            month = today.month
        else:
            month = 0
        bal = self.repo.get_or_create_balance(employee_id, leave_type_id, year, float(lt.days_per_year), month=month)
        before = {"used_days": float(bal.used_days), "balance_days": float(bal.balance_days)}

        bal.used_days = max(0.0, float(bal.used_days) - payload.delta_days)
        bal.balance_days = float(bal.total_days) - float(bal.used_days)

        self.audit_repo.log(
            user_id=actor_user_id,
            action="leave_balance_adjusted",
            entity_type="LeaveBalance",
            entity_id=bal.id,
            before_data=before,
            after_data={"used_days": float(bal.used_days), "balance_days": float(bal.balance_days), "delta_days": payload.delta_days, "reason": payload.reason},
        )

        self.db.commit()
        self.db.refresh(bal)
        res = LeaveBalanceResponse.model_validate(bal)
        res.leave_type_name = lt.name
        res.leave_type_code = lt.code
        res.is_paid = lt.is_paid
        res.max_consecutive_days = lt.max_consecutive_days
        return res

    # ------------------------------------------------------------------
    # Apply Leave
    # ------------------------------------------------------------------

    def apply_leave(self, employee_id: int, payload: ApplyLeaveRequest) -> LeaveResponse:
        if payload.to_date < payload.from_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="End date cannot be earlier than start date",
            )

        employee = self.employee_repo.get(employee_id)
        if not employee:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

        # Sundays inside the requested range are never charged as leave — the
        # employee wasn't going to work that day regardless. Uses the real
        # calendar (date.weekday() == 6) so it always matches the actual date,
        # not a hardcoded list.
        sundays_in_range = 0
        _d = payload.from_date
        while _d <= payload.to_date:
            if _d.weekday() == 6:
                sundays_in_range += 1
            _d += timedelta(days=1)

        effective_total_days = max(0.0, payload.total_days - sundays_in_range)
        holidays = self._holiday_dates(employee.company_id, payload.from_date, payload.to_date)
        working_dates = [
            payload.from_date + timedelta(days=i)
            for i in range((payload.to_date - payload.from_date).days + 1)
        ]
        working_dates = [d for d in working_dates if d.weekday() != 6 and d not in holidays]
        if effective_total_days <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This date range only covers Sunday(s) — there are no leave days to apply for.",
            )

        # 1. Overlap check
        overlap = self.repo.check_overlapping_leave(employee_id, payload.from_date, payload.to_date)
        if overlap:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"You already have a leave request ({overlap.from_date} to {overlap.to_date}) overlapping this date range.",
            )

        # 2. Leave type & balance check
        lt = self.db.get(LeaveType, payload.leave_type_id)
        if not lt or not lt.is_active:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid leave type")

        # Max-consecutive-days cap (e.g. CL/SL capped at 3 days per request) —
        # checked against the explicitly selected type, before any balance
        # fallback, so the employee gets a clear reason instead of a silent
        # redirect to Leave Without Pay for what's actually a span violation.
        if lt.max_consecutive_days is not None:
            day_span = (payload.to_date - payload.from_date).days + 1
            if day_span > lt.max_consecutive_days:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{lt.name} can only be requested for up to {lt.max_consecutive_days} consecutive day(s) at a time. You selected {day_span} day(s).",
                )

        # COL is earned and must be used within the same calendar month it's
        # earned in — a request spanning two months would straddle two
        # separate (and differently-funded) balance buckets.
        if lt.code == "COL" and (payload.from_date.year, payload.from_date.month) != (payload.to_date.year, payload.to_date.month):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{lt.name} must be applied for within a single month — it expires at the end of the month it's earned in.",
            )

        # Split the request into segments of (from, to, days, is_paid). Only
        # CL/SL are capped per month; other types stay a single segment.
        if lt.code in MONTHLY_CAPPED_CODES:
            if not working_dates:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="This date range only covers Sunday(s)/holiday(s) — there are no leave days to apply for.",
                )
            segments = self._split_by_monthly_cap(employee_id, employee.company_id, payload, working_dates)
        else:
            segments = [(payload.from_date, payload.to_date, effective_total_days, True)]
        over_cap_days = sum(seg[2] for seg in segments if not seg[3])

        year = payload.from_date.year
        month = self._balance_period(lt, payload.from_date)
        balance_entry = self.repo.get_or_create_balance(employee_id, lt.id, year, float(lt.days_per_year), month=month)

        # Check balance if leave type is paid & requires balance
        paid_days = sum(seg[2] for seg in segments if seg[3])
        used_lwp_fallback = False
        if lt.is_paid and paid_days > 0 and float(balance_entry.balance_days) < paid_days:
            used_lwp_fallback = True
            segments = [(payload.from_date, payload.to_date, sum(seg[2] for seg in segments), False)]

        # Fall back to LWP: days over the monthly cap, or beyond the balance,
        # are recorded against the unpaid leave type.
        pwl_type = None
        if any(not seg[3] for seg in segments):
            pwl_type = (
                self.db.query(LeaveType)
                .filter(LeaveType.company_id == employee.company_id, LeaveType.code.in_(UNPAID_CODES))
                .first()
            )
            if not pwl_type:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"These days exceed your paid {lt.name} allowance and no Leave Without Pay type is configured. Please contact HR.",
                )

        # Reserve balance immediately at apply time (not only on final
        # approval) — otherwise several simultaneous pending requests against
        # the same type would each see the full un-reserved balance and could
        # collectively be approved past the annual quota. The employee also
        # sees their remaining balance drop the moment they apply, before any
        # approval happens.
        leaves = []
        for seg_from, seg_to, seg_days, is_paid in segments:
            seg_type = lt if is_paid else pwl_type
            bal = (
                balance_entry if seg_type.id == lt.id
                else self.repo.get_or_create_balance(
                    employee_id, seg_type.id, seg_from.year, float(seg_type.days_per_year),
                    month=self._balance_period(seg_type, seg_from),
                )
            )
            bal.used_days = float(bal.used_days) + float(seg_days)
            bal.balance_days = max(0.0, float(bal.total_days) - float(bal.used_days))

            # 3. Create Leave record
            leave = Leave(
                employee_id=employee_id,
                leave_type_id=seg_type.id,
                from_date=seg_from,
                to_date=seg_to,
                total_days=seg_days,
                reason=payload.reason,
                status=LeaveStatusEnum.PENDING,
                applied_by=employee_id,
                first_approver_id=employee.manager_id,
                first_approval_status=LeaveApprovalStatusEnum.PENDING,
                final_approval_status=LeaveApprovalStatusEnum.PENDING,
            )
            self.repo.create(leave)
            self.db.flush()
            leaves.append((leave, seg_type))

            self.audit_repo.log(
                user_id=employee.user.id if employee.user else None,
                action="leave_applied",
                entity_type="Leave",
                entity_id=leave.id,
                after_data={"from_date": str(seg_from), "to_date": str(seg_to), "days": seg_days, "sundays_excluded": sundays_in_range},
            )

        policy_note = None
        if over_cap_days and not used_lwp_fallback:
            policy_note = (
                f"Only {MONTHLY_PAID_LEAVE_LIMIT:g} paid leave (CL or SL) is allowed per month: "
                f"{paid_days:g} day(s) recorded as {lt.code}, {over_cap_days:g} day(s) as LWP (unpaid)."
            )
        elif used_lwp_fallback:
            policy_note = f"Insufficient {lt.name} balance — recorded as LWP (unpaid)."

        # 4. Notify Manager if assigned
        if employee.manager and employee.manager.user:
            summary = ", ".join(
                f"{float(l.total_days):g} day(s) {t.name} ({l.from_date} to {l.to_date})" for l, t in leaves
            )
            self.db.add(Notification(
                user_id=employee.manager.user.id,
                employee_id=employee.manager.id,
                title="New Leave Request",
                body=f"{employee.full_name} applied for {summary}.",
                type="leave_applied",
                meta={"leave_id": leaves[0][0].id},
            ))

        self.db.commit()
        response = self._build_leave_response(leaves[0][0].id)
        response.policy_note = policy_note
        return response

    def _holiday_dates(self, company_id: int, from_date: date, to_date: date) -> set:
        rows = (
            self.db.query(Holiday.date)
            .filter(Holiday.company_id == company_id, Holiday.date >= from_date, Holiday.date <= to_date)
            .all()
        )
        return {r[0] for r in rows}

    def _capped_days_used(self, employee_id: int, company_id: int, year: int, month: int) -> float:
        """CL + SL days already applied for (pending or approved) in one month."""
        start = date(year, month, 1)
        end = date(year, month, monthrange(year, month)[1])
        leaves = (
            self.db.query(Leave)
            .join(LeaveType, Leave.leave_type_id == LeaveType.id)
            .filter(
                Leave.employee_id == employee_id,
                LeaveType.code.in_(MONTHLY_CAPPED_CODES),
                Leave.status.in_([LeaveStatusEnum.PENDING, LeaveStatusEnum.FIRST_APPROVED, LeaveStatusEnum.APPROVED]),
                Leave.from_date <= end,
                Leave.to_date >= start,
            )
            .all()
        )
        holidays = self._holiday_dates(company_id, start, end)
        used = 0.0
        for leave in leaves:
            if leave.from_date == leave.to_date:
                if leave.from_date not in holidays:
                    used += min(1.0, float(leave.total_days))
                continue
            d = max(leave.from_date, start)
            while d <= min(leave.to_date, end):
                if d.weekday() != 6 and d not in holidays:
                    used += 1.0
                d += timedelta(days=1)
        return used

    def _split_by_monthly_cap(self, employee_id: int, company_id: int, payload: ApplyLeaveRequest, working_dates: list) -> list:
        """Group the requested working days into consecutive paid / unpaid runs."""
        weights = [1.0] * len(working_dates)
        if len(working_dates) == 1:
            weights[0] = min(1.0, payload.total_days)
        elif abs((payload.to_date - payload.from_date).days + 1 - payload.total_days - 0.5) < 1e-9:
            weights[-1] = 0.5

        used = {}
        segments = []
        for d, weight in zip(working_dates, weights):
            key = (d.year, d.month)
            if key not in used:
                used[key] = self._capped_days_used(employee_id, company_id, *key)
            is_paid = used[key] + weight <= MONTHLY_PAID_LEAVE_LIMIT
            if is_paid:
                used[key] += weight
            if segments and segments[-1][3] == is_paid:
                seg_from, _, seg_days, _ = segments[-1]
                segments[-1] = (seg_from, d, seg_days + weight, is_paid)
            else:
                segments.append((d, d, weight, is_paid))

        # Keep the requested outer dates (they may begin/end on a Sunday or holiday).
        if len(segments) == 1:
            segments[0] = (payload.from_date, payload.to_date, segments[0][2], segments[0][3])
        return segments

    # ------------------------------------------------------------------
    # Approval Chain: Manager (First) → HR/Admin (Final)
    # ------------------------------------------------------------------

    def approve_first_level(
        self, leave_id: int, actor_user_id: int, actor_employee_id: Optional[int], remarks: Optional[str] = None
    ) -> LeaveResponse:
        leave = self.repo.get_locked(leave_id)
        if not leave:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Leave request not found")

        if leave.status != LeaveStatusEnum.PENDING:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Cannot approve leave in '{leave.status.value}' status")

        # first_approver_id is a FK to employees.id — nullable, since an
        # approving Admin/HR user doesn't necessarily have an employee profile.
        leave.first_approver_id = actor_employee_id
        leave.first_approval_status = LeaveApprovalStatusEnum.APPROVED
        leave.first_approval_at = datetime.now(timezone.utc)
        leave.status = LeaveStatusEnum.FIRST_APPROVED

        # Notify Employee
        if leave.employee and leave.employee.user:
            self.db.add(Notification(
                user_id=leave.employee.user.id,
                employee_id=leave.employee.id,
                title="Leave Recommendation Approved",
                body=f"Your manager has approved your leave request ({leave.from_date} to {leave.to_date}). Pending HR final approval.",
                type="leave_first_approved",
                meta={"leave_id": leave.id},
            ))

        self.audit_repo.log(
            user_id=actor_user_id,
            action="leave_first_approved",
            entity_type="Leave",
            entity_id=leave.id,
        )

        self.db.commit()
        return self._build_leave_response(leave.id)

    def approve_final_level(
        self, leave_id: int, actor_user_id: int, actor_employee_id: Optional[int], remarks: Optional[str] = None
    ) -> LeaveResponse:
        leave = self.repo.get_locked(leave_id)
        if not leave:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Leave request not found")

        # Strict two-stage chain: HR/Admin can only give final approval once the
        # manager has given first-level approval. The only exception is when the
        # employee has no manager assigned at all (first_approver_id is None),
        # in which case HR/Admin stands in for the missing first stage.
        skip_first_stage = leave.first_approver_id is None
        if leave.status == LeaveStatusEnum.FIRST_APPROVED:
            pass
        elif leave.status == LeaveStatusEnum.PENDING and skip_first_stage:
            pass
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot perform final approval on leave in '{leave.status.value}' status "
                       f"— manager first-level approval is required first",
            )

        # final_approver_id is a FK to employees.id — nullable, since an
        # approving Admin/HR user doesn't necessarily have an employee profile.
        leave.final_approver_id = actor_employee_id
        leave.final_approval_status = LeaveApprovalStatusEnum.APPROVED
        leave.final_approval_at = datetime.now(timezone.utc)
        leave.status = LeaveStatusEnum.APPROVED

        # Balance was already reserved at apply time — nothing to deduct here.

        # Create/Update Attendance records for dates in range -> status ON_LEAVE.
        # Sundays inside the range are skipped entirely (not charged, per
        # apply_leave()) — leave any existing row alone and don't create one,
        # so the day falls through to the normal Sunday reporting logic.
        holidays = self._holiday_dates(leave.employee.company_id, leave.from_date, leave.to_date)
        curr = leave.from_date
        while curr <= leave.to_date:
            if curr.weekday() == 6 or curr in holidays:
                curr += timedelta(days=1)
                continue
            att = (
                self.db.query(Attendance)
                .filter(Attendance.employee_id == leave.employee_id, Attendance.date == curr)
                .first()
            )
            leave_status_enum = AttendanceStatusEnum.ON_LEAVE if leave.leave_type.is_paid else AttendanceStatusEnum.LWP
            if att:
                att.status = leave_status_enum
                att.leave_id = leave.id
            else:
                att = Attendance(
                    employee_id=leave.employee_id,
                    date=curr,
                    status=leave_status_enum,
                    leave_id=leave.id,
                    remarks=f"On Leave ({leave.leave_type.code})",
                )
                self.db.add(att)
            curr += timedelta(days=1)

        # Notify Employee
        if leave.employee and leave.employee.user:
            self.db.add(Notification(
                user_id=leave.employee.user.id,
                employee_id=leave.employee.id,
                title="Leave Approved",
                body=f"Your leave request for {leave.from_date} to {leave.to_date} has been fully approved.",
                type="leave_approved",
                meta={"leave_id": leave.id},
            ))

        self.audit_repo.log(
            user_id=actor_user_id,
            action="leave_final_approved",
            entity_type="Leave",
            entity_id=leave.id,
        )

        self.db.commit()
        return self._build_leave_response(leave.id)

    def reject_leave(self, leave_id: int, actor_user_id: int, rejection_reason: str) -> LeaveResponse:
        leave = self.repo.get_locked(leave_id)
        if not leave:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Leave request not found")

        if leave.status not in (LeaveStatusEnum.PENDING, LeaveStatusEnum.FIRST_APPROVED):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot reject leave in '{leave.status.value}' status",
            )

        leave.status = LeaveStatusEnum.REJECTED
        leave.rejection_reason = rejection_reason

        # Balance was reserved at apply time — release it back.
        year = leave.from_date.year
        month = self._balance_period(leave.leave_type, leave.from_date)
        bal = self.repo.get_balance_for_type_locked(leave.employee_id, leave.leave_type_id, year, month)
        if bal:
            bal.used_days = max(0.0, float(bal.used_days) - float(leave.total_days))
            bal.balance_days = float(bal.total_days) - float(bal.used_days)

        # Notify Employee
        if leave.employee and leave.employee.user:
            self.db.add(Notification(
                user_id=leave.employee.user.id,
                employee_id=leave.employee.id,
                title="Leave Request Rejected",
                body=f"Your leave request ({leave.from_date} to {leave.to_date}) was rejected: {rejection_reason}",
                type="leave_rejected",
                meta={"leave_id": leave.id},
            ))

        self.audit_repo.log(
            user_id=actor_user_id,
            action="leave_rejected",
            entity_type="Leave",
            entity_id=leave.id,
            after_data={"reason": rejection_reason},
        )

        self.db.commit()
        return self._build_leave_response(leave.id)

    def cancel_leave(
        self,
        leave_id: int,
        employee_id: int,
        actor_user_id: Optional[int] = None,
        allow_any_employee: bool = False,
    ) -> LeaveResponse:
        """
        `allow_any_employee=True` is for Admin/HR reversing an employee's
        leave on their behalf (e.g. correcting an approval) — the normal
        employee self-service path still only ever cancels its own leave.
        """
        leave = self.repo.get_locked(leave_id)
        if not leave:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Leave request not found")

        if not allow_any_employee and leave.employee_id != employee_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only cancel your own leave requests")

        if leave.status in (LeaveStatusEnum.CANCELLED, LeaveStatusEnum.REJECTED):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Leave is already {leave.status.value}")

        was_approved = leave.status == LeaveStatusEnum.APPROVED

        # Balance was reserved at apply time regardless of stage — always
        # release it back on cancel.
        year = leave.from_date.year
        month = self._balance_period(leave.leave_type, leave.from_date)
        bal = self.repo.get_balance_for_type_locked(leave.employee_id, leave.leave_type_id, year, month)
        if bal:
            bal.used_days = max(0.0, float(bal.used_days) - float(leave.total_days))
            bal.balance_days = float(bal.total_days) - float(bal.used_days)

        # Attendance records only exist once approved — clear them too.
        if was_approved:
            self.db.query(Attendance).filter(Attendance.leave_id == leave.id).delete()

        leave.status = LeaveStatusEnum.CANCELLED

        if allow_any_employee and leave.employee and leave.employee.user:
            self.db.add(Notification(
                user_id=leave.employee.user.id,
                employee_id=leave.employee.id,
                title="Leave Request Cancelled",
                body=f"Your {'approved ' if was_approved else ''}leave request ({leave.from_date} to {leave.to_date}) was cancelled by admin/HR.",
                type="leave_cancelled",
                meta={"leave_id": leave.id},
            ))

        self.audit_repo.log(
            user_id=actor_user_id,
            action="leave_cancelled" if not allow_any_employee else "leave_cancelled_by_admin",
            entity_type="Leave",
            entity_id=leave.id,
        )

        self.db.commit()
        return self._build_leave_response(leave.id)

    def delete_leave(self, leave_id: int, actor_user_id: int) -> None:
        """
        Permanently removes a leave request — unlike cancel_leave, no status
        change is left behind and no notification is sent, so it leaves no
        trace in the employee's or admin's leave list. Used to purge
        erroneous/test leave requests rather than record them as cancelled.
        """
        leave = self.repo.get_locked(leave_id)
        if not leave:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Leave request not found")

        # Release any balance reserved at apply time, unless a prior
        # reject/cancel already released it.
        if leave.status not in (LeaveStatusEnum.CANCELLED, LeaveStatusEnum.REJECTED):
            year = leave.from_date.year
            month = self._balance_period(leave.leave_type, leave.from_date)
            bal = self.repo.get_balance_for_type_locked(leave.employee_id, leave.leave_type_id, year, month)
            if bal:
                bal.used_days = max(0.0, float(bal.used_days) - float(leave.total_days))
                bal.balance_days = float(bal.total_days) - float(bal.used_days)

        # Attendance records only exist once approved — clear them too.
        if leave.status == LeaveStatusEnum.APPROVED:
            self.db.query(Attendance).filter(Attendance.leave_id == leave.id).delete()

        self.audit_repo.log(
            user_id=actor_user_id,
            action="leave_deleted",
            entity_type="Leave",
            entity_id=leave.id,
            before_data={
                "status": leave.status.value,
                "from_date": str(leave.from_date),
                "to_date": str(leave.to_date),
                "total_days": float(leave.total_days),
            },
        )

        self.db.delete(leave)
        self.db.commit()

    # ------------------------------------------------------------------
    # Query & Calendar
    # ------------------------------------------------------------------

    def list_my(self, employee_id: int, page: int = 1, page_size: int = 20) -> PaginatedResponse[LeaveResponse]:
        employee = self.employee_repo.get(employee_id)
        company_id = employee.company_id if employee else 0
        return self.list_leaves(company_id=company_id, page=page, page_size=page_size, employee_id=employee_id)

    def list_leaves(
        self,
        company_id: int,
        page: int = 1,
        page_size: int = 20,
        employee_id: Optional[int] = None,
        department_id: Optional[int] = None,
        status_filter: Optional[LeaveStatusEnum] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        search: Optional[str] = None,
    ) -> PaginatedResponse[LeaveResponse]:
        skip = (page - 1) * page_size
        items, total = self.repo.list_paginated(
            company_id=company_id,
            skip=skip,
            limit=page_size,
            employee_id=employee_id,
            department_id=department_id,
            status=status_filter,
            from_date=from_date,
            to_date=to_date,
            search=search,
        )
        return PaginatedResponse(
            data=[self._build_leave_response(l.id) for l in items],
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    def get_approval_queue(self, user_employee_id: Optional[int], role_slug: str) -> List[LeaveResponse]:
        is_hr_or_admin = role_slug in ("admin", "hr")
        leaves = self.repo.list_approval_queue(user_employee_id, is_hr_or_admin=is_hr_or_admin)
        return [self._build_leave_response(l.id) for l in leaves]

    def get_team_calendar(self, company_id: int, from_date: date, to_date: date) -> List[TeamCalendarLeaveItem]:
        leaves = self.repo.get_team_calendar(company_id, from_date, to_date)
        result = []
        for l in leaves:
            result.append(
                TeamCalendarLeaveItem(
                    id=l.id,
                    employee_id=l.employee_id,
                    employee_name=l.employee.full_name if l.employee else f"Employee #{l.employee_id}",
                    department_name=l.employee.department.name if l.employee and l.employee.department else None,
                    leave_type_code=l.leave_type.code if l.leave_type else "LEAVE",
                    leave_type_name=l.leave_type.name if l.leave_type else "Leave",
                    from_date=l.from_date,
                    to_date=l.to_date,
                    total_days=float(l.total_days),
                    status=l.status.value,
                )
            )
        return result

    # ------------------------------------------------------------------
    # Internal helper
    # ------------------------------------------------------------------

    def _build_leave_response(self, leave_id: int) -> LeaveResponse:
        leave = self.repo.get_with_details(leave_id)
        if not leave:
            raise HTTPException(status_code=404, detail="Leave not found")

        resp = LeaveResponse.model_validate(leave)
        if leave.employee:
            resp.employee = LeaveEmployeeSummary(
                id=leave.employee.id,
                employee_code=leave.employee.employee_code,
                first_name=leave.employee.first_name,
                last_name=leave.employee.last_name,
                full_name=leave.employee.full_name,
                email=leave.employee.email,
                department_name=leave.employee.department.name if leave.employee.department else None,
            )
        if leave.leave_type:
            resp.leave_type = LeaveTypeResponse.model_validate(leave.leave_type)

        bal_month = self._balance_period(leave.leave_type, leave.from_date) if leave.leave_type else 0
        bal = self.repo.get_balance_for_type(leave.employee_id, leave.leave_type_id, leave.from_date.year, bal_month)
        if bal:
            resp.applicant_balance_days = float(bal.balance_days)
            resp.applicant_used_days = float(bal.used_days)

        resp.status = leave.status.value
        resp.first_approval_status = leave.first_approval_status.value
        resp.final_approval_status = leave.final_approval_status.value
        return resp

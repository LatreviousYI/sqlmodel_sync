"""Result object returned by sync_schema()."""

from __future__ import annotations

from dataclasses import dataclass, field

from .errors import SyncBlockedError
from .ops import Notice, Op, Plan, SkippedChange


@dataclass
class SyncResult:
    plan: Plan
    applied: list[Op] = field(default_factory=list)
    already_exists: list[Op] = field(default_factory=list)
    blocked: list[Op] = field(default_factory=list)
    skipped: list[SkippedChange] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    mode: str = "apply"
    dialect: str = ""
    duration_ms: float = 0.0
    lock_acquired: bool = True
    verification_plan: Plan | None = None
    history_recorded: bool = False

    @property
    def ok(self) -> bool:
        return not any(op.status == "failed" for op in self.plan.ops)

    @property
    def pending(self) -> list[Op]:
        return [op for op in self.plan.ops if op.status == "pending"]

    @property
    def needs_attention(self) -> bool:
        """True when apply/check would have something to do or report."""
        return bool(self.pending or self.blocked or self.skipped)

    @property
    def changed(self) -> bool:
        return bool(self.applied or self.already_exists)

    def summary(self) -> str:
        return (
            f"sqlmodel-sync[{self.mode}|{self.dialect}] "
            f"applied={len(self.applied)} already_exists={len(self.already_exists)} "
            f"blocked={len(self.blocked)} skipped={len(self.skipped)} "
            f"notices={len(self.notices)} pending={len(self.pending)} "
            f"({self.duration_ms:.1f} ms)"
        )

    def to_sql(self) -> str:
        lines: list[str] = []
        for op in self.plan.ops:
            for stmt in op.statements:
                lines.append(stmt.rstrip(";") + ";")
        return "\n".join(lines)

    def explain(self) -> str:
        return self.plan.explain(include_sql=True)

    def raise_for_blocked(self) -> None:
        if self.blocked:
            detail = "; ".join(f"{op.describe()}: {op.block_reason}" for op in self.blocked)
            raise SyncBlockedError(f"{len(self.blocked)} operation(s) blocked by prechecks: {detail}", result=self)

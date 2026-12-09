"""Structured outputs from the owner model. Runtime grants are evaluated separately."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
Reference = Annotated[str, StringConstraints(min_length=1, max_length=160)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FeedbackPolicy(Contract):
    report: Literal["all", "decisions"] = "all"
    calendar_read: bool = False
    adjust_plan: bool = False


class Fact(Contract):
    key: Reference
    text: Text
    status: Literal["proposed", "confirmed", "withdrawn", "delivered", "pending"]
    refs: list[Reference] = Field(min_length=1, max_length=4)
    responsible: Text | None = None
    next_step: Text | None = None


class CalendarLookup(Contract):
    kind: Literal["calendar"]
    start: AwareDatetime
    end: AwareDatetime


class FileLookup(Contract):
    kind: Literal["read_file"]
    path: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class MandateChange(Contract):
    kind: Literal["pause_mandate", "resume_mandate", "end_mandate", "guide"]
    text: Text | None = None


class GoalChange(Contract):
    kind: Literal["pause_goal", "resume_goal", "change_goal"]
    text: Text | None = None


class PlanChange(Contract):
    kind: Literal["pause_item", "resume_item", "prioritize_item", "change_item"]
    plan_id: Reference
    item_id: Reference
    text: Text | None = None


class TaskChange(Contract):
    kind: Literal["stop_task"]
    task_id: Reference


Action = Annotated[CalendarLookup | FileLookup | MandateChange | GoalChange | PlanChange | TaskChange,
                   Field(discriminator="kind")]


class Assessment(Contract):
    reason: Text
    facts: list[Fact] = Field(default_factory=list, max_length=8)
    actions: list[Action] = Field(default_factory=list, max_length=4)
    question: Text | None = None
    outcome: Literal["achieved", "partial", "not_achieved"] | None = None


class Report(Contract):
    id: str
    at: float
    text: str
    refs: list[str] = Field(default_factory=list)


class Operation(Contract):
    id: str
    action: Action
    state: Literal["awaiting_owner", "queued", "running", "done", "failed", "stale", "denied", "unknown"]
    before: str
    reason: str
    result: str | None = None
    observed: dict | None = None


class Command(Contract):
    kind: Literal["approve", "reject", "answer", "pin", "retry", "verify_done", "verify_not_done"]
    ref: Reference | None = None
    text: Text | None = None


class FeedbackView(Contract):
    policy: FeedbackPolicy
    facts: list[Fact]
    latest: Report | None
    question: Report | None
    final: Report | None
    outcome: Literal["achieved", "partial", "not_achieved"] | None
    highlights: list[Report]
    receipts: list[Report]
    operations: list[Operation]
    pending: bool
    failed: bool

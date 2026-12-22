"""The state the bounded loop carries from one step to the next.

One object holds everything a run is and everything it did: the question, the
plan, the evidence, the budget, the verdicts, the report, and the trace. Two
rules keep it from becoming a bag of fields:

* **Only the ``record_*`` methods change a state.** The invariants — steps never
  exceed the budget, evidence never repeats a chunk id, a terminal status is set
  once — hold in one place instead of at every call site that writes a field.
* **Nothing is stored twice.** A step records the chunk ids it returned, not the
  passage text; the trace records what happened, not a second copy of the state.
  Two places able to disagree about what a run saw is worse than one place that
  is merely incomplete.

Every mutation also appends its trace event, so a run cannot advance without
leaving a record. The trace carries no timestamps: a run over the free path is
deterministic, and two runs of the same question produce byte-identical traces —
which is what lets a test assert on one. Wall-clock timings belong to the
observability layer that arrives with the HTTP route.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from agentic_rag.agent.critic import Critique, Gap
from agentic_rag.agent.failures import ToolFailure, tool_failure
from agentic_rag.agent.synthesizer import Citation, Synthesis
from agentic_rag.notes import Note, note_from_passage, note_id
from agentic_rag.tools.lexicon import LexiconRequest, LexiconResult, LexiconTool
from agentic_rag.tools.retrieve import Passage, RetrieveRequest, RetrieveResult, RetrieveTool
from agentic_rag.tools.search_notes import SearchNotesRequest, SearchNotesResult, SearchNotesTool

DEFAULT_MAX_STEPS = 4
"""Retrieval steps one research run may take before it must answer or refuse."""

DEFAULT_SEARCH_NOTES_MAX_CALLS = 4
"""Default cap on local note-search tool calls per run."""

DEFAULT_LEXICON_MAX_CALLS = 2
"""Default cap on fixture lexicon lookups per run."""


class ResearchStatus(StrEnum):
    """Where a run is, and if it is over, how it ended.

    ``DEGRADED`` is the outcome of a run a tool failure ended: the run stopped
    early, reported whatever it had grounded before the failure, and says so
    rather than claiming one of the outcomes it would have reached on its own.
    It outranks the others because the failure is the proximate cause, and a run
    that reported ``budget_exhausted`` after a tool died would put a falsehood in
    the first field an operator reads.
    """

    RUNNING = "running"
    DONE = "done"
    REFUSED = "refused"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DEGRADED = "degraded"

    @property
    def is_terminal(self) -> bool:
        """Return whether this status means the loop has stopped."""
        return self is not ResearchStatus.RUNNING


TERMINAL_STATUSES: Final = frozenset(
    status for status in ResearchStatus if status is not ResearchStatus.RUNNING
)
"""The statuses a finished run may carry."""

StopReason = Literal[
    "evidence_sufficient",
    "no_evidence",
    "insufficient_evidence",
    "budget_spent",
    "tool_failed",
    "tool_budget_spent",
]
"""Why the loop stopped, from a closed set so a caller can branch on it."""

TraceEventName = Literal[
    "plan_created",
    "tool_call",
    "tool_result",
    "tool_error",
    "note_added",
    "critique",
    "synthesize",
    "stop",
]
"""The events a run may record.

A complete run emits them in the order listed, minus the ones its outcome did
not reach: ``tool_error`` replaces the ``tool_result`` of the call that failed,
and is the last thing the loop does before it synthesises and stops.
"""


type TraceListener = Callable[["TraceEvent"], None]
"""Called with each event as a run records it. See :meth:`ResearchState.subscribe`."""


class StepBudgetExceeded(RuntimeError):
    """A step was recorded after the budget was spent.

    An exception rather than a silently dropped step: a run that quietly stops
    recording still looks complete in the trace, and the missing work is only
    visible to whoever compares step counts afterwards.
    """


class ToolBudgetExceeded(RuntimeError):
    """A tool was called after its per-tool max_calls budget was spent.

    Distinct from the global step budget: a run can still have steps left while a
    single tool is exhausted. The loop must stop with a typed reason, never hang.
    """


class RunAlreadyFinished(RuntimeError):
    """A finished run was asked to record more work.

    A second terminal status would overwrite the first, and the trace would show
    a run that stopped twice for different reasons.
    """


def default_max_tool_calls(max_steps: int = DEFAULT_MAX_STEPS) -> dict[str, int]:
    """Return the default per-tool call caps for a run with ``max_steps``."""
    return {
        RetrieveTool.name: max_steps,
        SearchNotesTool.name: DEFAULT_SEARCH_NOTES_MAX_CALLS,
        LexiconTool.name: DEFAULT_LEXICON_MAX_CALLS,
    }


class TraceEvent(BaseModel):
    """One thing that happened, in the order it happened.

    ``payload`` is a plain mapping rather than a per-event model because the
    trace is read as JSON by people and by tests, and a union of seven models
    buys nothing at the point where it is serialised. What each event carries is
    documented on the ``record_*`` method that emits it.

    ``offset`` is the event's position in the run, counted from zero. It is what
    a streaming client resumes from and what a reader cites when pointing at one
    event out of thirty. It is deliberately an ordinal and **not** a timestamp: a
    free-path run is deterministic, so two runs of the same question under the
    same budget serialise byte for byte, and a wall clock would be the one field
    that made every trace differ from every other trace of the same run. Timings
    belong to the observability layer, which has a request id to bind them to.
    """

    model_config = ConfigDict(frozen=True)

    offset: int = Field(default=0, ge=0, description="Position of this event in the run.")
    event: TraceEventName = Field(description="What happened.")
    payload: dict[str, Any] = Field(default_factory=dict, description="Details of the event.")


class StepRecord(BaseModel):
    """One attempted tool call, in the order it happened.

    It carries chunk ids and not passage text. The text is in
    :attr:`ResearchState.evidence` exactly once, and a step that copied it would
    make two places able to disagree about what a step actually saw.

    An attempt that raised is a step like any other — it cost a call and a unit
    of budget — and is told apart by :attr:`failure` rather than by being absent.
    A run whose failed attempts left no record would show a budget that does not
    add up.
    """

    model_config = ConfigDict(frozen=True)

    tool: str = Field(description="Name of the tool that ran.")
    request: str = Field(description="Sub-question the step was given.")
    evidence_ids: tuple[str, ...] = Field(
        default=(),
        description="Chunk ids the step returned, including ones already known.",
    )
    failure: ToolFailure | None = Field(
        default=None,
        description="Why the call produced nothing, when it raised. None on a completed call.",
    )

    @property
    def found_evidence(self) -> bool:
        """Return whether the step returned any evidence at all."""
        return bool(self.evidence_ids)

    @property
    def failed(self) -> bool:
        """Return whether the call raised instead of producing a result."""
        return self.failure is not None


class ResearchState(BaseModel):
    """Question, plan, budget, evidence, verdicts, report and trace of one run.

    Evidence is deduplicated by chunk id, first occurrence kept: two sub-questions
    routinely retrieve the same passage, and counting it twice would make thin
    evidence read as corroborated. That order is also the citation order, so
    ``[1]`` is always the first thing the run found.
    """

    question: str = Field(min_length=1, description="The research question as it was asked.")
    max_steps: int = Field(
        default=DEFAULT_MAX_STEPS,
        ge=1,
        le=20,
        description="Hard cap on retrieval calls for this run.",
    )
    max_tool_calls: dict[str, int] = Field(
        default_factory=default_max_tool_calls,
        description="Per-tool call caps. Exhaustion is a typed stop, not a hang.",
    )
    tool_calls_used: dict[str, int] = Field(
        default_factory=dict,
        description="How many times each tool has been invoked this run.",
    )
    plan: list[str] = Field(
        default_factory=list,
        description="Sub-questions the planner produced, in order.",
    )
    steps: list[StepRecord] = Field(
        default_factory=list,
        description="Completed tool calls, oldest first.",
    )
    evidence: list[Passage] = Field(
        default_factory=list,
        description="Distinct passages gathered so far, in the order they were first seen.",
    )
    notes: list[Note] = Field(
        default_factory=list,
        description="What the run is relying on, in the order the claims were written.",
    )
    gaps: list[Gap] = Field(
        default_factory=list,
        description="What the most recent critique found missing. Empty once sufficient.",
    )
    status: ResearchStatus = Field(
        default=ResearchStatus.RUNNING,
        description="Where the run is, and if it is over, how it ended.",
    )
    stop_reason: StopReason | None = Field(
        default=None,
        description="Why the loop stopped. Set with the terminal status.",
    )
    report: str | None = Field(
        default=None,
        description="The composed report. None until the run finishes.",
    )
    citations: list[Citation] = Field(
        default_factory=list,
        description="One entry per marker in the report, in marker order.",
    )
    trace: list[TraceEvent] = Field(
        default_factory=list,
        description="Every recorded event, oldest first.",
    )

    _listener: TraceListener | None = PrivateAttr(default=None)
    """Optional observer of events as they are recorded. Never serialised."""

    @property
    def steps_taken(self) -> int:
        """Return how many tool calls have been recorded."""
        return len(self.steps)

    @property
    def budget_remaining(self) -> int:
        """Return how many tool calls are still allowed."""
        return max(self.max_steps - self.steps_taken, 0)

    @property
    def budget_spent(self) -> bool:
        """Return whether the run must now answer or refuse."""
        return self.budget_remaining == 0

    def remaining_tool_calls(self, tool: str) -> int:
        """Return how many more times ``tool`` may be called this run."""
        cap = self.max_tool_calls.get(tool)
        if cap is None:
            return 10**9
        used = self.tool_calls_used.get(tool, 0)
        return max(cap - used, 0)

    def tool_budget_spent(self, tool: str | None = None) -> bool:
        """Return whether a tool (or retrieve by default) has no remaining calls."""
        name = tool if tool is not None else RetrieveTool.name
        return self.remaining_tool_calls(name) == 0

    def consume_tool_budget(self, tool: str) -> None:
        """Spend one call against ``tool``'s per-tool budget.

        Raises:
            ToolBudgetExceeded: The tool's max_calls is already spent.
            RunAlreadyFinished: The run has already stopped.
        """
        self._require_running()
        if self.remaining_tool_calls(tool) <= 0:
            raise ToolBudgetExceeded(
                f"tool {tool!r} has spent its max_calls budget of "
                f"{self.max_tool_calls.get(tool, 0)}; the run must answer or refuse"
            )
        self.tool_calls_used[tool] = self.tool_calls_used.get(tool, 0) + 1

    @property
    def has_evidence(self) -> bool:
        """Return whether anything has been retrieved yet."""
        return bool(self.evidence)

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        """Return the chunk ids gathered so far, in first-seen order."""
        return tuple(passage.chunk_id for passage in self.evidence)

    @property
    def note_ids(self) -> tuple[str, ...]:
        """Return the ids of the notes written so far, oldest first."""
        return tuple(note.id for note in self.notes)

    @property
    def grounded_notes(self) -> tuple[Note, ...]:
        """Return the notes a retrieved chunk backs."""
        return tuple(note for note in self.notes if note.is_grounded)

    @property
    def cited_chunk_ids(self) -> frozenset[str]:
        """Return the chunk ids the note store already rests on."""
        return frozenset(note.citation for note in self.notes if note.citation is not None)

    @property
    def is_finished(self) -> bool:
        """Return whether a terminal status has been recorded."""
        return self.status.is_terminal

    @property
    def requested_sub_questions(self) -> tuple[str, ...]:
        """Return every sub-question already retrieved for, oldest first."""
        return tuple(step.request for step in self.steps if step.tool == RetrieveTool.name)

    @property
    def unanswered_sub_questions(self) -> tuple[str, ...]:
        """Return the sub-questions the corpus was asked and had nothing for.

        A step whose tool *failed* is not one of these. The critic turns these
        into a gap reading "no passage was retrieved for …", which asserts
        something about the corpus; a call that never completed supports no such
        claim. Those are in :attr:`failed_sub_questions`.
        """
        return tuple(
            step.request
            for step in self.steps
            if step.tool == RetrieveTool.name and not step.found_evidence and not step.failed
        )

    @property
    def failed_sub_questions(self) -> tuple[str, ...]:
        """Return the sub-questions whose tool call raised, oldest first."""
        return tuple(step.request for step in self.steps if step.failed)

    @property
    def has_tool_failure(self) -> bool:
        """Return whether any attempted step failed."""
        return any(step.failed for step in self.steps)

    @property
    def last_tool_failure(self) -> ToolFailure | None:
        """Return the most recent failure, or ``None`` if every step completed."""
        for step in reversed(self.steps):
            if step.failure is not None:
                return step.failure
        return None

    def subscribe(self, listener: TraceListener) -> None:
        """Call ``listener`` with every event recorded from now on.

        This is what makes a run watchable while it is still running: the stream
        route hands in a callback that puts each event on a queue. It is one
        listener rather than a list, because two observers of one run is not a
        thing this project has, and a list would invite an ordering question
        nobody has an answer for.

        A listener sees events, never the state. It cannot advance a run, and the
        run does not wait on what it does with them.

        Args:
            listener: Called with each event as it is appended.
        """
        self._listener = listener

    def _record(self, event: TraceEventName, payload: dict[str, Any]) -> TraceEvent:
        """Append one trace event, notify any listener, and return it."""
        entry = TraceEvent(offset=len(self.trace), event=event, payload=payload)
        self.trace.append(entry)
        if self._listener is not None:
            self._listener(entry)
        return entry

    def _require_running(self) -> None:
        """Raise if the run has already recorded a terminal status."""
        if self.is_finished:
            raise RunAlreadyFinished(
                f"run finished with status {self.status.value!r}; it records no further work"
            )

    def _require_step(self) -> None:
        """Raise if the run may not spend another step, for either reason.

        Every way of consuming a step goes through here, so "an attempted tool
        call costs one unit of budget" is a rule with one implementation rather
        than one per outcome.
        """
        self._require_running()
        if self.budget_spent:
            raise StepBudgetExceeded(
                f"budget of {self.max_steps} step(s) is spent; the run must answer or refuse"
            )

    def record_plan(self, sub_questions: Sequence[str]) -> None:
        """Adopt the plan for this run.

        Traces ``plan_created`` with ``sub_questions``.

        Args:
            sub_questions: Ordered sub-questions, at least one.

        Raises:
            RunAlreadyFinished: The run has already stopped.
            ValueError: The plan is empty, which would leave the loop nothing to
                do while still looking like a planned run.
        """
        self._require_running()
        if not sub_questions:
            raise ValueError("a plan needs at least one sub-question")
        self.plan = list(sub_questions)
        self._record("plan_created", {"sub_questions": list(self.plan)})

    def record_tool_call(self, tool: str, request: RetrieveRequest) -> None:
        """Note that a tool is about to run.

        Traces ``tool_call`` with ``tool``, ``question`` and ``top_k``. It is
        recorded before the call so a run that dies inside a tool still shows
        what it was doing. Consumes one unit of the tool's per-tool budget.

        Args:
            tool: Name of the tool being called.
            request: The request it is being called with.

        Raises:
            RunAlreadyFinished: The run has already stopped.
            ToolBudgetExceeded: The tool's max_calls is spent.
        """
        self.consume_tool_budget(tool)
        self._record(
            "tool_call",
            {
                "tool": tool,
                "question": request.question,
                "top_k": request.top_k,
                "calls_used": self.tool_calls_used.get(tool, 0),
                "max_calls": self.max_tool_calls.get(tool),
            },
        )

    def record_retrieval(self, request: RetrieveRequest, result: RetrieveResult) -> StepRecord:
        """Spend one step on a completed retrieval and absorb its evidence.

        Traces ``tool_result`` with the backend that served the call, every
        chunk id it returned, and the subset that was new. The difference
        between the two is what makes a step that re-retrieved known passages
        distinguishable from one that found nothing.

        Args:
            request: The sub-question that was retrieved for.
            result: What the retrieve tool returned, including an empty result.

        Returns:
            The record appended to :attr:`steps`.

        Raises:
            RunAlreadyFinished: The run has already stopped.
            StepBudgetExceeded: The budget was already spent.
        """
        self._require_step()

        known = set(self.evidence_ids)
        new_ids: list[str] = []
        for passage in result.passages:
            if passage.chunk_id not in known:
                self.evidence.append(passage)
                known.add(passage.chunk_id)
                new_ids.append(passage.chunk_id)

        record = StepRecord(
            tool=RetrieveTool.name,
            request=request.question,
            evidence_ids=tuple(passage.chunk_id for passage in result.passages),
        )
        self.steps.append(record)
        self._record(
            "tool_result",
            {
                "tool": record.tool,
                "backend": result.backend,
                "question": record.request,
                "evidence_ids": list(record.evidence_ids),
                "new_evidence_ids": new_ids,
            },
        )
        return record

    def record_tool_failure(self, tool: str, request: RetrieveRequest) -> StepRecord:
        """Spend one step on a tool call that raised instead of answering.

        Traces ``tool_error`` with the tool, the sub-question it was called with,
        the failure type and the same sentence the report will print. It costs a
        step because it cost a call: a failed attempt that were free would make
        ``max_steps`` a bound on successes rather than on work, and a run against
        a dead backend could attempt forever.

        Nothing about the exception is passed in — see
        :mod:`agentic_rag.agent.failures` for why the cause is deliberately not
        recorded here.

        Args:
            tool: Name of the tool whose call raised.
            request: The request it was called with.

        Returns:
            The failed step appended to :attr:`steps`.

        Raises:
            RunAlreadyFinished: The run has already stopped.
            StepBudgetExceeded: The budget was already spent.
        """
        self._require_step()

        failure = tool_failure(tool)
        record = StepRecord(tool=tool, request=request.question, failure=failure)
        self.steps.append(record)
        self._record(
            "tool_error",
            {
                "tool": failure.tool,
                "question": record.request,
                "error_type": failure.error_type,
                "detail": failure.detail,
            },
        )
        return record
    def record_note(
        self,
        *,
        claim: str,
        source: str,
        context: str | None = None,
        citation: str | None = None,
    ) -> Note | None:
        """Write one note into the store and return it.

        The store mints the id, so a caller cannot invent one that collides with a
        note already written or leave a hole in the sequence. Traces ``note_added``
        with the whole note: a claim that entered the run without a trace event is a
        claim nobody can date.

        A note is skipped, and nothing is traced, when it duplicates one already
        written — same citation and same claim. Duplicates would inflate every count
        the critic reads while adding nothing new to answer from.

        Args:
            claim: What is being relied on, already lifted from its source.
            source: Corpus-relative path the claim came from.
            context: Heading ancestry the claim sits under, when one is known.
            citation: Chunk id backing the claim, or ``None`` when nothing does.

        Returns:
            The note, or ``None`` when the claim was empty or already written.

        Raises:
            RunAlreadyFinished: The run has already stopped.
        """
        self._require_running()
        if not claim:
            return None
        if any(note.citation == citation and note.claim == claim for note in self.notes):
            return None

        note = Note(
            id=note_id(len(self.notes) + 1),
            claim=claim,
            source=source,
            context=context,
            citation=citation,
        )
        self.notes.append(note)
        self._record(
            "note_added",
            {
                "id": note.id,
                "claim": note.claim,
                "source": note.source,
                "context": note.context,
                "citation": note.citation,
                "grounded": note.is_grounded,
            },
        )
        return note

    def record_note_from_passage(self, passage: Passage) -> Note | None:
        """Write the note a retrieved passage supports, if it supports one.

        The claim is lifted verbatim by :func:`~agentic_rag.notes.claim_from_text`;
        nothing here rewrites what a backend returned.

        Args:
            passage: The retrieved chunk to take a claim from.

        Returns:
            The note, or ``None`` when the passage carried no claim or was already
            noted.

        Raises:
            RunAlreadyFinished: The run has already stopped.
        """
        candidate = note_from_passage(passage, position=len(self.notes) + 1)
        if candidate is None:
            return None
        return self.record_note(
            claim=candidate.claim,
            source=candidate.source,
            context=candidate.context,
            citation=candidate.citation,
        )

    def record_notes_search_call(self, request: SearchNotesRequest) -> None:
        """Record the critic-requested local search before it executes."""
        self.consume_tool_budget(SearchNotesTool.name)
        self._record(
            "tool_call",
            {
                "tool": SearchNotesTool.name,
                "question": request.question,
                "note_count": len(request.notes),
                "limit": request.limit,
                "calls_used": self.tool_calls_used.get(SearchNotesTool.name, 0),
                "max_calls": self.max_tool_calls.get(SearchNotesTool.name),
            },
        )

    def record_notes_search(
        self,
        request: SearchNotesRequest,
        result: SearchNotesResult,
    ) -> TraceEvent:
        """Record a completed local search without changing retrieval-step accounting."""
        self._require_running()
        return self._record(
            "tool_result",
            {
                "tool": SearchNotesTool.name,
                "backend": "in_process",
                "question": request.question,
                "note_ids": [note.id for note in result.matches],
                "evidence_ids": [
                    note.citation for note in result.matches if note.citation is not None
                ],
                "inspected": result.inspected,
            },
        )

    def record_lexicon_call(self, request: LexiconRequest) -> None:
        """Record a fixture lexicon lookup before it executes."""
        self.consume_tool_budget(LexiconTool.name)
        self._record(
            "tool_call",
            {
                "tool": LexiconTool.name,
                "term": request.term,
                "limit": request.limit,
                "calls_used": self.tool_calls_used.get(LexiconTool.name, 0),
                "max_calls": self.max_tool_calls.get(LexiconTool.name),
            },
        )

    def record_lexicon(
        self,
        request: LexiconRequest,
        result: LexiconResult,
    ) -> TraceEvent:
        """Record a completed lexicon lookup without changing retrieval steps."""
        self._require_running()
        return self._record(
            "tool_result",
            {
                "tool": LexiconTool.name,
                "backend": result.backend,
                "term": request.term,
                "entry_count": len(result.entries),
                "chunk_ids": [entry.chunk_id for entry in result.entries],
            },
        )

    def record_critique(self, verdict: Critique) -> None:
        """Adopt a critique's verdict and its named gaps.

        Traces ``critique`` with the whole arithmetic, so the stop decision is
        reproducible from the trace alone.

        Args:
            verdict: What the critic concluded about the evidence so far.

        Raises:
            RunAlreadyFinished: The run has already stopped.
        """
        self._require_running()
        self.gaps = list(verdict.gaps)
        self._record(
            "critique",
            {
                "note_count": verdict.note_count,
                "grounded_note_count": verdict.grounded_note_count,
                "relevant_note_count": verdict.relevant_note_count,
                "keyword_overlap": verdict.keyword_overlap,
                "score": verdict.score,
                "sufficient": verdict.sufficient,
                "gaps": [gap.detail for gap in verdict.gaps],
                "requested_tool": verdict.requested_tool,
            },
        )

    def record_synthesis(self, synthesis: Synthesis) -> None:
        """Adopt the composed report and its citations.

        Traces ``synthesize`` with the markers emitted and how many passages
        were available to cite.

        Args:
            synthesis: The report and the citations its markers resolve to.

        Raises:
            RunAlreadyFinished: The run has already stopped.
        """
        self._require_running()
        self.report = synthesis.report
        self.citations = list(synthesis.citations)
        self._record(
            "synthesize",
            {
                "citation_markers": [citation.marker for citation in synthesis.citations],
                "evidence_available": len(self.evidence),
            },
        )

    def finish(self, status: ResearchStatus, reason: StopReason) -> None:
        """Record how the run ended.

        Traces ``stop``, which is the last event of every run whatever the
        outcome. A run that refused is the one most worth reading later, so the
        trace is not conditional on success.

        Args:
            status: The terminal status.
            reason: Why the loop stopped.

        Raises:
            RunAlreadyFinished: A terminal status was already recorded.
            ValueError: ``status`` is not terminal.
        """
        self._require_running()
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"{status.value!r} is not a terminal status")
        self.status = status
        self.stop_reason = reason
        self._record(
            "stop",
            {
                "status": status.value,
                "reason": reason,
                "steps_used": self.steps_taken,
                "max_steps": self.max_steps,
            },
        )

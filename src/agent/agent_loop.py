import json
import time
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional, Protocol

from src.perception.screen_context import get_screen_context
from src.safety.approval import ApprovalProvider, AutoApproveProvider
from src.tools.controller import execute_action
from src.verification.action_request import ActionRequest, ExpectedOutcome


class TaskStatus(str, Enum):
    """Lifecycle states of an agent task."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass
class PlanStep:
    """Single planned step inside an execution batch."""

    step_id: str
    description: str
    request: ActionRequest
    status: str = "pending"
    result: Optional[dict[str, Any]] = None

    def __post_init__(self):
        if not isinstance(self.step_id, str) or not self.step_id.strip():
            raise ValueError("step_id must be a non-empty string.")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("description must be a non-empty string.")
        if not isinstance(self.request, ActionRequest):
            raise TypeError("request must be an ActionRequest.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "description": self.description,
            "action": self.request.action,
            "status": self.status,
            "result": self.result,
        }


@dataclass
class PlannerDecision:
    """Output returned by a planner for the next batch or completion."""

    done: bool = False
    steps: list[PlanStep] = field(default_factory=list)
    reason: str = ""
    done_after_batch: bool = False

    def __post_init__(self):
        if not isinstance(self.done, bool):
            raise TypeError("done must be a boolean.")
        if not isinstance(self.steps, list):
            raise TypeError("steps must be a list of PlanStep objects.")
        for step in self.steps:
            if not isinstance(step, PlanStep):
                raise TypeError("All steps must be PlanStep objects.")
        if not isinstance(self.reason, str):
            raise TypeError("reason must be a string.")
        if not isinstance(self.done_after_batch, bool):
            raise TypeError("done_after_batch must be a boolean.")


@dataclass
class TaskState:
    """Mutable orchestration state maintained across the agent loop."""

    goal: str
    status: TaskStatus = TaskStatus.PENDING
    step_count: int = 0
    batch_number: int = 0
    replan_count: int = 0
    consecutive_failures: int = 0
    current_batch: list[PlanStep] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    last_context_summary: dict[str, Any] = field(default_factory=dict)
    stop_reason: str = ""
    parse_seconds: float = 0.0
    elapsed_seconds: float = 0.0
    total_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "status": self.status.value,
            "step_count": self.step_count,
            "batch_number": self.batch_number,
            "replan_count": self.replan_count,
            "consecutive_failures": self.consecutive_failures,
            "current_batch": [step.to_dict() for step in self.current_batch],
            "history": self.history,
            "last_context_summary": self.last_context_summary,
            "stop_reason": self.stop_reason,
            "parse_seconds": self.parse_seconds,
            "elapsed_seconds": self.elapsed_seconds,
            "total_seconds": self.total_seconds,
        }


class Planner(Protocol):
    """Modular planner interface that produces bounded action batches."""

    def plan_next_batch(
        self,
        task_state: TaskState,
        screen_context: dict[str, Any],
        batch_size: int = 3,
    ) -> PlannerDecision:
        """Return the next batch of PlanSteps or mark the task complete."""
        ...


def create_task_state(goal: str) -> TaskState:
    """Accept a user goal and initialize a fresh TaskState."""
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("User goal must be a non-empty string.")

    return TaskState(goal=goal.strip(), status=TaskStatus.RUNNING)


def _summarize_context(screen_context: dict[str, Any]) -> dict[str, Any]:
    """Extract lightweight metadata from a screen context snapshot."""
    return {
        "active_window": screen_context.get("active_window"),
        "ui_element_count": len(screen_context.get("ui_elements", [])),
        "ocr_line_count": len(screen_context.get("ocr_lines", [])),
    }


def observe_screen(
    observer: Callable[[], dict[str, Any]] = get_screen_context,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Capture the latest desktop context via the perception subsystem."""
    try:
        context = observer()
    except Exception as error:
        return None, f"Perception failed: {error}"

    if not isinstance(context, dict):
        return None, "Perception returned an invalid screen context."

    return context, None


def request_next_batch(
    planner: Planner,
    task_state: TaskState,
    screen_context: dict[str, Any],
    batch_size: int = 3,
) -> tuple[Optional[PlannerDecision], Optional[str]]:
    """Request the next batch of planned steps from the planner."""
    try:
        decision = planner.plan_next_batch(
            task_state,
            screen_context,
            batch_size=batch_size,
        )
    except Exception as error:
        return None, f"Planner failed: {error}"

    if not isinstance(decision, PlannerDecision):
        return None, "Planner returned an invalid PlannerDecision."

    bounded_steps = decision.steps[:batch_size]
    return (
        PlannerDecision(
            done=decision.done,
            steps=bounded_steps,
            reason=decision.reason,
            done_after_batch=decision.done_after_batch,
        ),
        None,
    )


def execute_plan_step(
    step: PlanStep,
    executor: Callable[..., dict[str, Any]] = execute_action,
    approval_provider: Optional[ApprovalProvider] = None,
) -> dict[str, Any]:
    """Dispatch a single PlanStep through the controller and store its report."""
    report = executor(step.request, approval_provider=approval_provider)
    step.result = report

    execution_status = report.get("execution", {}).get("status", "unknown")
    verification_status = report.get("verification", {}).get("status", "unknown")

    if execution_status == "succeeded" and verification_status in (
        "verified",
        "screen_changed",
        "not_requested",
    ):
        step.status = "succeeded"
    elif execution_status == "blocked":
        step.status = "blocked"
    elif execution_status == "not_executed":
        step.status = "denied"
    else:
        step.status = "failed"

    return report


def evaluate_step_outcome(report: dict[str, Any]) -> tuple[str, str]:
    """
    Decide whether the orchestrator should continue the batch, re-plan, or stop.

    Returns:
        (directive, reason) where directive is one of:
        "continue", "replan", "stop", "fail".
    """
    if not isinstance(report, dict):
        return "fail", "Controller returned an invalid execution report."

    execution = report.get("execution", {})
    verification = report.get("verification", {})

    exec_status = execution.get("status")
    exec_reason = execution.get("reason", "")

    if exec_status == "blocked":
        return "fail", exec_reason or "Action was blocked by the safety policy."

    if exec_status == "not_executed":
        return "stop", exec_reason or "Action was denied by user approval."

    if exec_status != "succeeded":
        return "replan", exec_reason or f"Execution did not succeed ({exec_status})."

    ver_status = verification.get("status")
    ver_reason = verification.get("reason", "")

    if ver_status in ("verified", "screen_changed", "not_requested"):
        return "continue", ""

    if ver_status in ("failed", "uncertain", "no_detectable_change"):
        return "replan", ver_reason or f"Verification status was {ver_status}."

    return "replan", ver_reason or f"Unexpected verification status: {ver_status}."


def _validate_loop_limits(
    batch_size: int,
    max_steps: int,
    max_replans: int,
    max_consecutive_failures: int,
) -> None:
    """Validate loop guardrail thresholds."""
    limits = {
        "batch_size": batch_size,
        "max_steps": max_steps,
        "max_replans": max_replans,
        "max_consecutive_failures": max_consecutive_failures,
    }
    for name, value in limits.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be a positive integer.")


def _step_signature(step: PlanStep) -> str:
    """Build a snapshot-independent step signature to detect stuck loops."""
    target_meta = {
        k: v
        for k, v in (step.request.target or {}).items()
        if k not in ("element_id", "bounds")
    }
    params_meta = step.request.parameters or {}
    return (
        f"{step.request.action}|"
        f"{json.dumps(target_meta, sort_keys=True, default=str)}|"
        f"{json.dumps(params_meta, sort_keys=True, default=str)}"
    )


def _record_step_history(
    task_state: TaskState,
    step: PlanStep,
    report: dict[str, Any],
    duration_seconds: float = 0.0,
) -> None:
    """Append a structured execution record to TaskState.history."""
    task_state.history.append(
        {
            "batch_number": task_state.batch_number,
            "step_id": step.step_id,
            "description": step.description,
            "action": step.request.action,
            "target": step.request.target,
            "step_status": step.status,
            "duration_seconds": duration_seconds,
            "execution": report.get("execution"),
            "verification": report.get("verification"),
        }
    )


def _print_step_trace(
    batch_number: int,
    step: PlanStep,
    report: dict[str, Any],
    duration_seconds: float,
) -> None:
    exec_info = report.get("execution") or {}
    ver_info = report.get("verification") or {}
    action_info = report.get("action") or {}
    coords = action_info.get("coordinates")
    coord_str = f" @({coords['x']},{coords['y']})" if isinstance(coords, dict) else ""
    print(
        f"[Batch {batch_number}] {step.request.action}{coord_str} | "
        f"{step.description} -> {step.status} ({duration_seconds:.3f}s) | "
        f"exec={exec_info.get('status')} ver={ver_info.get('status')}"
        + (f" ({exec_info.get('reason')})" if exec_info.get("reason") else "")
    )


def run_agent_loop(
    goal: str,
    planner: Planner,
    *,
    batch_size: int = 5,
    max_steps: int = 20,
    max_replans: int = 5,
    max_consecutive_failures: int = 3,
    max_repeated_steps: int = 3,
    observer: Callable[[], dict[str, Any]] = get_screen_context,
    executor: Callable[..., dict[str, Any]] = execute_action,
    approval_provider: Optional[ApprovalProvider] = None,
    require_confirmation: bool = False,
    verbose: bool = False,
) -> TaskState:
    """
    Run Aura's Observe -> Plan (in batches) -> Execute -> Verify -> Repeat loop
    until the goal is completed or a safety/failure boundary stops execution.
    """
    _validate_loop_limits(
        batch_size,
        max_steps,
        max_replans,
        max_consecutive_failures,
    )
    if not isinstance(require_confirmation, bool):
        raise TypeError("require_confirmation must be a boolean.")
    if isinstance(max_repeated_steps, bool) or not isinstance(max_repeated_steps, int) or max_repeated_steps < 2:
        raise ValueError("max_repeated_steps must be an integer >= 2.")

    active_approval_provider = approval_provider
    if active_approval_provider is None and not require_confirmation:
        active_approval_provider = AutoApproveProvider()

    state = create_task_state(goal)
    repeat_counts: Counter[str] = Counter()
    loop_start = time.perf_counter()

    try:
        while state.step_count < max_steps:
            # 1. Observe latest desktop context
            context, obs_error = observe_screen(observer=observer)
            if obs_error is not None or context is None:
                state.status = TaskStatus.FAILED
                state.stop_reason = obs_error or "Unable to observe screen."
                return state

            state.last_context_summary = _summarize_context(context)

            # 2. Plan next batch (or detect goal completion)
            decision, plan_error = request_next_batch(
                planner,
                state,
                context,
                batch_size=batch_size,
            )
            if plan_error is not None or decision is None:
                state.status = TaskStatus.FAILED
                state.stop_reason = plan_error or "Planning failed."
                return state

            if decision.done:
                state.current_batch = []
                state.status = TaskStatus.COMPLETED
                state.stop_reason = decision.reason or "User goal completed."
                return state

            if not decision.steps:
                state.current_batch = []
                state.status = TaskStatus.STOPPED
                state.stop_reason = decision.reason or "Planner returned no further steps."
                return state

            state.batch_number += 1
            state.current_batch = decision.steps

            # 3. Execute & 4. Verify each step in the batch
            needs_replan = False
            for step in state.current_batch:
                if state.step_count >= max_steps:
                    state.status = TaskStatus.STOPPED
                    state.stop_reason = f"Reached max_steps limit ({max_steps})."
                    return state

                sig = _step_signature(step)
                repeat_counts[sig] += 1
                if repeat_counts[sig] >= max_repeated_steps:
                    state.status = TaskStatus.STOPPED
                    state.stop_reason = (
                        f"Stopped after repeating identical action '{step.request.action}' "
                        f"{repeat_counts[sig]} times without progress."
                    )
                    return state

                step_start = time.perf_counter()
                report = execute_plan_step(
                    step,
                    executor=executor,
                    approval_provider=active_approval_provider,
                )
                step_duration = round(time.perf_counter() - step_start, 3)
                state.step_count += 1
                _record_step_history(
                    state,
                    step,
                    report,
                    duration_seconds=step_duration,
                )
                if verbose:
                    _print_step_trace(
                        state.batch_number,
                        step,
                        report,
                        step_duration,
                    )

                directive, reason = evaluate_step_outcome(report)

                if directive == "continue":
                    state.consecutive_failures = 0
                    continue

                if directive == "fail":
                    state.status = TaskStatus.FAILED
                    state.stop_reason = reason
                    return state

                if directive == "stop":
                    state.status = TaskStatus.STOPPED
                    state.stop_reason = reason
                    return state

                # 5. Re-plan on failure or uncertain/unverified outcome
                state.consecutive_failures += 1
                if state.consecutive_failures >= max_consecutive_failures:
                    state.status = TaskStatus.FAILED
                    state.stop_reason = (
                        f"Stopped after {state.consecutive_failures} consecutive "
                        f"step failures: {reason}"
                    )
                    return state

                state.replan_count += 1
                if state.replan_count > max_replans:
                    state.status = TaskStatus.STOPPED
                    state.stop_reason = (
                        f"Exceeded max_replans limit ({max_replans}): {reason}"
                    )
                    return state

                needs_replan = True
                break

            # 6. Repeat: either re-plan immediately, finish if batch completed goal, or re-observe
            if needs_replan:
                continue
            if decision.done_after_batch:
                state.current_batch = []
                state.status = TaskStatus.COMPLETED
                state.stop_reason = decision.reason or "User goal completed."
                return state

        state.status = TaskStatus.STOPPED
        state.stop_reason = f"Reached max_steps limit ({max_steps})."
        return state
    finally:
        state.elapsed_seconds = round(time.perf_counter() - loop_start, 3)
        state.total_seconds = state.elapsed_seconds


def run_task(
    user_goal: str,
    *,
    llm_client: Optional[Any] = None,
    batch_size: int = 5,
    max_steps: int = 20,
    max_replans: int = 5,
    max_consecutive_failures: int = 3,
    observer: Callable[[], dict[str, Any]] = get_screen_context,
    executor: Callable[..., dict[str, Any]] = execute_action,
    approval_provider: Optional[ApprovalProvider] = None,
    require_confirmation: bool = False,
    planning_mode: str = "ui",
    verbose: bool = False,
) -> TaskState:
    """
    Execute a natural-language task via either:
    - planning_mode="ui" (default): Stage 1-6 closed-loop foreground UIA + LLM reasoning
    - planning_mode="batch": upfront LLM task parsing + heuristic batch planning
    """
    from src.planner.batch_planner import BatchPlanner
    from src.planner.groq_client import GroqLLMClient
    from src.planner.task_parser import parse_task
    from src.planner.ui_planner import UIPlanner

    if planning_mode not in ("ui", "batch"):
        raise ValueError("planning_mode must be 'ui' or 'batch'.")

    task_start = time.perf_counter()
    client = llm_client if llm_client is not None else GroqLLMClient()

    if planning_mode == "ui":
        parse_duration = 0.0
        goal_text = user_goal.strip() if isinstance(user_goal, str) else ""
        if not goal_text:
            raise ValueError("User goal must be a non-empty string.")
        planner: Planner = UIPlanner(client)
    else:
        parse_start = time.perf_counter()
        parsed_task = parse_task(user_goal, client)
        parse_duration = round(time.perf_counter() - parse_start, 3)
        goal_text = parsed_task.goal
        planner = BatchPlanner(parsed_task)

    state = run_agent_loop(
        goal_text,
        planner,
        batch_size=batch_size,
        max_steps=max_steps,
        max_replans=max_replans,
        max_consecutive_failures=max_consecutive_failures,
        observer=observer,
        executor=executor,
        approval_provider=approval_provider,
        require_confirmation=require_confirmation,
        verbose=verbose,
    )
    state.parse_seconds = parse_duration
    state.total_seconds = round(time.perf_counter() - task_start, 3)
    return state




if __name__ == "__main__":
    import sys
    from src.agent.agent_loop import run_task as _run_task

    user_goal = (
        " ".join(sys.argv[1:]).strip()
        if len(sys.argv) > 1
        else "Open Brave and in a new tab open youtube and search for Aura"
    )

    final_state = _run_task(user_goal, verbose=True)

    print("Goal:", final_state.goal)
    print("Status:", final_state.status.value)
    print("Stop reason:", final_state.stop_reason)
    print("Batches executed:", final_state.batch_number)
    print("Total steps:", final_state.step_count)
    print(
        f"Total time: {final_state.total_seconds:.3f}s "
        f"(parse: {final_state.parse_seconds:.3f}s, "
        f"execution: {final_state.elapsed_seconds:.3f}s)"
    )
    for item in final_state.history:
        print(
            f"  [Batch {item['batch_number']}] {item['step_id']}: "
            f"{item['description']} -> {item['step_status']} "
            f"({item.get('duration_seconds', 0.0):.3f}s)"
        )

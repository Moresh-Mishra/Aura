from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional, Protocol

from src.perception.screen_context import get_screen_context
from src.safety.approval import ApprovalProvider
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


def _record_step_history(
    task_state: TaskState,
    step: PlanStep,
    report: dict[str, Any],
) -> None:
    """Append a structured execution record to TaskState.history."""
    task_state.history.append(
        {
            "batch_number": task_state.batch_number,
            "step_id": step.step_id,
            "description": step.description,
            "action": step.request.action,
            "step_status": step.status,
            "execution": report.get("execution"),
            "verification": report.get("verification"),
        }
    )


def run_agent_loop(
    goal: str,
    planner: Planner,
    *,
    batch_size: int = 3,
    max_steps: int = 20,
    max_replans: int = 5,
    max_consecutive_failures: int = 3,
    observer: Callable[[], dict[str, Any]] = get_screen_context,
    executor: Callable[..., dict[str, Any]] = execute_action,
    approval_provider: Optional[ApprovalProvider] = None,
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

    state = create_task_state(goal)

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

            report = execute_plan_step(
                step,
                executor=executor,
                approval_provider=approval_provider,
            )
            state.step_count += 1
            _record_step_history(state, step, report)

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

        # 6. Repeat: either re-plan immediately or observe and plan the next batch
        if needs_replan:
            continue

    state.status = TaskStatus.STOPPED
    state.stop_reason = f"Reached max_steps limit ({max_steps})."
    return state


class _DemoGitHubSearchPlanner:
    """Example batch planner illustrating 3-step Batch 1 + 2-step Batch 2 execution."""

    _SEARCH_LABELS = (
        "Type / to search",
        "Search or jump to",
        "Search GitHub",
    )

    def _build_batch_1(self) -> list[PlanStep]:
        return [
            PlanStep(
                step_id="step_1",
                description="Open Brave",
                request=ActionRequest(
                    action="open_application",
                    parameters={"application": "brave", "settle_seconds": 1.5},
                    expected_outcome=ExpectedOutcome(kind="screen_changed"),
                ),
            ),
            PlanStep(
                step_id="step_2",
                description="Focus address bar",
                request=ActionRequest(
                    action="hotkey",
                    parameters={"keys": ["ctrl", "l"], "settle_seconds": 0.3},
                ),
            ),
            PlanStep(
                step_id="step_3",
                description="Navigate to GitHub",
                request=ActionRequest(
                    action="type_text",
                    parameters={
                        "text": "https://github.com",
                        "press_enter": True,
                        "settle_seconds": 4.0,
                    },
                    expected_outcome=ExpectedOutcome(kind="screen_changed"),
                ),
            ),
        ]

    def _find_github_search_target(
        self,
        screen_context: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Look for GitHub's search control in UIA elements or OCR."""
        ui_elements = screen_context.get("ui_elements", [])
        for label in self._SEARCH_LABELS:
            matches = [
                elem
                for elem in ui_elements
                if isinstance(elem, dict)
                and isinstance(elem.get("text"), str)
                and label.casefold() in elem["text"].casefold()
                and elem.get("attributes", {}).get("scope") != "taskbar"
            ]
            if len(matches) == 1:
                return {
                    "text": matches[0]["text"],
                    "element_type": matches[0].get("element_type"),
                }
        return None

    def _build_locate_search_step(
        self,
        task_state: TaskState,
        screen_context: dict[str, Any],
    ) -> PlanStep:
        """Click GitHub's search control if visible, or re-plan with '/' shortcut."""
        previous_click_failed = any(
            entry["step_id"] == "step_4" and entry["step_status"] != "succeeded"
            for entry in task_state.history
        )
        if not previous_click_failed:
            target = self._find_github_search_target(screen_context)
            if target is not None:
                return PlanStep(
                    step_id="step_4",
                    description="Locate search field",
                    request=ActionRequest(
                        action="click",
                        target=target,
                        parameters={"settle_seconds": 0.6},
                    ),
                )

        return PlanStep(
            step_id="step_4",
            description="Locate search field via '/' shortcut",
            request=ActionRequest(
                action="press_key",
                parameters={"key": "/", "settle_seconds": 0.8},
            ),
        )

    def _build_search_step(self) -> PlanStep:
        return PlanStep(
            step_id="step_5",
            description="Search for Aura",
            request=ActionRequest(
                action="type_text",
                parameters={
                    "text": "Aura",
                    "press_enter": True,
                    "settle_seconds": 3.5,
                },
                expected_outcome=ExpectedOutcome(
                    kind="text_present",
                    expected_value="Aura",
                ),
            ),
        )

    def plan_next_batch(
        self,
        task_state: TaskState,
        screen_context: dict[str, Any],
        batch_size: int = 3,
    ) -> PlannerDecision:
        completed_ids = {
            entry["step_id"]
            for entry in task_state.history
            if entry["step_status"] == "succeeded"
        }

        if len(completed_ids) < 3:
            remaining_batch_1 = [
                step
                for step in self._build_batch_1()
                if step.step_id not in completed_ids
            ]
            return PlannerDecision(
                done=False,
                steps=remaining_batch_1[:batch_size],
            )

        remaining_batch_2 = []
        if "step_4" not in completed_ids:
            remaining_batch_2.append(
                self._build_locate_search_step(task_state, screen_context)
            )
        if "step_5" not in completed_ids:
            remaining_batch_2.append(self._build_search_step())

        if not remaining_batch_2:
            return PlannerDecision(
                done=True,
                reason="All planned batches completed.",
            )

        return PlannerDecision(
            done=False,
            steps=remaining_batch_2[:batch_size],
        )


if __name__ == "__main__":
    # --- Mock dry-run (commented out after verification) ---
    # def _mock_observer() -> dict[str, Any]:
    #     return {
    #         "active_window": {"handle": 1, "title": "Brave"},
    #         "ui_elements": [],
    #         "ocr_lines": [{"text": "GitHub Aura"}],
    #     }
    #
    # def _mock_executor(request: ActionRequest, approval_provider=None) -> dict[str, Any]:
    #     verification = (
    #         {"status": "verified"}
    #         if request.expected_outcome is not None
    #         else {"status": "not_requested"}
    #     )
    #     return {
    #         "permission": {"decision": "allowed", "action": request.action},
    #         "execution": {"status": "succeeded", "action": request.action},
    #         "action": {"action": request.action, "success": True},
    #         "verification": verification,
    #     }
    #
    # final_state = run_agent_loop(
    #     "Open Brave and search GitHub for Aura.",
    #     _DemoGitHubSearchPlanner(),
    #     batch_size=3,
    #     observer=_mock_observer,
    #     executor=_mock_executor,
    # )

    # Live run using default get_screen_context() and execute_action()
    final_state = run_agent_loop(
        "Open Brave and search GitHub for Aura.",
        _DemoGitHubSearchPlanner(),
        batch_size=3,
    )

    print("Goal:", final_state.goal)
    print("Status:", final_state.status.value)
    print("Stop reason:", final_state.stop_reason)
    print("Batches executed:", final_state.batch_number)
    print("Total steps:", final_state.step_count)
    for item in final_state.history:
        print(
            f"  [Batch {item['batch_number']}] {item['step_id']}: "
            f"{item['description']} -> {item['step_status']}"
        )

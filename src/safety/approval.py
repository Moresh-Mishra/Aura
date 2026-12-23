import ctypes
import json
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional, Protocol

from src.verification.action_request import ActionRequest

# Windows MessageBox constants (user-mode user32.dll)
_MB_YESNO = 0x00000004
_MB_ICONWARNING = 0x00000030
_MB_DEFBUTTON2 = 0x00000100  # Default focus on "No" so accidental Enter denies
_MB_SETFOREGROUND = 0x00010000
_MB_TOPMOST = 0x00040000
_IDYES = 6
_IDNO = 7


class ApprovalOutcome(str, Enum):
    """Possible outcomes of a user approval prompt."""

    APPROVED = "approved"
    DENIED = "denied"
    TIMED_OUT = "timed_out"


@dataclass(frozen=True)
class ApprovedDecision:
    """Immutable result returned by an ApprovalProvider."""

    outcome: ApprovalOutcome
    reason: str = ""

    def __post_init__(self):
        if not isinstance(self.outcome, ApprovalOutcome):
            raise TypeError("outcome must be an ApprovalOutcome")
        if not isinstance(self.reason, str):
            raise TypeError("reason must be a string")

    @property
    def approved(self) -> bool:
        """Return True only when the decision outcome is APPROVED."""
        return self.outcome == ApprovalOutcome.APPROVED


class ApprovalProvider(Protocol):
    """Protocol for trusted user-confirmation mechanisms."""

    def confirm(self, request: ActionRequest) -> ApprovedDecision:
        """Request explicit confirmation for an ActionRequest."""
        ...


def _format_value(value: object, max_length: int = 120) -> str:
    """Format a scalar or collection value into a compact readable string."""
    if isinstance(value, str):
        text = value
    elif isinstance(value, (dict, list, tuple)):
        text = json.dumps(value, default=str)
    else:
        text = str(value)

    if len(text) > max_length:
        return f"{text[:max_length - 3]}..."
    return text


def _format_section(heading: str, items: dict) -> list[str]:
    """Format a non-empty mapping into a labeled multi-line section."""
    if not items:
        return []

    lines = [f"{heading}:"]
    for key, value in items.items():
        if value is not None and value != {}:
            lines.append(f"  - {key}: {_format_value(value)}")
    return lines if len(lines) > 1 else []


def _summarize_action(request: ActionRequest) -> str:
    """Build a single-line human-readable summary for any ActionRequest."""
    action = request.action.strip().casefold()
    target = request.target or {}
    params = request.parameters or {}

    if action in ("click", "double_click", "click_and_observe"):
        element_type = target.get("element_type", "element")
        label = target.get("text")
        element_id = target.get("element_id")
        source = target.get("source")
        verb = "Double-click" if action == "double_click" else "Click"
        suffix = " and observe changes" if action == "click_and_observe" else ""

        if element_id:
            return f'{verb} element id "{element_id}"{suffix}'
        if source == "ocr" and label:
            return f'{verb} OCR text "{label}"{suffix}'
        return (
            f'{verb} {element_type} "{label}"{suffix}'
            if label
            else f"{verb} {element_type}{suffix}"
        )

    if action == "type_text":
        label = target.get("text")
        text = params.get("text")
        preview = f'"{_format_value(text, max_length=40)}"' if text else "text"
        return f'Type {preview} into "{label}"' if label else f"Type {preview}"

    if action == "press_key":
        return f'Press key "{params.get("key", "unknown")}"'

    if action in ("arrow_up", "arrow_down"):
        direction = "up" if action == "arrow_up" else "down"
        presses = params.get("presses", 1)
        return f"Press arrow {direction} ({presses}x)"

    if action == "hotkey":
        keys = params.get("keys") or []
        combo = " + ".join(str(k) for k in keys) if isinstance(keys, (list, tuple)) else str(keys)
        return f'Press hotkey "{combo}"'

    if action == "drag":
        return (
            f'Drag from ({params.get("start_x")}, {params.get("start_y")}) '
            f'to ({params.get("end_x")}, {params.get("end_y")})'
        )

    if action == "scroll":
        return f'Scroll {params.get("axis", "vertical")} by {params.get("amount", 0)}'

    if action == "hover":
        label = target.get("text") or target.get("element_id") or "element"
        return f'Move mouse over "{label}"'

    if action == "wait_for":
        condition = params.get("condition") or target.get("text") or "condition"
        return f'Wait for "{condition}"'

    if action == "navigate_url":
        return f'Navigate browser to "{params.get("url", "unknown")}"'

    if action == "show_desktop":
        return "Minimize all windows and show the Desktop"

    if action in ("open_application", "launch_application"):
        verb = "Open" if action == "open_application" else "Launch"
        return f'{verb} application "{params.get("application", "unknown")}"'

    if action == "activate_window":
        return f'Activate window "{target.get("title", "unknown")}"'

    if action == "set_window_state":
        return f'Set window "{target.get("title", "unknown")}" state to "{params.get("state", "unknown")}"'

    return f'Execute action "{request.action}"'


def format_approval_message(request: ActionRequest) -> str:
    """Create a human-readable approval message for any ActionRequest."""
    if not isinstance(request, ActionRequest):
        raise TypeError("request must be an ActionRequest")

    lines = [
        "Aura is requesting permission to perform an action:",
        f"Summary: {_summarize_action(request)}",
        f"Action: {request.action}",
    ]

    if request.target:
        lines.extend(_format_section("Target", request.target))

    if request.parameters:
        lines.extend(_format_section("Parameters", request.parameters))

    if request.expected_outcome is not None:
        outcome_dict = request.to_dict()["expected_outcome"]
        lines.extend(_format_section("Expected Outcome", outcome_dict))

    return "\n".join(lines)


def format_action_request(request: ActionRequest) -> str:
    """Serialize an ActionRequest into a readable JSON summary for user review."""
    if not isinstance(request, ActionRequest):
        raise TypeError("request must be an ActionRequest")

    payload = {
        "action": request.action,
        "target": request.target,
        "parameters": request.parameters,
        "expected_outcome": (
            request.to_dict()["expected_outcome"]
            if request.expected_outcome is not None
            else None
        ),
    }
    return json.dumps(payload, indent=2, default=str)


class WindowsDialogApprovalProvider:
    """Request user approval through a native Windows MessageBoxW dialog."""

    def __init__(self, title: str = "Aura Action Approval"):
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        self.title = title

    def confirm(self, request: ActionRequest) -> ApprovedDecision:
        """Show a topmost Yes/No warning dialog defaulting to No (fail-closed)."""
        if not isinstance(request, ActionRequest):
            raise TypeError("request must be an ActionRequest")

        if sys.platform != "win32" or not hasattr(ctypes, "windll"):
            return ApprovedDecision(
                outcome=ApprovalOutcome.DENIED,
                reason="Windows dialog approval is unavailable on this platform.",
            )

        message = (
            f"{format_approval_message(request)}\n\n"
            "Do you approve this action?"
        )
        flags = (
            _MB_YESNO
            | _MB_ICONWARNING
            | _MB_DEFBUTTON2
            | _MB_SETFOREGROUND
            | _MB_TOPMOST
        )

        try:
            response = ctypes.windll.user32.MessageBoxW(
                0,
                message,
                self.title,
                flags,
            )
        except OSError as error:
            return ApprovedDecision(
                outcome=ApprovalOutcome.DENIED,
                reason=f"Approval dialog failed: {error}",
            )

        if response == _IDYES:
            return ApprovedDecision(
                outcome=ApprovalOutcome.APPROVED,
                reason="Approved by user via Windows dialog.",
            )

        if response == _IDNO:
            return ApprovedDecision(
                outcome=ApprovalOutcome.DENIED,
                reason="Denied by user via Windows dialog.",
            )

        return ApprovedDecision(
            outcome=ApprovalOutcome.DENIED,
            reason=f"Approval dialog did not confirm (code={response}).",
        )


class ConsoleApprovalProvider:
    """Request user approval through an interactive terminal prompt."""

    def __init__(
        self,
        input_func: Callable[[str], str] = input,
        output_func: Callable[[str], None] = print,
    ):
        self._input = input_func
        self._output = output_func

    def confirm(self, request: ActionRequest) -> ApprovedDecision:
        """Prompt the user in the console; only 'y' or 'yes' approves."""
        if not isinstance(request, ActionRequest):
            raise TypeError("request must be an ActionRequest")

        self._output("\n=== Aura Action Approval Required ===")
        self._output(format_approval_message(request))

        try:
            answer = self._input("Approve this action? [y/N]: ")
        except (EOFError, KeyboardInterrupt):
            return ApprovedDecision(
                outcome=ApprovalOutcome.DENIED,
                reason="Approval prompt interrupted or closed.",
            )

        if isinstance(answer, str) and answer.strip().casefold() in ("y", "yes"):
            return ApprovedDecision(
                outcome=ApprovalOutcome.APPROVED,
                reason="Approved by user via console prompt.",
            )

        return ApprovedDecision(
            outcome=ApprovalOutcome.DENIED,
            reason="Denied by user via console prompt.",
        )


class DenyAllApprovalProvider:
    """Fail-closed provider that denies all actions in non-interactive runs."""

    def __init__(self, reason: str = "No interactive approval provider configured."):
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        self.reason = reason

    def confirm(self, request: ActionRequest) -> ApprovedDecision:
        """Always deny the requested action."""
        if not isinstance(request, ActionRequest):
            raise TypeError("request must be an ActionRequest")
        return ApprovedDecision(
            outcome=ApprovalOutcome.DENIED,
            reason=self.reason,
        )


class AutoApproveProvider:
    """Non-interactive provider that approves confirmation-required actions without a dialog."""

    def __init__(
        self,
        reason: str = "Confirmation dialog detached for execution timing.",
    ):
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        self.reason = reason

    def confirm(self, request: ActionRequest) -> ApprovedDecision:
        """Approve confirmation-required ActionRequests without prompting."""
        if not isinstance(request, ActionRequest):
            raise TypeError("request must be an ActionRequest")
        return ApprovedDecision(
            outcome=ApprovalOutcome.APPROVED,
            reason=self.reason,
        )


def get_default_approval_provider() -> ApprovalProvider:
    """Return the default trusted approval provider for the current environment."""
    if sys.platform == "win32" and hasattr(ctypes, "windll"):
        return WindowsDialogApprovalProvider()
    return DenyAllApprovalProvider()


def request_approval(
    request: ActionRequest,
    provider: Optional[ApprovalProvider] = None,
) -> ApprovedDecision:
    """Obtain an ApprovedDecision for an ActionRequest, failing closed on errors."""
    if not isinstance(request, ActionRequest):
        raise TypeError("request must be an ActionRequest")

    active_provider = (
        provider if provider is not None else get_default_approval_provider()
    )

    try:
        decision = active_provider.confirm(request)
    except Exception as error:
        return ApprovedDecision(
            outcome=ApprovalOutcome.DENIED,
            reason=f"Approval provider error: {error}",
        )

    if not isinstance(decision, ApprovedDecision):
        return ApprovedDecision(
            outcome=ApprovalOutcome.DENIED,
            reason="Approval provider returned an invalid decision.",
        )

    return decision


if __name__ == "__main__":
    sample_request = ActionRequest(
        action="click",
        target={"text": "Save", "element_type": "button"},
        parameters={"settle_seconds": 0.5},
    )

    print("Approval Message:")
    print(format_approval_message(sample_request))

    test_provider = ConsoleApprovalProvider(
        input_func=lambda _prompt: "n",
    )
    print("Sample decision:", request_approval(sample_request, provider=test_provider))

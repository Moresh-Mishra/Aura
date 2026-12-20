import math
import win32gui
import re
import time

from typing import Optional

from src.perception.screen_context import get_screen_context
from src.safety.action_policy import evaluate_action
from src.safety.approval import ApprovalProvider, request_approval

from .mouse import (
    click_mouse,
    double_click_mouse,
    scroll_mouse,
    drag_mouse
    )

from .keyboard import type_text
from collections import defaultdict
from pywinauto import Desktop

from src.verification.action_request import (
    ActionRequest,
    ExpectedOutcome
)
from src.tools.applications import (
    launch_application,
    open_application
)

from src.tools.keyboard import (
    press_key,
    type_text,
    press_hotkey
)

from src.verification.verifier import (
    VALID_MATCH_MODES,
    find_matching_elements,
    verify_outcome,
    verify_screen_change,
    verify_text_present,
)
from src.tools.applications import launch_application

from src.tools.window_manager import (
    find_windows_by_title,
    set_window_state,
    activate_window
)


def get_active_elements():

    context = get_screen_context()

    return context["ui_elements"]

def find_element(context, element_id):
    """Find a UI element in an existing screen context by its detection ID."""

    for element in context["ui_elements"]:
        if element.get("element_id") == element_id:
            return element

    raise ValueError(f"UI element not found: {element_id}")


def _click_ui_element_dict(element, double=False):
    """Validate and click (or double-click) the center of a serialized UI element dict."""

    attributes = element["attributes"]

    if not attributes.get("visible", True):
        raise ValueError("Element is not visible.")

    if not attributes.get("enabled", True):
        raise ValueError("Element is disabled.")

    bounds = element["bounds"]

    center_x = int(bounds["x"] + bounds["width"] / 2)
    center_y = int(bounds["y"] + bounds["height"] / 2)

    if double:
        double_click_mouse(center_x, center_y)
    else:
        click_mouse(center_x, center_y)

    return {
        "action": "double_click" if double else "click",
        "element_id": element["element_id"],
        "element_text": element["text"],
        "coordinates": {
            "x": center_x,
            "y": center_y
        },
        "success": True
    }


def _click_element(context, element_id, double=False):
    """Click (or double-click) the center of a detected UI element by element_id."""

    element = find_element(context, element_id)
    return _click_ui_element_dict(element, double=double)


def find_elements_by_text(
    context,
    text,
    element_type=None,
    match_mode="partial",
    scope=None,
):
    """
    Search UI elements from an existing screen context.
    """

    return find_matching_elements(
        context,
        text,
        element_type=element_type,
        match_mode=match_mode,
        scope=scope,
    )


def _click_element_by_text(
    context,
    text,
    element_type="button",
    match_mode="partial",
    scope=None,
    double=False,
):

    matches = find_elements_by_text(
        context,
        text,
        element_type,
        match_mode=match_mode,
        scope=scope,
    )

    if not matches:
        raise ValueError(f"Element not found: {text}")

    if len(matches) > 1:
        matched_labels = [m.get("text") for m in matches]
        raise ValueError(
            f"Multiple elements found with text '{text}': {matched_labels}"
        )

    return _click_ui_element_dict(matches[0], double=double)



def _extract_click_target(request: ActionRequest):
    """Validate and extract target text, element type, match mode, and scope."""
    if not request.target:
        raise ValueError("Click action requires a target.")

    target_text = request.target.get("text")
    element_type = request.target.get("element_type", "button")
    match_mode = request.target.get("match_mode", "partial")
    scope = request.target.get("scope")

    if not isinstance(target_text, str) or not target_text.strip():
        raise ValueError("Target text is required.")

    if match_mode not in VALID_MATCH_MODES:
        raise ValueError(f"Unsupported match_mode: {match_mode}")

    if scope is not None and (not isinstance(scope, str) or not scope.strip()):
        raise ValueError("Target scope must be a non-empty string.")

    return target_text, element_type, match_mode, scope


def _validate_settle_time(request: ActionRequest) -> float:
    """Validate settle_seconds before any action executes."""
    settle_time = request.parameters.get("settle_seconds", 0.5)

    if (
        isinstance(settle_time, bool)
        or not isinstance(settle_time, (int, float))
        or not math.isfinite(settle_time)
        or settle_time < 0
    ):
        raise ValueError("Invalid settle time.")

    return float(settle_time)


def _validate_action_result(action_name: str, action_result) -> tuple[bool, str]:
    """Verify that the executed tool reported success rather than failure."""
    if not isinstance(action_result, dict):
        return False, "Action returned an invalid result."

    if "success" in action_result and action_result["success"] is not True:
        return False, action_result.get("reason") or "Action reported failure."

    if action_name == "type_text":
        focus = action_result.get("focus")
        typing = action_result.get("typing")
        enter_result = action_result.get("enter")
        if focus is not None and (not isinstance(focus, dict) or focus.get("success") is not True):
            return False, "Failed to focus target input."
        if not isinstance(typing, dict) or typing.get("success") is not True:
            return False, "Failed to type text into target input."
        if enter_result is not None and (
            not isinstance(enter_result, dict) or enter_result.get("success") is not True
        ):
            return False, "Failed to submit text with Enter."
        return True, ""

    if action_name == "open_application":
        status = action_result.get("status")
        if status not in ("already_running_activated", "launched_and_activated"):
            return False, action_result.get("reason") or (
                f"Application open did not succeed (status={status})."
            )
        return True, ""

    if action_name == "activate_window":
        if action_result.get("activated") is not True:
            return False, "Window activation failed."
        return True, ""

    if action_name == "set_window_state":
        if action_result.get("verified") is not True:
            return False, (
                f"Window state verification failed "
                f"(actual={action_result.get('actual_state')})."
            )
        return True, ""

    if action_result.get("success") is not True:
        return False, action_result.get("reason") or "Action did not report success."

    return True, ""


def _get_foreground_window_handle() -> int:
    """Return the current foreground window handle, or 0 if unavailable."""
    try:
        return win32gui.GetForegroundWindow() or 0
    except Exception:
        return 0


def _restore_foreground_window(hwnd: int) -> None:
    """Best-effort restore of the pre-approval foreground window after a dialog."""
    if not hwnd:
        return

    try:
        if not win32gui.IsWindow(hwnd):
            return
        if win32gui.GetForegroundWindow() == hwnd:
            return
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.05)
    except Exception:
        return


def _execute_click_action(before_context, request: ActionRequest, double: bool = False):
    """Validate target and execute a single or double click action."""
    if not request.target:
        raise ValueError("Click action requires a target.")

    element_id = request.target.get("element_id")
    source = request.target.get("source")

    if source not in (None, "accessibility", "ocr"):
        raise ValueError(f"Unsupported click target source: {source}")

    if element_id is not None:
        if not isinstance(element_id, str) or not element_id.strip():
            raise ValueError("element_id must be a non-empty string.")
        return _click_element(before_context, element_id, double=double)

    if source == "ocr":
        target_text = request.target.get("text")
        if not isinstance(target_text, str) or not target_text.strip():
            raise ValueError("Target text is required for OCR clicks.")
        return _click_ocr_target(before_context, target_text, double=double)

    target_text, element_type, match_mode, scope = _extract_click_target(request)
    return _click_element_by_text(
        before_context,
        target_text,
        element_type,
        match_mode=match_mode,
        scope=scope,
        double=double,
    )


def execute_action(
    request,
    *,
    approval_provider: Optional[ApprovalProvider] = None,
):
    """
    Execute an ActionRequest after parameter validation, policy evaluation,
    and user approval, then verify its expected outcome.
    """

    if not isinstance(request, ActionRequest):
        raise TypeError("Expected an ActionRequest object.")

    # Validate execution parameters before policy/approval or side effects
    settle_time = _validate_settle_time(request)
    action_name = request.action.strip().casefold()

    # Evaluate permissions before executing anything
    policy_result = evaluate_action(request)
    decision = policy_result["decision"]

    if decision == "blocked":
        return {
            "permission": policy_result,
            "execution": {
                "status": "blocked",
                "reason": policy_result.get("reason", "Action is blocked."),
                "action": action_name,
            },
        }

    if decision == "confirmation_required":
        previous_hwnd = _get_foreground_window_handle()
        approval = request_approval(request, provider=approval_provider)

        if not approval.approved:
            return {
                "permission": policy_result,
                "approval": {
                    "outcome": approval.outcome.value,
                    "reason": approval.reason,
                },
                "execution": {
                    "status": "not_executed",
                    "reason": approval.reason,
                    "action": action_name,
                },
            }

        _restore_foreground_window(previous_hwnd)

    elif decision != "allowed":
        return {
            "permission": policy_result,
            "execution": {
                "status": "blocked",
                "reason": f"Unsupported policy decision: {decision}",
                "action": action_name,
            },
        }

    # 1. Capture environment before the action
    try:
        before_context = get_screen_context()
    except Exception as error:
        return {
            "permission": policy_result,
            "execution": {
                "status": "failed",
                "reason": f"Pre-action perception failed: {error}",
                "action": action_name,
            },
            "verification": {
                "status": "uncertain",
                "reason": f"Pre-action perception failed: {error}",
            },
        }

    # 2. Execute the requested action
    observe_verification = None
    try:
        if action_name in ("click", "double_click"):
            action_result = _execute_click_action(
                before_context,
                request,
                double=(action_name == "double_click"),
            )

        elif action_name == "click_and_observe":
            target_text, element_type, match_mode, scope = _extract_click_target(request)
            observe_result = click_and_observe(
                before_context,
                target_text,
                element_type,
                match_mode=match_mode,
                scope=scope,
            )
            action_result = observe_result.get("action")
            observe_verification = observe_result.get("verification")

        elif action_name == "scroll":
            amount = request.parameters.get("amount")
            axis = request.parameters.get("axis", "vertical")
            x = request.parameters.get("x")
            y = request.parameters.get("y")

            action_result = scroll_mouse(
                amount=amount,
                axis=axis,
                x=x,
                y=y,
            )

        elif action_name == "drag":
            start_x = request.parameters.get("start_x")
            start_y = request.parameters.get("start_y")
            end_x = request.parameters.get("end_x")
            end_y = request.parameters.get("end_y")

            action_result = drag_mouse(
                start_x=start_x,
                start_y=start_y,
                end_x=end_x,
                end_y=end_y,
                duration=0.5,
            )

        elif action_name == "type_text":
            text_to_type = request.parameters.get("text")
            press_enter = request.parameters.get("press_enter", False)

            if not isinstance(text_to_type, str) or not text_to_type:
                raise ValueError("Text to type is required.")

            if not isinstance(press_enter, bool):
                raise ValueError("press_enter must be a boolean.")

            target_text = None
            focus_result = None
            if request.target is not None:
                target_text = request.target.get("text")
                element_type = request.target.get("element_type", "input")

                if not target_text:
                    raise ValueError("Target input text is required.")

                if element_type not in ("input", "text_editor"):
                    raise ValueError(
                        "Typing target must be an input or text editor."
                    )

                focus_result = _click_element_by_text(
                    before_context,
                    target_text,
                    element_type,
                )

            typing_result = type_text(text_to_type)
            enter_result = press_key("enter") if press_enter else None

            action_result = {
                "action": "type_text",
                "target": target_text,
                "focus": focus_result,
                "typing": typing_result,
                "enter": enter_result,
            }

        elif action_name == "press_key":
            key = request.parameters.get("key")

            if not isinstance(key, str) or not key:
                raise ValueError("A valid key is needed")

            action_result = press_key(key)

        elif action_name == "hotkey":
            keys = request.parameters.get("keys")

            if not isinstance(keys, (list, tuple)) or not keys:
                raise ValueError("A valid list of keys is required.")

            if not all(isinstance(key, str) and key for key in keys):
                raise ValueError("All hotkey values must be strings.")

            action_result = press_hotkey(*keys)

        elif action_name == "launch_application":
            application = request.parameters.get("application")
            arguments = request.parameters.get("arguments", [])

            action_result = launch_application(
                application,
                arguments,
            )

        elif action_name == "set_window_state":
            window_title = (
                request.target.get("title")
                if request.target else None
            )
            state = request.parameters.get("state")

            if not window_title:
                raise ValueError("Window title is required.")

            if state not in ("minimize", "maximize", "restore"):
                raise ValueError("Invalid window state.")

            windows = find_windows_by_title(window_title)

            if not windows:
                raise ValueError(f"Window not found: {window_title}")

            if len(windows) > 1:
                raise ValueError(f"Multiple windows found: {window_title}")

            hwnd = windows[0]["handle"]
            action_result = set_window_state(hwnd, state)

        elif action_name == "activate_window":
            window_title = (
                request.target.get("title")
                if request.target else None
            )

            if not window_title:
                raise ValueError("Window title is required.")

            windows = find_windows_by_title(window_title)

            if not windows:
                raise ValueError(f"Window not found: {window_title}")

            if len(windows) > 1:
                raise ValueError(f"Multiple windows found: {window_title}")

            hwnd = windows[0]["handle"]
            action_result = activate_window(hwnd)

        elif action_name == "open_application":
            application = request.parameters.get("application")
            arguments = request.parameters.get("arguments", [])
            window_timeout = request.parameters.get("window_timeout", 10)
            poll_interval = request.parameters.get("poll_interval", 0.25)

            action_result = open_application(
                application,
                arguments,
                window_timeout,
                poll_interval,
            )

        else:
            raise NotImplementedError(
                f"Unsupported action: {request.action}"
            )
    except Exception as error:
        return {
            "permission": policy_result,
            "action": {
                "action": action_name,
                "success": False,
                "error": str(error),
                "error_type": type(error).__name__,
            },
            "execution": {
                "status": "failed",
                "reason": str(error),
                "action": action_name,
            },
            "verification": {
                "status": "not_verified",
                "reason": f"Action execution failed: {error}",
            },
        }

    # Validate the reported action result before proceeding
    succeeded, failure_reason = _validate_action_result(
        action_name,
        action_result,
    )
    if not succeeded:
        return {
            "permission": policy_result,
            "action": action_result,
            "execution": {
                "status": "failed",
                "reason": failure_reason,
                "action": action_name,
            },
            "verification": {
                "status": "not_verified",
                "reason": f"Skipped verification because action failed: {failure_reason}",
            },
        }

    # 3. Allow the application to respond & capture updated environment
    if action_name == "click_and_observe" and request.expected_outcome is None:
        verification = observe_verification or {
            "status": "uncertain",
            "reason": "Missing observation verification result.",
        }
    else:
        time.sleep(settle_time)

        try:
            after_context = get_screen_context()
        except Exception as error:
            return {
                "permission": policy_result,
                "execution": {
                    "status": "succeeded",
                    "action": action_name,
                },
                "action": action_result,
                "verification": {
                    "status": "uncertain",
                    "reason": f"Post-action perception failed: {error}",
                },
            }

        # 5. Verify the expected outcome
        if request.expected_outcome is not None:
            verification = verify_outcome(
                before_context,
                after_context,
                request.expected_outcome,
            )
        else:
            verification = {
                "status": "not_requested",
                "reason": "No expected outcome specified",
            }

    # 6. Return the complete execution report
    return {
        "permission": policy_result,
        "execution": {
            "status": "succeeded",
            "action": action_name,
        },
        "action": action_result,
        "verification": verification,
    }



def find_ocr_targets(context, text):
    """
    Find text using individual OCR word observations.
    Returns precise bounding boxes for matching words or phrases.
    """

    query_words = re.findall(
        r"[\w]+(?:[.-][\w]+)*",
        text.casefold()
    )

    if not query_words:
        return []

    # Group OCR words by their original Tesseract line
    groups = defaultdict(list)

    for observation in context["ocr_observations"]:

        key = (
            observation["block_num"],
            observation["par_num"],
            observation["line_num"]
        )

        groups[key].append(observation)

    matches = []

    for key, words in groups.items():

        words.sort(key=lambda item: item["x"])

        for i in range(len(words) - len(query_words) + 1):

            selected = words[i:i + len(query_words)]

            # Match each query word against its OCR observation
            matched = all(
                re.search(
                    rf"(?<!\w){re.escape(query_word)}(?!\w)",
                    observation["text"],
                    re.IGNORECASE
                )
                for query_word, observation
                in zip(query_words, selected)
            )

            if not matched:
                continue

            # Calculate the bounding box of matched words only
            x = min(word["x"] for word in selected)
            y = min(word["y"] for word in selected)

            right = max(
                word["x"] + word["width"]
                for word in selected
            )

            bottom = max(
                word["y"] + word["height"]
                for word in selected
            )

            width = right - x
            height = bottom - y

            matches.append({
                "source": "ocr",
                "element_type": "visual_text",
                "text": " ".join(
                    word["text"] for word in selected
                ),
                "matched_text": text,
                "bounds": {
                    "x": x,
                    "y": y,
                    "width": width,
                    "height": height
                },
                "center": {
                    "x": x + width / 2,
                    "y": y + height / 2
                }
            })

    return matches


def find_target(context, text, element_type=None):
    """
    Search accessibility first, then use OCR as a fallback.
    """

    # 1. Search accessibility elements
    accessibility_matches = find_elements_by_text(
        context,
        text,
        element_type
    )

    if len(accessibility_matches) == 1:
        return {
            "status": "found",
            "source": "accessibility",
            "target": accessibility_matches[0]
        }

    if len(accessibility_matches) > 1:
        return {
            "status": "ambiguous",
            "source": "accessibility",
            "matches": accessibility_matches
        }

    # 2. Fall back to OCR
    ocr_matches = find_ocr_targets(context, text)

    if len(ocr_matches) == 1:
        return {
            "status": "visual_text_only",
            "source": "ocr",
            "target": ocr_matches[0]
        }

    if len(ocr_matches) > 1:
        return {
            "status": "ambiguous",
            "source": "ocr",
            "matches": ocr_matches
        }

    return {
        "status": "not_found",
        "source": None,
        "target": None
    }


def _click_ocr_target(context, text, double=False):
    """
    Click (or double-click) a uniquely identified OCR text target.
    This clicks visible text, not necessarily an interactive control.
    """

    matches = find_ocr_targets(context, text)

    if not matches:
        raise ValueError(f"OCR target not found: {text}")

    if len(matches) > 1:
        raise ValueError(
            f"Ambiguous OCR target: {text}. "
            f"Found {len(matches)} matches."
        )

    target = matches[0]

    center = target["center"]

    if double:
        double_click_mouse(int(center["x"]), int(center["y"]))
    else:
        click_mouse(int(center["x"]), int(center["y"]))

    return {
        "action": "visual_text_double_click" if double else "visual_text_click",
        "source": "ocr",
        "matched_text": target["matched_text"],
        "coordinates": center,
        "success": True
    }


def click_and_observe(
    context,
    text,
    element_type="button",
    match_mode="partial",
    scope=None,
):
    """Click a UI element by text and report observable screen changes."""

    # Execute the action using the existing snapshot
    action_result = _click_element_by_text(
        context,
        text,
        element_type,
        match_mode=match_mode,
        scope=scope,
    )

    # Capture the updated environment
    try:
        updated_context = get_screen_context()
    except Exception as error:
        return {
            "action": action_result,
            "verification": {
                "status": "uncertain",
                "reason": f"Post-action perception failed: {error}",
            },
        }

    # Compare the before and after states
    verification = verify_screen_change(
        context,
        updated_context
    )

    return {
        "action": action_result,
        "verification": verification
    }


def inspect_outline_layout(context):

    outline_matches = find_elements_by_text(
        context,
        "Outline Section",
        "button"
    )

    timeline_matches = find_elements_by_text(
        context,
        "Timeline Section",
        "button"
    )

    if len(outline_matches) != 1:
        return {"status": "outline_not_uniquely_found"}

    if len(timeline_matches) != 1:
        return {"status": "timeline_not_uniquely_found"}

    outline = outline_matches[0]["bounds"]
    timeline = timeline_matches[0]["bounds"]

    outline_bottom = outline["y"] + outline["height"]

    vertical_gap = timeline["y"] - outline_bottom

    # Find detected elements between the two headers
    elements_between = []

    for element in context["ui_elements"]:

        bounds = element["bounds"]

        center_y = bounds["y"] + bounds["height"] / 2

        horizontal_overlap = (
            bounds["x"] < outline["x"] + outline["width"]
            and bounds["x"] + bounds["width"] > outline["x"]
        )

        if (
            outline_bottom < center_y < timeline["y"]
            and horizontal_overlap
        ):
            elements_between.append({
                "type": element["element_type"],
                "text": element["text"],
                "bounds": bounds
            })

    return {
        "outline_bounds": outline,
        "timeline_bounds": timeline,
        "vertical_gap": vertical_gap,
        "elements_between": elements_between
    }


if __name__ == "__main__":
    time.sleep(5)
    request = ActionRequest(
        action="double_click",
        target={
            "text": "Moresh",
            "element_type": "list_item",
            "scope": "desktop_icons",
        },
        parameters={"settle_seconds": 1.0},
        expected_outcome=ExpectedOutcome(kind="screen_changed"),
    )

    result = execute_action(request)

    print("\n========== ACTION EXECUTION ==========")
    print(result)
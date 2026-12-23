import math
import win32gui
import re
import time

from typing import Any, Optional
from urllib.parse import urlparse

from src.perception.screen_context import get_screen_context
from src.planner.task_parser import normalize_key_name
from src.safety.action_policy import evaluate_action
from src.safety.approval import ApprovalProvider, request_approval

from .mouse import (
    click_mouse,
    double_click_mouse,
    move_mouse,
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
    match_ui_text,
    verify_outcome,
    verify_screen_change,
    verify_text_present,
)
from src.tools.applications import launch_application

from src.tools.window_manager import (
    find_windows_by_title,
    set_window_state,
    activate_window,
    show_desktop,
)


def get_active_elements():

    context = get_screen_context()

    return context["ui_elements"]

def find_element(context, element_id):
    """Find a UI element in an existing screen context by raw or structured ID."""

    for element in context.get("ui_elements", []):
        if isinstance(element, dict) and element.get("element_id") == element_id:
            return element

    structured_lookup = context.get("structured_element_lookup")
    if isinstance(structured_lookup, dict) and element_id in structured_lookup:
        matched = structured_lookup[element_id]
        if isinstance(matched, dict):
            return matched

    raise ValueError(f"UI element not found: {element_id}")


def _find_element_by_automation_id(
    context,
    automation_id: str,
    target_text: Optional[str] = None,
    scope: Optional[str] = None,
):
    """Find a unique UI element matching UIA automation_id."""
    if not isinstance(automation_id, str) or not automation_id.strip():
        raise ValueError("automation_id must be a non-empty string.")

    target_aid = automation_id.strip()
    matches = []
    for element in context.get("ui_elements", []):
        if not isinstance(element, dict):
            continue
        attrs = element.get("attributes")
        if not isinstance(attrs, dict):
            continue
        if scope and attrs.get("scope") != scope:
            continue
        if attrs.get("automation_id") == target_aid:
            matches.append(element)

    if len(matches) > 1 and isinstance(target_text, str) and target_text.strip():
        needle = " ".join(target_text.split()).casefold()
        narrowed = [
            elem
            for elem in matches
            if isinstance(elem.get("text"), str)
            and needle in " ".join(elem["text"].split()).casefold()
        ]
        if narrowed:
            matches = narrowed

    if not matches:
        raise ValueError(f"UI element not found with automation_id: {target_aid}")
    if len(matches) > 1:
        raise ValueError(f"Multiple UI elements found with automation_id: {target_aid}")
    return matches[0]


def _extract_element_center(element) -> tuple[int, int]:
    """Validate element visibility/enabled state and compute its center coordinates."""
    attributes = element["attributes"]

    if not attributes.get("visible", True):
        raise ValueError("Element is not visible.")

    if not attributes.get("enabled", True):
        raise ValueError("Element is disabled.")

    bounds = element["bounds"]
    return (
        int(bounds["x"] + bounds["width"] / 2),
        int(bounds["y"] + bounds["height"] / 2),
    )


def _click_ui_element_dict(element, double=False):
    """Validate and click (or double-click) the center of a serialized UI element dict."""
    center_x, center_y = _extract_element_center(element)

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


def _hover_ui_element_dict(element):
    """Validate and move the mouse cursor over the center of a serialized UI element dict."""
    center_x, center_y = _extract_element_center(element)
    move_mouse(center_x, center_y)
    return {
        "action": "hover",
        "element_id": element["element_id"],
        "element_text": element["text"],
        "coordinates": {
            "x": center_x,
            "y": center_y,
        },
        "success": True,
    }


def _matches_target_identity(
    element: dict,
    expected_text: Optional[str],
    expected_type: Optional[str],
    expected_aid: Optional[str],
) -> bool:
    """Verify a fresh UI element still matches planned semantic identity."""
    attrs = element.get("attributes") if isinstance(element.get("attributes"), dict) else {}
    if expected_type and element.get("element_type") != expected_type:
        return False
    if expected_aid and attrs.get("automation_id") != expected_aid:
        return False
    if expected_text:
        elem_text = element.get("text")
        if not isinstance(elem_text, str) or match_ui_text(elem_text, expected_text, match_mode="partial") is None:
            return False
    return True


def _pick_near_bounds(candidates: list[dict], expected_bounds: Any, tolerance: int = 40) -> Optional[dict]:
    """Disambiguate identical elements by proximity to planned bounds when available."""
    if not isinstance(expected_bounds, dict):
        return None
    bx = expected_bounds.get("x")
    by = expected_bounds.get("y")
    if not isinstance(bx, (int, float)) or not isinstance(by, (int, float)):
        return None

    near = []
    for elem in candidates:
        bounds = elem.get("bounds")
        if not isinstance(bounds, dict):
            continue
        cx = bounds.get("x")
        cy = bounds.get("y")
        if isinstance(cx, (int, float)) and isinstance(cy, (int, float)):
            dist = abs(cx - bx) + abs(cy - by)
            if abs(cx - bx) <= tolerance and abs(cy - by) <= tolerance:
                near.append((dist, elem))

    if len(near) == 1:
        return near[0][1]
    if len(near) > 1:
        near.sort(key=lambda pair: pair[0])
        if near[0][0] + 10 < near[1][0]:
            return near[0][1]
    return None


def _resolve_target_element(
    before_context: dict,
    request_target: dict,
    *,
    default_element_type: Optional[str] = "button",
) -> dict:
    """
    Resolve a UI element safely across dynamic snapshots, guarding against
    ephemeral element_id drift via semantic identity and fallback re-matching.
    """
    element_id = request_target.get("element_id")
    automation_id = request_target.get("automation_id")
    target_text = request_target.get("text")
    explicit_type = request_target.get("element_type")
    match_mode = request_target.get("match_mode", "partial")
    scope = request_target.get("scope")
    expected_bounds = request_target.get("bounds")

    clean_aid = automation_id.strip() if isinstance(automation_id, str) and automation_id.strip() else None
    clean_text = target_text.strip() if isinstance(target_text, str) and target_text.strip() else None
    clean_scope = scope.strip() if isinstance(scope, str) and scope.strip() else None

    if element_id is not None:
        if not isinstance(element_id, str) or not element_id.strip():
            raise ValueError("element_id must be a non-empty string.")
        clean_id = element_id.strip()

        try:
            candidate = find_element(before_context, clean_id)
        except ValueError:
            candidate = None

        if candidate is not None and _matches_target_identity(
            candidate,
            clean_text,
            explicit_type,
            clean_aid,
        ):
            return candidate

        # Index drifted or vanished; recover via stable UIA automation_id or text
        if clean_aid:
            try:
                recovered = _find_element_by_automation_id(
                    before_context,
                    clean_aid,
                    target_text=clean_text,
                    scope=clean_scope,
                )
                if not explicit_type or recovered.get("element_type") == explicit_type:
                    return recovered
            except ValueError:
                pass

        if clean_text:
            matches = find_elements_by_text(
                before_context,
                clean_text,
                element_type=explicit_type,
                match_mode=match_mode,
                scope=clean_scope,
            )
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                near = _pick_near_bounds(matches, expected_bounds)
                if near is not None:
                    return near

        raise ValueError(
            f"Target '{clean_id}' drifted before execution "
            f"(expected text={clean_text!r}, type={explicit_type!r})."
        )

    if clean_aid:
        try:
            return _find_element_by_automation_id(
                before_context,
                clean_aid,
                target_text=clean_text,
                scope=clean_scope,
            )
        except ValueError:
            if not clean_text:
                raise

    if not clean_text:
        raise ValueError("Target text is required.")

    effective_type = explicit_type if "element_type" in request_target else default_element_type
    if match_mode not in VALID_MATCH_MODES:
        raise ValueError(f"Unsupported match_mode: {match_mode}")
    matches = find_elements_by_text(
        before_context,
        clean_text,
        effective_type,
        match_mode=match_mode,
        scope=clean_scope,
    )
    if not matches:
        raise ValueError(f"Element not found: {clean_text}")
    if len(matches) > 1:
        near = _pick_near_bounds(matches, expected_bounds)
        if near is not None:
            return near
        matched_labels = [m.get("text") for m in matches]
        raise ValueError(
            f"Multiple elements found with text '{clean_text}': {matched_labels}"
        )
    return matches[0]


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
    default_settle = (
        0.0
        if request.action.strip().casefold() == "wait_for"
        else 0.5
    )
    settle_time = request.parameters.get("settle_seconds", default_settle)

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

    if action_name == "wait_for":
        if action_result.get("success") is not True:
            return False, action_result.get("reason") or (
                f"Wait condition '{action_result.get('condition')}' did not complete."
            )
        return True, ""

    if action_name == "navigate_url":
        if action_result.get("success") is not True:
            return False, action_result.get("reason") or "Browser URL navigation failed."
        return True, ""

    if action_name == "show_desktop":
        if action_result.get("success") is not True:
            return False, action_result.get("reason") or "Failed to show Desktop."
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


def _validate_non_negative_number(value, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"Invalid {name}.")
    return float(value)


def _validate_positive_number(value, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"Invalid {name}.")
    return float(value)


def _execute_wait_for(before_context, request: ActionRequest) -> dict:
    """Wait until a specified action/condition completes before continuing."""
    raw_condition = request.parameters.get("condition", "idle")
    if not isinstance(raw_condition, str) or not raw_condition.strip():
        raise ValueError("wait_for requires a non-empty condition string.")

    condition = raw_condition.strip().casefold()

    if condition in ("typing_complete", "action_complete", "idle", "delay", "seconds", "page_load"):
        default_wait = 1.0 if condition in ("delay", "seconds", "page_load") else 0.3
        wait_seconds = _validate_non_negative_number(
            request.parameters.get("seconds", default_wait),
            "wait seconds",
        )
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        return {
            "action": "wait_for",
            "condition": condition,
            "elapsed_seconds": wait_seconds,
            "success": True,
        }

    if condition in (
        "element_present",
        "element_disappeared",
        "text_present",
        "screen_changed",
        "element_value_equals",
    ):
        timeout_seconds = _validate_positive_number(
            request.parameters.get("timeout_seconds", 5.0),
            "timeout_seconds",
        )
        poll_interval = _validate_positive_number(
            request.parameters.get("poll_interval", 0.25),
            "poll_interval",
        )
        target_text = (
            request.target.get("text")
            if isinstance(request.target, dict)
            else request.parameters.get("target_text")
        )
        element_type = (
            request.target.get("element_type")
            if isinstance(request.target, dict)
            else request.parameters.get("element_type")
        )
        expected_value = request.parameters.get("expected_text") or target_text

        expected = {
            "kind": condition,
            "target_text": target_text,
            "element_type": element_type,
            "expected_value": expected_value,
        }

        start = time.monotonic()
        deadline = start + timeout_seconds
        last_verification = None

        while True:
            current_context = get_screen_context()
            last_verification = verify_outcome(
                before_context,
                current_context,
                expected,
            )
            if last_verification.get("status") in ("verified", "screen_changed"):
                return {
                    "action": "wait_for",
                    "condition": condition,
                    "elapsed_seconds": round(time.monotonic() - start, 3),
                    "verification": last_verification,
                    "success": True,
                }

            if time.monotonic() >= deadline:
                return {
                    "action": "wait_for",
                    "condition": condition,
                    "elapsed_seconds": round(time.monotonic() - start, 3),
                    "verification": last_verification,
                    "reason": f"Timed out waiting for '{condition}'.",
                    "success": False,
                }

            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))

    raise ValueError(f"Unsupported wait_for condition: {condition}")


def _infer_browser_name(before_context, explicit_browser: Optional[str] = None) -> str:
    """Resolve the browser application name from parameters or active window title."""
    if isinstance(explicit_browser, str) and explicit_browser.strip():
        return explicit_browser.strip()

    title = ""
    if isinstance(before_context, dict):
        active_window = before_context.get("active_window")
        if isinstance(active_window, dict) and isinstance(active_window.get("title"), str):
            title = active_window["title"].casefold()

    if "chrome" in title:
        return "chrome"
    if "edge" in title:
        return "msedge"
    return "brave"


def _execute_navigate_url(before_context, request: ActionRequest) -> dict:
    """Navigate a browser directly to a validated exact HTTP(S) URL."""
    url = request.parameters.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("navigate_url requires a non-empty URL.")

    url = url.strip()
    if any(ch.isspace() for ch in url):
        raise ValueError("URL must not contain whitespace.")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("navigate_url requires a valid http:// or https:// URL.")

    browser = _infer_browser_name(
        before_context,
        request.parameters.get("browser"),
    )
    launch_result = launch_application(browser, [url])
    return {
        "action": "navigate_url",
        "browser": browser,
        "url": url,
        "launch": launch_result,
        "success": bool(launch_result.get("success", True)),
    }


def _execute_click_action(before_context, request: ActionRequest, double: bool = False):
    """Validate target and execute a single or double click action."""
    if not request.target:
        raise ValueError("Click action requires a target.")

    source = request.target.get("source")
    if source not in (None, "accessibility", "ocr"):
        raise ValueError(f"Unsupported click target source: {source}")

    if source == "ocr":
        target_text = request.target.get("text")
        if not isinstance(target_text, str) or not target_text.strip():
            raise ValueError("Target text is required for OCR clicks.")
        return _click_ocr_target(before_context, target_text, double=double)

    matched = _resolve_target_element(
        before_context,
        request.target,
        default_element_type="button",
    )
    return _click_ui_element_dict(matched, double=double)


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

        elif action_name == "hover":
            if not request.target:
                raise ValueError("Hover action requires a target.")
            matched = _resolve_target_element(
                before_context,
                request.target,
                default_element_type=None,
            )
            action_result = _hover_ui_element_dict(matched)

        elif action_name == "scroll":
            amount = request.parameters.get("amount")
            axis = request.parameters.get("axis", "vertical")
            x = request.parameters.get("x")
            y = request.parameters.get("y")

            if (x is None or y is None) and request.target:
                matched = _resolve_target_element(
                    before_context,
                    request.target,
                    default_element_type=None,
                )
                x, y = _extract_element_center(matched)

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
                if (
                    "element_id" not in request.target
                    and "automation_id" not in request.target
                    and request.target.get("element_type", "input")
                    not in ("input", "text_editor", "dropdown")
                ):
                    raise ValueError(
                        "Typing target must be an input, text_editor, or dropdown."
                    )

                matched = _resolve_target_element(
                    before_context,
                    request.target,
                    default_element_type="input",
                )
                focus_result = _click_ui_element_dict(matched)
                target_text = (
                    request.target.get("text")
                    or focus_result.get("element_text")
                    or request.target.get("element_id")
                    or request.target.get("automation_id")
                )
                # Brief pause so UIA/Electron focus transfers before keystrokes start
                time.sleep(0.15)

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
            presses = request.parameters.get("presses", 1)

            if not isinstance(key, str) or not key.strip():
                raise ValueError("A valid key is needed")

            action_result = press_key(normalize_key_name(key), presses=presses)

        elif action_name in ("arrow_up", "arrow_down"):
            key = "up" if action_name == "arrow_up" else "down"
            presses = request.parameters.get("presses", 1)
            action_result = press_key(key, presses=presses)

        elif action_name == "hotkey":
            keys = request.parameters.get("keys")

            if not isinstance(keys, (list, tuple)) or not keys:
                raise ValueError("A valid list of keys is required.")

            if not all(isinstance(key, str) and key.strip() for key in keys):
                raise ValueError("All hotkey values must be strings.")

            normalized_keys = [key.strip().casefold() for key in keys]
            action_result = (
                press_key(normalized_keys[0])
                if len(normalized_keys) == 1
                else press_hotkey(*normalized_keys)
            )

        elif action_name == "wait_for":
            action_result = _execute_wait_for(before_context, request)

        elif action_name == "navigate_url":
            action_result = _execute_navigate_url(before_context, request)

        elif action_name == "show_desktop":
            action_result = show_desktop()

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
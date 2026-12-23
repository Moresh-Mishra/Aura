from typing import Any, Optional

from src.agent.agent_loop import PlanStep, PlannerDecision, TaskState
from src.planner.task_parser import ParsedTask, TaskIntent, normalize_hotkey_keys
from src.verification.action_request import ActionRequest, ExpectedOutcome

_SEARCH_FIELD_HINTS = (
    "type / to search",
    "search or jump to",
    "search github",
    "search",
    "find",
    "query",
)


def _normalize_url(raw_url: str) -> str:
    """Ensure a navigation target includes an HTTP/HTTPS scheme and host trailing slash."""
    cleaned = raw_url.strip()
    if "://" not in cleaned:
        if "." not in cleaned and "/" not in cleaned:
            cleaned = f"https://{cleaned}.com/"
        else:
            cleaned = f"https://{cleaned}"

    scheme, rest = cleaned.split("://", 1)
    if "/" not in rest:
        return f"{scheme}://{rest}/"
    return cleaned


def _find_visible_target(
    screen_context: dict[str, Any],
    labels: tuple[str, ...],
    preferred_types: tuple[str, ...] = ("input", "button", "link"),
    exclude_taskbar: bool = True,
) -> Optional[dict[str, Any]]:
    """Locate a unique UIA element matching any candidate label, preferring inputs."""
    ui_elements = screen_context.get("ui_elements", [])

    for elem_type in (*preferred_types, None):
        for label in labels:
            matches = [
                elem
                for elem in ui_elements
                if isinstance(elem, dict)
                and isinstance(elem.get("text"), str)
                and label.casefold() in elem["text"].casefold()
                and (elem_type is None or elem.get("element_type") == elem_type)
                and (
                    not exclude_taskbar
                    or elem.get("attributes", {}).get("scope") != "taskbar"
                )
            ]
            if len(matches) == 1:
                return {
                    "text": matches[0]["text"],
                    "element_type": matches[0].get("element_type"),
                }

    return None


def _has_ocr_text(screen_context: dict[str, Any], text: str) -> bool:
    """Check whether text appears in OCR lines of the current screen context."""
    needle = text.strip().casefold()
    for line in screen_context.get("ocr_lines", []):
        if isinstance(line, dict) and isinstance(line.get("text"), str):
            if needle in line["text"].casefold():
                return True
    return False


class BatchPlanner:
    """
    Translates a normalized ParsedTask into screen-grounded ActionRequest batches
    for Aura's agent_loop.
    """

    def __init__(self, parsed_task: ParsedTask):
        if not isinstance(parsed_task, ParsedTask):
            raise TypeError("parsed_task must be a ParsedTask.")
        self.parsed_task = parsed_task

    def _completed_step_ids(self, task_state: TaskState) -> set[str]:
        return {
            entry["step_id"]
            for entry in task_state.history
            if entry.get("step_status") == "succeeded"
        }

    def _failed_step_ids(self, task_state: TaskState) -> set[str]:
        return {
            entry["step_id"]
            for entry in task_state.history
            if entry.get("step_status") == "failed"
        }

    def _desktop_shown(self, task_state: TaskState) -> bool:
        return any(
            entry.get("action") == "show_desktop"
            and entry.get("step_status") == "succeeded"
            for entry in task_state.history
        )

    def _expand_intent(
        self,
        index: int,
        intent: TaskIntent,
        task_state: TaskState,
        screen_context: dict[str, Any],
    ) -> list[PlanStep]:
        """Ground one high-level TaskIntent into one or more PlanSteps."""
        prefix = f"intent_{index}"
        completed = self._completed_step_ids(task_state)
        failed = self._failed_step_ids(task_state)
        steps: list[PlanStep] = []

        if intent.intent_type == "open_app":
            open_id = f"{prefix}_open"
            goal_lower = self.parsed_task.goal.casefold()
            if (
                open_id in failed
                and f"{prefix}_desktop_double_click" not in completed
                and "desktop" in goal_lower
            ):
                # Re-plan to Desktop folder/icon open if an LLM mistakenly tried open_app
                if not self._desktop_shown(task_state):
                    steps.append(
                        PlanStep(
                            step_id=f"{prefix}_show_desktop",
                            description="Minimize all windows to show Desktop",
                            request=ActionRequest(
                                action="show_desktop",
                                parameters={"settle_seconds": 0.5},
                            ),
                        )
                    )
                steps.append(
                    PlanStep(
                        step_id=f"{prefix}_desktop_double_click",
                        description=f"Double-click {intent.target} on Desktop",
                        request=ActionRequest(
                            action="double_click",
                            target={
                                "text": intent.target,
                                "element_type": None,
                                "scope": "desktop_icons",
                            },
                            parameters={"settle_seconds": 1.0},
                            expected_outcome=ExpectedOutcome(kind="screen_changed"),
                        ),
                    )
                )
            elif open_id not in completed and f"{prefix}_desktop_double_click" not in completed:
                steps.append(
                    PlanStep(
                        step_id=open_id,
                        description=f"Open {intent.target}",
                        request=ActionRequest(
                            action="open_application",
                            parameters={"application": intent.target, "settle_seconds": 1.5},
                            expected_outcome=ExpectedOutcome(kind="screen_changed"),
                        ),
                    )
                )

        elif intent.intent_type == "show_desktop":
            steps.append(
                PlanStep(
                    step_id=f"{prefix}_show_desktop",
                    description="Minimize all windows to show Desktop",
                    request=ActionRequest(
                        action="show_desktop",
                        parameters={"settle_seconds": 0.5},
                    ),
                )
            )

        elif intent.intent_type == "navigate":
            submit_id = f"{prefix}_navigate_exact"
            if submit_id in completed or f"{prefix}_go" in completed:
                return []
            url = _normalize_url(intent.value or "")
            browser = intent.parameters.get("browser")
            nav_params: dict[str, Any] = {"url": url, "settle_seconds": 3.5}
            if isinstance(browser, str) and browser.strip():
                nav_params["browser"] = browser.strip()

            steps.extend(
                [
                    PlanStep(
                        step_id=f"{prefix}_focus_bar",
                        description="Focus address bar",
                        request=ActionRequest(
                            action="hotkey",
                            parameters={"keys": ["ctrl", "l"], "settle_seconds": 0.2},
                        ),
                    ),
                    PlanStep(
                        step_id=f"{prefix}_select_all",
                        description="Select address bar contents",
                        request=ActionRequest(
                            action="hotkey",
                            parameters={"keys": ["ctrl", "a"], "settle_seconds": 0.1},
                        ),
                    ),
                    PlanStep(
                        step_id=f"{prefix}_clear_bar",
                        description="Clear address bar contents",
                        request=ActionRequest(
                            action="hotkey",
                            parameters={"keys": ["backspace"], "settle_seconds": 0.1},
                        ),
                    ),
                    PlanStep(
                        step_id=f"{prefix}_type_url",
                        description=f"Type exact URL {url}",
                        request=ActionRequest(
                            action="type_text",
                            parameters={
                                "text": url,
                                "press_enter": False,
                                "settle_seconds": 0.2,
                            },
                        ),
                    ),
                    PlanStep(
                        step_id=f"{prefix}_wait_typing",
                        description="Wait for URL typing to complete",
                        request=ActionRequest(
                            action="wait_for",
                            parameters={"condition": "typing_complete", "seconds": 0.3},
                        ),
                    ),
                    PlanStep(
                        step_id=f"{prefix}_dismiss_autocomplete",
                        description="Dismiss autocomplete suggestions",
                        request=ActionRequest(
                            action="hotkey",
                            parameters={"keys": ["esc"], "settle_seconds": 0.2},
                        ),
                    ),
                    PlanStep(
                        step_id=f"{prefix}_verify_url",
                        description=f"Verify address bar contains {url}",
                        request=ActionRequest(
                            action="wait_for",
                            target={"text": "Address and search bar", "element_type": "input"},
                            parameters={
                                "condition": "element_value_equals",
                                "expected_text": url,
                                "timeout_seconds": 2.0,
                                "poll_interval": 0.25,
                            },
                        ),
                    ),
                    PlanStep(
                        step_id=submit_id,
                        description=f"Navigate to exact URL {url}",
                        request=ActionRequest(
                            action="navigate_url",
                            parameters=nav_params,
                            expected_outcome=ExpectedOutcome(kind="screen_changed"),
                        ),
                    ),
                ]
            )

        elif intent.intent_type == "navigate_url":
            url = _normalize_url(intent.value or "")
            browser = intent.parameters.get("browser")
            nav_params = {"url": url, "settle_seconds": 3.5}
            if isinstance(browser, str) and browser.strip():
                nav_params["browser"] = browser.strip()
            steps.append(
                PlanStep(
                    step_id=f"{prefix}_navigate_url",
                    description=f"Navigate to exact URL {url}",
                    request=ActionRequest(
                        action="navigate_url",
                        parameters=nav_params,
                        expected_outcome=ExpectedOutcome(kind="screen_changed"),
                    ),
                )
            )

        elif intent.intent_type == "search":
            if f"{prefix}_submit" in completed:
                return []
            query = intent.value or ""
            hint_labels = (
                (intent.target, *_SEARCH_FIELD_HINTS)
                if intent.target
                else _SEARCH_FIELD_HINTS
            )
            locate_id = f"{prefix}_locate_search"

            # Check if a direct input or clickable search button is visible on screen
            target = (
                None
                if locate_id in failed
                else _find_visible_target(screen_context, hint_labels)
            )

            if target is not None and target.get("element_type") in ("input", "text_editor"):
                steps.append(
                    PlanStep(
                        step_id=f"{prefix}_submit",
                        description=f"Search for {query}",
                        request=ActionRequest(
                            action="type_text",
                            target=target,
                            parameters={
                                "text": query,
                                "press_enter": True,
                                "settle_seconds": 3.5,
                            },
                            expected_outcome=ExpectedOutcome(
                                kind="text_present",
                                expected_value=query,
                            ),
                        ),
                    )
                )
            else:
                if target is not None:
                    steps.append(
                        PlanStep(
                            step_id=locate_id,
                            description="Locate search field",
                            request=ActionRequest(
                                action="click",
                                target=target,
                                parameters={"settle_seconds": 0.6},
                            ),
                        )
                    )
                else:
                    steps.append(
                        PlanStep(
                            step_id=locate_id,
                            description="Locate search field via '/' shortcut",
                            request=ActionRequest(
                                action="press_key",
                                parameters={"key": "/", "settle_seconds": 0.8},
                            ),
                        )
                    )

                steps.append(
                    PlanStep(
                        step_id=f"{prefix}_submit",
                        description=f"Search for {query}",
                        request=ActionRequest(
                            action="type_text",
                            parameters={
                                "text": query,
                                "press_enter": True,
                                "settle_seconds": 3.5,
                            },
                            expected_outcome=ExpectedOutcome(
                                kind="text_present",
                                expected_value=query,
                            ),
                        ),
                    )
                )

        elif intent.intent_type in ("click", "double_click"):
            click_id = f"{prefix}_{intent.intent_type}"
            target_text = intent.target or ""
            explicit_scope = intent.parameters.get("scope")
            is_desktop_task = (
                explicit_scope == "desktop_icons"
                or (explicit_scope is None and "desktop" in self.parsed_task.goal.casefold())
            )

            if is_desktop_task and not self._desktop_shown(task_state):
                steps.append(
                    PlanStep(
                        step_id=f"{prefix}_show_desktop",
                        description="Minimize all windows to show Desktop",
                        request=ActionRequest(
                            action="show_desktop",
                            parameters={"settle_seconds": 0.5},
                        ),
                    )
                )

            target_dict: dict[str, Any] = {"text": target_text}
            if "element_type" in intent.parameters:
                target_dict["element_type"] = intent.parameters["element_type"]
            else:
                target_dict["element_type"] = None
            if explicit_scope is not None:
                target_dict["scope"] = explicit_scope
            elif is_desktop_task:
                target_dict["scope"] = "desktop_icons"

            # Fall back to OCR if accessibility previously failed and OCR sees the text
            if (
                click_id in failed
                and _has_ocr_text(screen_context, target_text)
            ):
                target_dict = {"text": target_text, "source": "ocr"}

            steps.append(
                PlanStep(
                    step_id=click_id,
                    description=f"{intent.intent_type} {target_text}",
                    request=ActionRequest(
                        action=intent.intent_type,
                        target=target_dict,
                        parameters={"settle_seconds": 1.0},
                        expected_outcome=ExpectedOutcome(kind="screen_changed"),
                    ),
                )
            )

        elif intent.intent_type == "type_text":
            target_dict = (
                {"text": intent.target, "element_type": "input"}
                if intent.target
                else None
            )
            steps.append(
                PlanStep(
                    step_id=f"{prefix}_type",
                    description=f"Type {intent.value}",
                    request=ActionRequest(
                        action="type_text",
                        target=target_dict,
                        parameters={
                            "text": intent.value,
                            "press_enter": intent.parameters.get("press_enter", False),
                            "settle_seconds": 0.5,
                        },
                    ),
                )
            )

        elif intent.intent_type == "press_key":
            steps.append(
                PlanStep(
                    step_id=f"{prefix}_key",
                    description=f"Press key {intent.value}",
                    request=ActionRequest(
                        action="press_key",
                        parameters={"key": intent.value, "settle_seconds": 0.5},
                    ),
                )
            )

        elif intent.intent_type == "hotkey":
            raw_keys = intent.parameters.get("keys") or intent.value
            keys = normalize_hotkey_keys(raw_keys)
            settle = 3.0 if keys == ["enter"] and index > 0 else 0.3
            steps.append(
                PlanStep(
                    step_id=f"{prefix}_hotkey",
                    description=f"Press hotkey {' + '.join(keys)}",
                    request=ActionRequest(
                        action="hotkey",
                        parameters={"keys": keys, "settle_seconds": settle},
                    ),
                )
            )

        elif intent.intent_type == "wait_for":
            condition = intent.parameters.get("condition") or intent.value or "idle"
            wait_params: dict[str, Any] = {"condition": condition}
            for param_key in ("seconds", "timeout_seconds", "poll_interval", "expected_text"):
                if param_key in intent.parameters and intent.parameters[param_key] is not None:
                    wait_params[param_key] = intent.parameters[param_key]

            target_dict = {"text": intent.target} if intent.target else None
            steps.append(
                PlanStep(
                    step_id=f"{prefix}_wait_for",
                    description=f"Wait for {condition}",
                    request=ActionRequest(
                        action="wait_for",
                        target=target_dict,
                        parameters=wait_params,
                    ),
                )
            )

        elif intent.intent_type == "scroll":
            direction = intent.parameters.get("direction", "down")
            amount = intent.parameters.get("amount", 3)
            axis = "horizontal" if direction in ("left", "right") else "vertical"
            signed_amount = amount if direction in ("up", "right") else -amount
            steps.append(
                PlanStep(
                    step_id=f"{prefix}_scroll",
                    description=f"Scroll {direction} by {amount}",
                    request=ActionRequest(
                        action="scroll",
                        parameters={
                            "axis": axis,
                            "amount": signed_amount,
                            "settle_seconds": 0.5,
                        },
                    ),
                )
            )

        elif intent.intent_type == "window_state":
            state = intent.parameters.get("state", "activate")
            if state == "activate":
                req = ActionRequest(
                    action="activate_window",
                    target={"title": intent.target},
                )
            else:
                req = ActionRequest(
                    action="set_window_state",
                    target={"title": intent.target},
                    parameters={"state": state},
                )
            steps.append(
                PlanStep(
                    step_id=f"{prefix}_window",
                    description=f"Set window '{intent.target}' to {state}",
                    request=req,
                )
            )

        return [step for step in steps if step.step_id not in completed]

    def plan_next_batch(
        self,
        task_state: TaskState,
        screen_context: dict[str, Any],
        batch_size: int = 3,
    ) -> PlannerDecision:
        """Build the next grounded batch of ActionRequests from remaining intents."""
        pending_steps: list[PlanStep] = []

        for idx, intent in enumerate(self.parsed_task.intents):
            for step in self._expand_intent(idx, intent, task_state, screen_context):
                if step.request.action == "show_desktop" and any(
                    existing.request.action == "show_desktop" for existing in pending_steps
                ):
                    continue
                pending_steps.append(step)
            if len(pending_steps) >= batch_size:
                break

        if not pending_steps:
            return PlannerDecision(
                done=True,
                reason="All parsed intents completed.",
            )

        return PlannerDecision(
            done=False,
            steps=pending_steps[:batch_size],
        )

from __future__ import annotations

import json
from typing import Any, Optional

from src.agent.agent_loop import PlanStep, PlannerDecision, TaskState
from src.perception.ui_structurer import build_structured_ui_with_lookup
from src.planner.batch_planner import _normalize_url
from src.planner.groq_client import GroqLLMClient
from src.planner.task_parser import (
    ALLOWED_SCROLL_AXES,
    ALLOWED_WINDOW_STATES,
    LLMClient,
    SHARED_ACTION_RULES,
    _extract_json_object,
    normalize_hotkey_keys,
    normalize_key_name,
    validate_positive_or_non_negative_numbers,
)
from src.safety.action_policy import (
    AUTO_ALLOWED_ACTIONS,
    CONFIRMATION_REQUIRED_ACTIONS,
)
from src.tools.controller import find_element
from src.verification.action_request import ActionRequest, ExpectedOutcome

_EXCLUDED_PLANNER_ACTIONS = {"launch_application", "click_and_observe", "drag"}
ALLOWED_UI_ACTIONS = tuple(
    sorted((AUTO_ALLOWED_ACTIONS | CONFIRMATION_REQUIRED_ACTIONS) - _EXCLUDED_PLANNER_ACTIONS)
)


def _summarize_recent_history(task_state: TaskState, limit: int = 4) -> list[dict[str, Any]]:
    recent = task_state.history[-limit:] if limit > 0 else task_state.history
    summary: list[dict[str, Any]] = []
    for entry in recent:
        item: dict[str, Any] = {
            "action": entry.get("action"),
            "description": entry.get("description"),
            "status": entry.get("step_status"),
        }
        if entry.get("step_status") != "succeeded":
            exec_info = entry.get("execution")
            if isinstance(exec_info, dict) and exec_info.get("reason"):
                item["reason"] = exec_info["reason"]
            ver_info = entry.get("verification")
            if isinstance(ver_info, dict) and ver_info.get("reason"):
                item["reason"] = ver_info["reason"]
        summary.append(item)
    return summary


def build_ui_reasoning_prompt(
    goal: str,
    structured_ui: dict[str, Any],
    recent_history: list[dict[str, Any]],
    *,
    batch_size: int = 5,
) -> tuple[str, str]:
    """Construct compact system and user prompts for closed-loop Stage 4 LLM UI reasoning."""
    system_prompt = (
        "You are Aura's closed-loop UI reasoner. Given goal, recent_history, and current_ui "
        "(missing is_enabled means enabled; missing is_focused means unfocused), emit strict JSON:\n"
        '{"done":false,"done_after_batch":false,"reason":"...",'
        '"steps":[{"description":"...","action":"<allowed>","target":{},"parameters":{}}]}\n'
        f"Allowed actions: {', '.join(ALLOWED_UI_ACTIONS)}.\n"
        "Batching & Rules:\n"
        f"- Emit up to {batch_size} sequential steps ONLY on the current static screen (e.g. type_text into a visible input + press_key, or hotkey + hotkey).\n"
        "- Never batch steps after a UI-changing action (open_application, activate_window, show_desktop, navigate_url, or click on a non-input control); emit 1 step so Aura re-observes.\n"
        "- For visible input controls (Edit/Document/ComboBox), prefer 1 atomic type_text step with target={\"element_id\":\"element_X\"} instead of separate click + type_text.\n"
        "- Cite only element_id, automation_id, or text from current_ui.elements (or source=\"ocr\" from supplementary_ocr); skip is_enabled=false.\n"
        "- Submitting a search (type_text or press_key Enter) only expands/shows results — it does NOT select, open, or play a result. Re-observe results and click the target item or its action button (e.g. Play/Open) instead.\n"
        "- Prefer mouse navigation & selection (click, double_click, hover, and scroll with target) over keyboard arrow keys when browsing search results/dropdowns: hover over the target row if needed to reveal row Play/Open buttons, scroll inside the results area if off-screen, and click/double_click the result or Play button.\n"
        "- Set done=true & steps=[] only when current_ui/history confirm the full goal is achieved, OR done_after_batch=true only on the final action button click.\n"
        + SHARED_ACTION_RULES
    )

    payload = {
        "goal": goal,
        "recent_history": recent_history,
        "current_ui": structured_ui,
    }
    user_prompt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return system_prompt, user_prompt


def _is_enter_submission(action: str, params: dict[str, Any]) -> bool:
    if action == "press_key":
        return str(params.get("key", "")).strip().casefold() in ("enter", "return")
    if action == "hotkey":
        keys = params.get("keys") or []
        return any(str(k).strip().casefold() in ("enter", "return") for k in keys)
    return False


def _default_expected_outcome(
    action: str,
    params: Optional[dict[str, Any]] = None,
) -> Optional[ExpectedOutcome]:
    if action in (
        "open_application",
        "activate_window",
        "click",
        "double_click",
        "type_text",
        "navigate_url",
    ):
        return ExpectedOutcome(kind="screen_changed")
    if params and _is_enter_submission(action, params):
        return ExpectedOutcome(kind="screen_changed")
    return None


def _should_reobserve_after_step(step: PlanStep) -> bool:
    """Return True when executing this step likely transitions screens/controls."""
    action = step.request.action
    if action in ("open_application", "activate_window", "show_desktop", "navigate_url", "hover"):
        return True
    if action in ("click", "double_click"):
        elem_type = (step.request.target or {}).get("element_type")
        return elem_type not in ("input", "text_editor", "dropdown")
    if action == "type_text" and step.request.parameters.get("press_enter"):
        return True
    if _is_enter_submission(action, step.request.parameters):
        return True
    return False


def _allows_done_after_batch(step: PlanStep) -> bool:
    """Only allow skipping final re-observation on explicit terminal interactions."""
    action = step.request.action
    if action in (
        "open_application",
        "activate_window",
        "show_desktop",
        "navigate_url",
        "type_text",
        "arrow_up",
        "arrow_down",
    ):
        return False
    if _is_enter_submission(action, step.request.parameters):
        return False
    return True


def _resolve_target_from_context(
    raw_target: Any,
    element_lookup: dict[str, dict[str, Any]],
    screen_context: dict[str, Any],
    *,
    action: str,
) -> Optional[dict[str, Any]]:
    if raw_target is None:
        return None
    if isinstance(raw_target, str):
        stripped = raw_target.strip()
        if not stripped:
            return None
        return {"title": stripped} if action in ("activate_window", "set_window_state") else {"text": stripped}
    if not isinstance(raw_target, dict):
        raise ValueError(f"{action} target must be an object.")

    target = dict(raw_target)
    if not target.get("element_id") and isinstance(target.get("id"), str) and target["id"].strip():
        target["element_id"] = target.pop("id").strip()
    if not target.get("text") and isinstance(target.get("name"), str) and target["name"].strip():
        target["text"] = target.pop("name").strip()

    element_id = target.get("element_id")
    if isinstance(element_id, str) and element_id.strip():
        element_id = element_id.strip()
        target["element_id"] = element_id
        matched = element_lookup.get(element_id) or find_element(screen_context, element_id)

        attrs = matched.get("attributes") or {}
        if attrs.get("enabled") is False:
            raise ValueError(f"Selected element '{element_id}' is disabled.")

        if not target.get("text") and matched.get("text"):
            target["text"] = matched["text"]
        if not target.get("element_type") and matched.get("element_type"):
            target["element_type"] = matched["element_type"]
        if not target.get("automation_id") and attrs.get("automation_id"):
            target["automation_id"] = attrs["automation_id"]
        if not target.get("bounds") and isinstance(matched.get("bounds"), dict):
            target["bounds"] = dict(matched["bounds"])
        return target

    automation_id = target.get("automation_id")
    if isinstance(automation_id, str) and automation_id.strip():
        target["automation_id"] = automation_id.strip()

    return target


def _validate_step(
    raw_step: Any,
    step_id: str,
    element_lookup: dict[str, dict[str, Any]],
    screen_context: dict[str, Any],
) -> PlanStep:
    if not isinstance(raw_step, dict):
        raise ValueError("Planned step must be an object.")

    raw_action = raw_step.get("action")
    if not isinstance(raw_action, str) or not raw_action.strip():
        raise ValueError("Planned step requires an action string.")

    action = raw_action.strip().casefold()
    if action not in ALLOWED_UI_ACTIONS:
        raise ValueError(f"Unsupported planned action: {action}")

    description = raw_step.get("description")
    if not isinstance(description, str) or not description.strip():
        description = f"Execute {action}"
    description = description.strip()

    params = raw_step.get("parameters", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("Planned step parameters must be an object.")
    params = dict(params)

    target = _resolve_target_from_context(
        raw_step.get("target"),
        element_lookup,
        screen_context,
        action=action,
    )

    if action == "open_application":
        app = (
            params.get("application")
            or params.get("app")
            or params.get("name")
            or params.get("target")
            or raw_step.get("application")
            or raw_step.get("app")
            or (target or {}).get("application")
            or (target or {}).get("text")
            or (target or {}).get("name")
            or (target or {}).get("title")
        )
        if not isinstance(app, str) or not app.strip():
            raise ValueError("open_application requires parameters.application.")
        params["application"] = app.strip()
        params.setdefault("settle_seconds", 1.5)
        target = None

    elif action == "activate_window":
        title = (
            (target or {}).get("title")
            or (target or {}).get("text")
            or (target or {}).get("name")
            or params.get("title")
            or params.get("application")
            or params.get("name")
        )
        if not isinstance(title, str) or not title.strip():
            raise ValueError("activate_window requires target.title.")
        target = {"title": title.strip()}

    elif action == "set_window_state":
        title = (
            (target or {}).get("title")
            or (target or {}).get("text")
            or (target or {}).get("name")
            or params.get("title")
            or params.get("application")
            or params.get("name")
        )
        state = params.get("state", "activate")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("set_window_state requires target.title.")
        if not isinstance(state, str) or state.casefold() not in ALLOWED_WINDOW_STATES:
            raise ValueError("Invalid window state.")
        target = {"title": title.strip()}
        params["state"] = state.casefold()

    elif action == "show_desktop":
        target = None
        params.setdefault("settle_seconds", 0.5)

    elif action == "navigate_url":
        url = params.get("url") or (target or {}).get("text")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("navigate_url requires parameters.url.")
        params["url"] = _normalize_url(url)
        params.setdefault("settle_seconds", 3.0)
        target = None

    elif action in ("click", "double_click"):
        if not target:
            raise ValueError(f"{action} requires a target.")
        params.setdefault("settle_seconds", 0.6 if action == "click" else 1.0)

    elif action == "hover":
        if not target:
            raise ValueError("hover requires a target.")
        params.setdefault("settle_seconds", 0.4)

    elif action == "type_text":
        text = params.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("type_text requires parameters.text.")
        press_enter = params.get("press_enter", False)
        if not isinstance(press_enter, bool):
            raise ValueError("type_text parameters.press_enter must be a boolean.")
        params["press_enter"] = press_enter
        params.setdefault("settle_seconds", 0.8)

    elif action == "press_key":
        key = params.get("key") or (target or {}).get("text")
        params["key"] = normalize_key_name(key)
        if "presses" in params and params["presses"] is not None:
            presses = params["presses"]
            if isinstance(presses, bool) or not isinstance(presses, int) or presses <= 0:
                raise ValueError("press_key parameters.presses must be a positive integer.")
        params.setdefault("settle_seconds", 0.3)
        target = None

    elif action in ("arrow_up", "arrow_down"):
        presses = params.get("presses", 1)
        if isinstance(presses, bool) or not isinstance(presses, int) or presses <= 0:
            raise ValueError(f"{action} parameters.presses must be a positive integer.")
        params["presses"] = presses
        params.setdefault("settle_seconds", 0.3)
        target = None

    elif action == "hotkey":
        raw_keys = params.get("keys")
        params["keys"] = normalize_hotkey_keys(raw_keys)
        params.setdefault("settle_seconds", 0.3)
        target = None

    elif action == "scroll":
        axis = params.get("axis", "vertical")
        if not isinstance(axis, str) or axis.casefold() not in ALLOWED_SCROLL_AXES:
            raise ValueError("scroll axis must be vertical or horizontal.")
        amount = params.get("amount", -3)
        if isinstance(amount, bool) or not isinstance(amount, int) or amount == 0:
            raise ValueError("scroll amount must be a non-zero integer.")
        params["axis"] = axis.casefold()
        params["amount"] = amount
        params.setdefault("settle_seconds", 0.5)

    elif action == "wait_for":
        condition = params.get("condition", "delay")
        if not isinstance(condition, str) or not condition.strip():
            raise ValueError("wait_for requires parameters.condition.")
        params["condition"] = condition.strip().casefold()
        validate_positive_or_non_negative_numbers(params, "wait_for.parameters")

    request = ActionRequest(
        action=action,
        target=target,
        parameters=params,
        expected_outcome=_default_expected_outcome(action, params),
    )
    return PlanStep(
        step_id=step_id,
        description=description,
        request=request,
    )


class UIPlanner:
    """
    Stage 4 & Stage 6 closed-loop LLM planner driven by filtered foreground
    UI Automation structure (plus supplementary OCR when UIA is sparse).
    """

    def __init__(
        self,
        llm_client: Optional[LLMClient] = None,
        *,
        max_elements: int = 45,
    ):
        self.llm_client = llm_client if llm_client is not None else GroqLLMClient()
        self.max_elements = max_elements

    def plan_next_batch(
        self,
        task_state: TaskState,
        screen_context: dict[str, Any],
        batch_size: int = 5,
    ) -> PlannerDecision:
        """Reason over current structured UI + history and emit the next grounded steps."""
        structured_ui, element_lookup = build_structured_ui_with_lookup(
            screen_context,
            max_elements=self.max_elements,
            open_windows=screen_context.get("open_windows"),
            goal=task_state.goal,
        )

        recent_history = _summarize_recent_history(task_state)
        system_prompt, user_prompt = build_ui_reasoning_prompt(
            task_state.goal,
            structured_ui,
            recent_history,
            batch_size=batch_size,
        )

        raw_response = self.llm_client.generate_json(system_prompt, user_prompt)
        payload = _extract_json_object(raw_response)

        done = payload.get("done", False)
        if not isinstance(done, bool):
            raise ValueError("UI planner 'done' field must be a boolean.")

        done_after_batch = payload.get("done_after_batch", False)
        if not isinstance(done_after_batch, bool):
            raise ValueError("UI planner 'done_after_batch' field must be a boolean.")

        reason = payload.get("reason", "")
        if reason is None:
            reason = ""
        if not isinstance(reason, str):
            raise ValueError("UI planner 'reason' field must be a string.")
        reason = reason.strip()

        if done:
            return PlannerDecision(done=True, reason=reason or "Goal completed.")

        raw_steps = payload.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValueError("UI planner must return non-empty 'steps' when done is false.")

        batch_num = task_state.batch_number + 1
        candidate_steps = raw_steps[:batch_size]
        validated_steps: list[PlanStep] = []
        truncated = False

        for idx, raw_step in enumerate(candidate_steps, start=1):
            action_label = (
                str(raw_step.get("action", "step")).strip().casefold()
                if isinstance(raw_step, dict)
                else "step"
            )
            step_id = f"b{batch_num}_s{idx}_{action_label}"
            step = _validate_step(raw_step, step_id, element_lookup, screen_context)
            validated_steps.append(step)
            if idx < len(candidate_steps) and _should_reobserve_after_step(step):
                truncated = True
                break

        can_finish_after_batch = (
            done_after_batch
            and not truncated
            and bool(validated_steps)
            and _allows_done_after_batch(validated_steps[-1])
        )

        return PlannerDecision(
            done=False,
            steps=validated_steps,
            reason=reason,
            done_after_batch=can_finish_after_batch,
        )

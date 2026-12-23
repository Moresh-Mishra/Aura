import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from src.planner.groq_client import GroqLLMClient

ALLOWED_INTENT_TYPES = (
    "open_app",
    "show_desktop",
    "navigate",
    "navigate_url",
    "search",
    "click",
    "double_click",
    "type_text",
    "press_key",
    "hotkey",
    "wait_for",
    "scroll",
    "window_state",
)

ALLOWED_WINDOW_STATES = ("activate", "minimize", "maximize", "restore")
ALLOWED_SCROLL_DIRECTIONS = ("up", "down", "left", "right")
ALLOWED_SCROLL_AXES = ("vertical", "horizontal")

SHARED_ACTION_RULES = (
    "- show_desktop: minimize all windows to reveal the Desktop (emit FIRST before clicking icons on the Desktop; never use alt+tab).\n"
    "- navigate_url: parameters.url = exact HTTP(S) URL (e.g. \"https://github.com/\").\n"
    "- click / double_click: target = UI element (use parameters.scope=\"desktop_icons\" for Desktop folders/files).\n"
    "- hover: target = UI element to move mouse over (reveals hover-only buttons/menus).\n"
    "- type_text: parameters = {\"text\": \"...\", \"press_enter\": false} (optional target for input control).\n"
    "- press_key: parameters.key = key name (e.g. \"enter\", \"up\", \"down\", \"left\", \"right\").\n"
    "- hotkey: parameters.keys = key or combination list (e.g. [\"ctrl\", \"l\"], [\"esc\"], [\"enter\"]).\n"
    "- wait_for: parameters = {\"condition\": \"typing_complete|element_value_equals|element_present|text_present|page_load|delay\", \"seconds\": 1.0}.\n"
    "- scroll: parameters = {\"axis\": \"vertical|horizontal\", \"amount\": -3} (optional target to scroll inside a list/dropdown).\n"
    "- window_state / activate_window / set_window_state: target.title = window title, parameters.state in activate|minimize|maximize|restore."
)

def validate_positive_or_non_negative_numbers(params: dict[str, Any], prefix: str = "parameters") -> None:
    """Validate optional wait_for timing parameters."""
    for num_field, allow_zero in (
        ("seconds", True),
        ("timeout_seconds", False),
        ("poll_interval", False),
    ):
        if num_field in params and params[num_field] is not None:
            num_val = params[num_field]
            if (
                isinstance(num_val, bool)
                or not isinstance(num_val, (int, float))
                or (num_val < 0 if allow_zero else num_val <= 0)
            ):
                raise ValueError(f"{prefix}.{num_field} is invalid.")
_KEY_ALIASES = {
    "control": "ctrl",
    "return": "enter",
    "escape": "esc",
    "arrow_up": "up",
    "arrow up": "up",
    "arrowup": "up",
    "up_arrow": "up",
    "up arrow": "up",
    "arrow_down": "down",
    "arrow down": "down",
    "arrowdown": "down",
    "down_arrow": "down",
    "down arrow": "down",
    "arrow_left": "left",
    "arrow left": "left",
    "arrowleft": "left",
    "left_arrow": "left",
    "arrow_right": "right",
    "arrow right": "right",
    "arrowright": "right",
    "right_arrow": "right",
}
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def normalize_key_name(raw_key: Any) -> str:
    """Normalize a single key name or arrow/modifier alias into a PyAutoGUI key name."""
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise ValueError("Key name must be a non-empty string.")
    cleaned = " ".join(raw_key.strip().split()).casefold()
    return _KEY_ALIASES.get(cleaned, cleaned)


def normalize_hotkey_keys(raw_keys: Any) -> list[str]:
    """Normalize key names or combinations (e.g. 'CTRL+L', 'ESC', 'ENTER') to PyAutoGUI keys."""
    if isinstance(raw_keys, str):
        parts = [part.strip() for part in raw_keys.split("+") if part.strip()]
    elif isinstance(raw_keys, (list, tuple)):
        parts = []
        for item in raw_keys:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("All hotkey values must be non-empty strings.")
            parts.extend(part.strip() for part in item.split("+") if part.strip())
    else:
        raise ValueError("Hotkey keys must be a key string or a list of key strings.")

    if not parts:
        raise ValueError("At least one hotkey key is required.")

    return [normalize_key_name(part) for part in parts]


@dataclass(frozen=True)
class TaskIntent:
    """Normalized high-level user intent produced by task parsing."""

    intent_type: str
    target: Optional[str] = None
    value: Optional[str] = None
    parameters: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.intent_type not in ALLOWED_INTENT_TYPES:
            raise ValueError(f"Unsupported intent_type: {self.intent_type}")
        if self.target is not None and not isinstance(self.target, str):
            raise TypeError("target must be a string or None.")
        if self.value is not None and not isinstance(self.value, str):
            raise TypeError("value must be a string or None.")
        if not isinstance(self.parameters, dict):
            raise TypeError("parameters must be a dict.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.intent_type,
            "target": self.target,
            "value": self.value,
            "parameters": dict(self.parameters),
        }


@dataclass(frozen=True)
class ParsedTask:
    """Validated structured task representation passed to the planner."""

    goal: str
    intents: list[TaskIntent]
    success_criteria: list[str] = field(default_factory=list)

    def __post_init__(self):
        if not isinstance(self.goal, str) or not self.goal.strip():
            raise ValueError("goal must be a non-empty string.")
        if not isinstance(self.intents, list) or not self.intents:
            raise ValueError("intents must be a non-empty list.")
        for intent in self.intents:
            if not isinstance(intent, TaskIntent):
                raise TypeError("All intents must be TaskIntent objects.")
        if not isinstance(self.success_criteria, list) or not all(
            isinstance(item, str) for item in self.success_criteria
        ):
            raise TypeError("success_criteria must be a list of strings.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "intents": [intent.to_dict() for intent in self.intents],
            "success_criteria": list(self.success_criteria),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


class LLMClient(Protocol):
    """Minimal interface for an LLM backend returning structured JSON text."""

    def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        """Generate a JSON response matching the task parser schema."""
        ...


def build_task_parser_prompt(user_goal: str) -> tuple[str, str]:
    """Construct the system and user prompts for LLM-based intent normalization."""
    if not isinstance(user_goal, str) or not user_goal.strip():
        raise ValueError("user_goal must be a non-empty string.")

    system_prompt = (
        "You are Aura's task parser. Convert the user's natural-language request "
        "into strictly valid JSON with NO markdown or extra prose.\n"
        "Output schema:\n"
        "{\n"
        '  "goal": "<cleaned user goal>",\n'
        '  "intents": [\n'
        '    {"type": "<intent_type>", "target": "<optional>", "value": "<optional>", "parameters": {}}\n'
        "  ],\n"
        '  "success_criteria": ["<observable expected text or outcome>"]\n'
        "}\n"
        f"Allowed intent types: {', '.join(ALLOWED_INTENT_TYPES)}.\n"
        "Rules:\n"
        "- Emit high-level intents only (never raw coordinates or OS/kernel commands).\n"
        "- open_app: target = installed application name only (NEVER use open_app for folders or files on the Desktop).\n"
        "- navigate / search: use url for navigate or query for search.\n"
        + SHARED_ACTION_RULES
    )
    user_prompt = f"User request: {user_goal.strip()}"
    return system_prompt, user_prompt


def _extract_json_object(raw_response: str) -> dict[str, Any]:
    """Parse a JSON object from an LLM response, stripping optional code fences."""
    if not isinstance(raw_response, str) or not raw_response.strip():
        raise ValueError("LLM response is empty.")

    cleaned = _CODE_FENCE_RE.sub("", raw_response.strip()).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON from task parser: {error}") from error

    if not isinstance(parsed, dict):
        raise ValueError("Parsed task JSON must be an object.")

    return parsed


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")
    return value.strip()


def _optional_str(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    stripped = value.strip()
    return stripped if stripped else None


def _validate_intent(raw_intent: Any, index: int) -> TaskIntent:
    """Validate and normalize a single intent dictionary."""
    if not isinstance(raw_intent, dict):
        raise ValueError(f"Intent at index {index} must be an object.")

    intent_type = _require_non_empty_str(
        raw_intent.get("type"),
        f"intents[{index}].type",
    ).casefold()

    if intent_type not in ALLOWED_INTENT_TYPES:
        raise ValueError(
            f"Unsupported intent type at index {index}: {intent_type}"
        )

    params = raw_intent.get("parameters", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError(f"intents[{index}].parameters must be an object.")
    params = dict(params)

    target = _optional_str(raw_intent.get("target"), f"intents[{index}].target")
    value = _optional_str(raw_intent.get("value"), f"intents[{index}].value")

    # Normalize common LLM field aliases (e.g., url/query/text/key -> value)
    if intent_type == "open_app":
        target = _require_non_empty_str(
            target or value or params.get("application"),
            f"intents[{index}].target",
        )
        value = None

    elif intent_type == "show_desktop":
        target = None
        value = None

    elif intent_type in ("navigate", "navigate_url"):
        value = _require_non_empty_str(
            value or raw_intent.get("url") or params.get("url") or target,
            f"intents[{index}].value",
        )
        target = None

    elif intent_type == "search":
        value = _require_non_empty_str(
            value or raw_intent.get("query") or params.get("query"),
            f"intents[{index}].value",
        )

    elif intent_type in ("click", "double_click"):
        target = _require_non_empty_str(target, f"intents[{index}].target")
        element_type = params.get("element_type")
        if element_type is not None and (
            not isinstance(element_type, str) or not element_type.strip()
        ):
            raise ValueError(f"intents[{index}].parameters.element_type is invalid.")
        scope = params.get("scope") if params.get("scope") is not None else raw_intent.get("scope")
        if scope is not None:
            if not isinstance(scope, str) or not scope.strip():
                raise ValueError(f"intents[{index}].parameters.scope is invalid.")
            params["scope"] = scope.strip()

    elif intent_type == "type_text":
        value = _require_non_empty_str(
            value or raw_intent.get("text") or params.get("text"),
            f"intents[{index}].value",
        )
        press_enter = params.get("press_enter", False)
        if not isinstance(press_enter, bool):
            raise ValueError(f"intents[{index}].parameters.press_enter must be bool.")

    elif intent_type == "press_key":
        raw_key = _require_non_empty_str(
            value or raw_intent.get("key") or params.get("key"),
            f"intents[{index}].value",
        )
        value = normalize_key_name(raw_key)

    elif intent_type == "hotkey":
        raw_keys = (
            params.get("keys")
            if params.get("keys") is not None
            else (raw_intent.get("keys") if raw_intent.get("keys") is not None else value)
        )
        try:
            normalized_keys = normalize_hotkey_keys(raw_keys)
        except ValueError as error:
            raise ValueError(f"intents[{index}]: {error}") from error
        params["keys"] = normalized_keys
        value = "+".join(normalized_keys)

    elif intent_type == "wait_for":
        condition = _require_non_empty_str(
            value or raw_intent.get("condition") or params.get("condition"),
            f"intents[{index}].value",
        ).casefold()
        value = condition
        params["condition"] = condition

        validate_positive_or_non_negative_numbers(params, f"intents[{index}].parameters")

    elif intent_type == "scroll":
        direction = params.get("direction", "down")
        if not isinstance(direction, str) or direction.casefold() not in ALLOWED_SCROLL_DIRECTIONS:
            raise ValueError(f"intents[{index}].parameters.direction is invalid.")
        amount = params.get("amount", 3)
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise ValueError(f"intents[{index}].parameters.amount must be a positive int.")
        params["direction"] = direction.casefold()
        params["amount"] = amount

    elif intent_type == "window_state":
        target = _require_non_empty_str(target, f"intents[{index}].target")
        state = params.get("state", "activate")
        if not isinstance(state, str) or state.casefold() not in ALLOWED_WINDOW_STATES:
            raise ValueError(f"intents[{index}].parameters.state is invalid.")
        params["state"] = state.casefold()

    return TaskIntent(
        intent_type=intent_type,
        target=target,
        value=value,
        parameters=params,
    )


def validate_parsed_task(
    payload: dict[str, Any],
    fallback_goal: Optional[str] = None,
) -> ParsedTask:
    """Validate and normalize a decoded JSON payload into a ParsedTask."""
    if not isinstance(payload, dict):
        raise ValueError("Task payload must be a dictionary.")

    raw_goal = payload.get("goal") or fallback_goal
    goal = _require_non_empty_str(raw_goal, "goal")

    raw_intents = payload.get("intents")
    if not isinstance(raw_intents, list) or not raw_intents:
        raise ValueError("intents must be a non-empty list.")

    intents = [
        _validate_intent(raw_intent, idx)
        for idx, raw_intent in enumerate(raw_intents)
    ]

    raw_criteria = payload.get("success_criteria", [])
    if raw_criteria is None:
        raw_criteria = []
    if not isinstance(raw_criteria, list) or not all(
        isinstance(item, str) and item.strip() for item in raw_criteria
    ):
        raise ValueError("success_criteria must be a list of non-empty strings.")

    return ParsedTask(
        goal=goal,
        intents=intents,
        success_criteria=[item.strip() for item in raw_criteria],
    )


def parse_task_json(raw_json: str, fallback_goal: Optional[str] = None) -> ParsedTask:
    """Parse and validate a raw JSON string into a ParsedTask."""
    payload = _extract_json_object(raw_json)
    return validate_parsed_task(payload, fallback_goal=fallback_goal)


def parse_task(user_goal: str, llm_client: LLMClient) -> ParsedTask:
    """Use an LLMClient to parse a natural-language goal into a validated ParsedTask."""
    system_prompt, user_prompt = build_task_parser_prompt(user_goal)
    raw_response = llm_client.generate_json(system_prompt, user_prompt)
    return parse_task_json(raw_response, fallback_goal=user_goal)


if __name__ == "__main__":
    goal = "Open Brave and search GitHub for Aura."
    try:
        client: LLMClient = GroqLLMClient()
        print(f"Using Groq model: {client.model}")
    except ValueError as error:
        print(f"Groq unavailable ({error}); using offline stub for demo.")

        class _ExampleLLMClient:
            """Offline stub simulating an LLM returning normalized task JSON."""

            def generate_json(self, system_prompt: str, user_prompt: str) -> str:
                return json.dumps(
                    {
                        "goal": goal,
                        "intents": [
                            {"type": "open_app", "target": "brave"},
                            {"type": "navigate", "value": "https://github.com"},
                            {"type": "search", "value": "Aura"},
                        ],
                        "success_criteria": ["Aura"],
                    }
                )

        client = _ExampleLLMClient()

    parsed = parse_task(goal, client)
    print(parsed.to_json())

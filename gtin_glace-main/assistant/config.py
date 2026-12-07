import os
import re
from dataclasses import dataclass
from pathlib import Path


DEFAULT_MODEL = "gemini-3.8-flash"
FREE_MODELS = {DEFAULT_MODEL, "gemini-3.1-flash-lite"}
TEXT_FLASH_MODEL = re.compile(r"gemini-\d+(?:\.\d+)?-flash(?:-lite)?")


def enabled(name, default=False):
    return os.getenv(name, str(default)).strip().lower() in {"true", "1"}


def number(name, default, low, high):
    try:
        value = int(os.getenv(f"GLACE_ASSISTANT_{name}", default))
    except ValueError:
        return default
    return value if low <= value <= high else default


@dataclass(frozen=True)
class Settings:
    enabled: bool
    key: str
    model: str
    free_tier_confirmed: bool
    free_models: frozenset[str]
    session_rpm: int
    session_rpd: int
    global_rpm: int
    global_rpd: int
    timeout: int
    message_chars: int
    history_turns: int
    output_tokens: int
    quota_path: Path

    @classmethod
    def from_env(cls, instance_path):
        additional = os.getenv("GLACE_ASSISTANT_FREE_MODELS", "").split(",")
        models = FREE_MODELS | {
            model.strip() for model in additional if TEXT_FLASH_MODEL.fullmatch(model.strip())
        }
        return cls(
            enabled("GLACE_ASSISTANT_ENABLED", True),
            os.getenv("GEMINI_API_KEY", "").strip(),
            os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip(),
            enabled("GLACE_ASSISTANT_FREE_TIER_CONFIRMED"),
            frozenset(models),
            number("SESSION_RPM", 2, 1, 60),
            number("SESSION_RPD", 12, 1, 5000),
            number("GLOBAL_RPM", 4, 1, 60),
            number("GLOBAL_RPD", 30, 1, 5000),
            number("TIMEOUT_SECONDS", 35, 5, 90),
            number("MESSAGE_CHARS", 800, 100, 1500),
            number("HISTORY_TURNS", 4, 1, 6),
            number("OUTPUT_TOKENS", 850, 256, 1600),
            Path(instance_path) / "assistant-quota.sqlite3",
        )

    @property
    def unavailable(self):
        if not self.enabled:
            return "disabled"
        if not self.key:
            return "missing_key"
        if not self.free_tier_confirmed:
            return "free_tier"
        if self.model not in self.free_models:
            return "model"
        return None

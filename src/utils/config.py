import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

import yaml
from dotenv import load_dotenv


load_dotenv()


def load_settings() -> Dict[str, Any]:
    """Load YAML settings with env overrides."""
    settings_path = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"
    with settings_path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data


def env_or_default(env_key: str, default: Any) -> Any:
    """Read env value with fallback."""
    return os.getenv(env_key, default)


def resolve_env_or_value(value_or_env_key: Optional[str]) -> Optional[str]:
    """
    If value_or_env_key matches an existing environment variable name, return its value.
    Otherwise, treat it as a literal value (so users can put the actual secret/url directly in YAML).

    Note: If the value contains "://" (like URLs), it's treated as a literal value, not an env var name.
    Short/lowercase strings (e.g. "admin", "test", "true") are treated as literals unless they
    look like conventional env var names (UPPER_CASE with digits/underscores).
    """
    if not value_or_env_key:
        return None

    # 如果值包含 "://"（如 URI/URL），直接返回，不当作环境变量名
    if "://" in value_or_env_key:
        return value_or_env_key

    # 只将符合环境变量命名规范的字符串（大写字母+数字+下划线）当作环境变量名
    # 避免短字面量（如 "admin"、"test"、"true"）被误当作环境变量名
    if re.match(r"^[A-Z_][A-Z0-9_]*$", value_or_env_key):
        env_val = os.getenv(value_or_env_key)
        if env_val is not None:
            return env_val

    return value_or_env_key


def resolve_config_value(env_key: Optional[str] = None, literal_value: Optional[str] = None) -> Optional[str]:
    """
    Resolve a config value that may be provided as:
    - an environment variable key (env_key), and/or
    - a literal value (literal_value).
    
    Behavior:
    - If env_key is a URL/URI (contains "://"), treat it as literal and return it.
    - If env_key is an env var name and exists, return its value.
    - If env_key looks like an env var name but is NOT set, fall back to literal_value (if provided).
    - If literal_value is not provided, fall back to resolve_env_or_value(env_key) so existing configs like
      api_key_env: "sk-..." continue to work.
    """
    if env_key:
        resolved = resolve_env_or_value(env_key)
        # env_key is likely an env-var name but missing; resolved will equal env_key in that case
        if (
            resolved == env_key
            and "://" not in env_key
            and os.getenv(env_key) is None
            and literal_value
        ):
            return resolve_env_or_value(literal_value)
        return resolved
    return resolve_env_or_value(literal_value)


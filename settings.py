"""Validated settings shared by the GUI and the existing command-line bot."""

import os
import sys
from pathlib import Path

from configuration import DEFAULTS, FIRST_RUN_FALLBACK_MODELS, SYSTEM_PROMPT, FIELDS, normalize, read_config, invalidate_tokens, env_content
from configuration import saved_provider_key
from paths import data_dir
from reply_rules import upgrade_generated_prompt


def load_settings(root: Path | None = None) -> tuple[dict[str, str], str]:
    root = root or data_dir()
    env_path = root / ".env"
    first_run = not env_path.exists()
    values = read_config(env_path)
    values = {**DEFAULTS, **values}
    if first_run:
        values["AI_FALLBACK_MODELS"] = FIRST_RUN_FALLBACK_MODELS
    prompt_path = root / "prompt.txt"
    prompt = prompt_path.read_text(encoding="utf-8-sig") if prompt_path.exists() else SYSTEM_PROMPT
    return values, prompt


def load_settings_with_errors(root: Path | None = None) -> tuple[dict[str, str], str, list[str]]:
    """Load settings for GUI startup without crashing on unreadable/corrupt files."""
    root = root or data_dir()
    errors: list[str] = []
    env_path = root / ".env"
    first_run = not env_path.exists()
    try:
        raw_values = read_config(env_path)
    except (UnicodeError, OSError):
        raw_values = {}
        errors.append("Не удалось прочитать файл .env (повреждена кодировка UTF-8 или нет доступа). Исправьте файл или сохраните настройки заново.")
    values = {**DEFAULTS, **raw_values}
    if first_run:
        values["AI_FALLBACK_MODELS"] = FIRST_RUN_FALLBACK_MODELS
    prompt_path = root / "prompt.txt"
    try:
        prompt = prompt_path.read_text(encoding="utf-8-sig") if prompt_path.exists() else SYSTEM_PROMPT
    except (UnicodeError, OSError):
        prompt = SYSTEM_PROMPT
        errors.append("Не удалось прочитать файл prompt.txt (повреждена кодировка UTF-8 или нет доступа). Исправьте файл или сохраните промпт заново.")
    return values, prompt, errors


def save_settings(values: dict[str, str], prompt: str, root: Path | None = None, *,
                  allow_incomplete: bool = False, sections=("connection", "behavior"),
                  invalidate_auth: bool = True) -> None:
    root = root or data_dir()
    previous = read_config(root / ".env")
    clean = dict(previous)
    for name, _label in (FIELDS if "connection" in sections else ()):
        value = values.get(name, DEFAULTS.get(name, ""))
        if name == "AI_API_KEY" and not value.strip():
            value = saved_provider_key(previous, clean['AI_BASE_URL'])
            if not value and previous.get(name):
                raise ValueError('Адрес провайдера изменился. Введите API-ключ для нового адреса.')
        clean[name] = "" if allow_incomplete and not value.strip() else normalize(name, value)
    prompt = upgrade_generated_prompt(prompt.strip())
    if "behavior" in sections and len(prompt) > 20000:
        raise ValueError("Промпт должен содержать не более 20000 символов.")

    root.mkdir(parents=True, exist_ok=True)
    env_path = root / ".env"
    env_tmp = root / ".env.tmp"
    prompt_path = root / "prompt.txt"
    prompt_tmp = root / "prompt.tmp"
    content = env_content(clean)
    if "connection" in sections:
        env_tmp.write_text(content, encoding="utf-8")
        os.replace(env_tmp, env_path)
        if sys.platform != "win32":
            env_path.chmod(0o600)
        if invalidate_auth:
            invalidate_tokens(root, previous, clean)
    if "behavior" in sections:
        prompt_tmp.write_text(prompt + "\n", encoding="utf-8")
        os.replace(prompt_tmp, prompt_path)

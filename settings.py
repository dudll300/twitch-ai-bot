"""Validated settings shared by the GUI and the existing command-line bot."""

import os
import sys
import tempfile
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
                  invalidate_auth: bool = True, recover_unreadable: bool = False) -> None:
    root = root or data_dir()
    try:
        previous = read_config(root / ".env") if "connection" in sections else {}
    except UnicodeError:
        if not recover_unreadable:
            raise ValueError("Файл .env не читается. Исправьте его или явно сохраните настройки подключения заново.")
        previous = {}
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
    prompt_path = root / "prompt.txt"
    targets = []
    if "connection" in sections:
        targets.append((env_path, env_content(clean).encode("utf-8")))
    if "behavior" in sections:
        targets.append((prompt_path, (prompt + "\n").encode("utf-8")))

    # Read and stage everything before the first replacement. Preserve unreadable
    # originals separately for an explicit recovery, without overwriting a backup.
    staged, originals, replaced = {}, {}, []
    try:
        for path, content in targets:
            original = path.read_bytes() if path.exists() else None
            originals[path] = original
            if original is not None:
                try:
                    original.decode("utf-8-sig")
                except UnicodeError:
                    if not recover_unreadable:
                        raise ValueError(f"Файл {path.name} не читается. Исправьте его или явно сохраните раздел заново.")
                    backup = path.with_name(path.name + ".recovery.bak")
                    counter = 1
                    while True:
                        try:
                            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                            with os.fdopen(os.open(backup, flags, 0o600), "wb") as output:
                                output.write(original)
                            break
                        except FileExistsError:
                            backup = path.with_name(path.name + f".recovery.{counter}.bak")
                            counter += 1
            with tempfile.NamedTemporaryFile(dir=root, prefix=".settings-", delete=False) as output:
                staged[path] = Path(output.name)
                output.write(content)
        for path, _ in targets:
            os.replace(staged[path], path)
            replaced.append(path)
        if "connection" in sections and sys.platform != "win32":
            env_path.chmod(0o600)
    except Exception:
        for path in reversed(replaced):
            original = originals[path]
            if original is None:
                path.unlink(missing_ok=True)
            else:
                with tempfile.NamedTemporaryFile(dir=root, prefix=".settings-rollback-", delete=False) as output:
                    rollback = Path(output.name)
                    output.write(original)
                try:
                    os.replace(rollback, path)
                finally:
                    rollback.unlink(missing_ok=True)
        raise
    finally:
        for path in staged.values():
            path.unlink(missing_ok=True)
    if "connection" in sections and invalidate_auth:
        invalidate_tokens(root, previous, clean)

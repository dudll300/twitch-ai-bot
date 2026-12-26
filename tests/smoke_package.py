"""Check the native packaged GUI and its worker without network access."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import plistlib
import struct
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DEFAULT_EXE = (
    ROOT / "dist" / "TwitchAIBot.exe" if sys.platform == "win32" else
    ROOT / "dist" / "TwitchAIBot.app" / "Contents" / "MacOS" / "TwitchAIBot"
    if sys.platform == "darwin" else ROOT / "dist" / "TwitchAIBot" / "TwitchAIBot"
)
EXE = Path(os.environ.get("TWITCH_AI_TEST_EXE", str(DEFAULT_EXE))).resolve()
VALID_ENV = (
    "TWITCH_CHANNEL=streamer\nTWITCH_BOT_NAME=helper_bot\n"
    "TWITCH_CLIENT_ID=client123\nAI_BASE_URL=https://ai.starimg.ru/v1\n"
    "AI_API_KEY=sk-test\nAI_MODEL=deepseek-v4-pro\n"
)
VALID_PROFILES = json.dumps({
    "version": 1,
    "profiles": [
        {"login": "viewer", "user_id": "123", "prompt": "Personal instruction", "enabled": True},
    ],
})


def _smoke_env(temporary: str) -> tuple[dict[str, str], Path]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("TWITCH_", "AI_"))
    }
    if sys.platform == "win32":
        env["APPDATA"] = temporary
        data = Path(temporary) / "TwitchAIBot"
    elif sys.platform == "darwin":
        env["HOME"] = temporary
        data = Path(temporary) / "Library" / "Application Support" / "TwitchAIBot"
    else:
        env["HOME"] = temporary
        env["XDG_CONFIG_HOME"] = str(Path(temporary) / ".config")
        data = Path(temporary) / ".config" / "TwitchAIBot"
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    # Launch from an unrelated directory: resources must come from the
    # bundle and writable settings from the native user-data location.
    env.pop("PYTHONPATH", None)
    return env, data


def _write_valid_fixture(temporary: str) -> tuple[dict[str, str], Path, Path]:
    env, data = _smoke_env(temporary)
    data.mkdir(parents=True, exist_ok=True)
    (data / ".env").write_text(VALID_ENV, encoding="utf-8")
    (data / "profiles.json").write_text(VALID_PROFILES, encoding="utf-8")
    return env, data, Path(temporary) / "worker.log"


def _launch(temporary: str, env: dict[str, str], *arguments: str, capture_output: bool = False):
    return subprocess.run(
        [str(EXE), *arguments],
        env=env,
        cwd=temporary,
        capture_output=capture_output,
        timeout=60,
    )


def check_native_icon() -> None:
    if sys.platform == "darwin":
        contents = EXE.parent.parent
        with (contents / "Info.plist").open("rb") as stream:
            metadata = plistlib.load(stream)
        from version import VERSION
        assert metadata["CFBundleShortVersionString"] == VERSION
        icon = contents / "Resources" / metadata["CFBundleIconFile"]
        assert icon.read_bytes() == (ROOT / "assets" / "app.icns").read_bytes()
        return
    if sys.platform != "win32":
        return
    # PyInstaller's Windows dependencies include pefile. Verify the actual PE
    # resources, not just a nonempty window icon (which could be Python's icon).
    import pefile

    source = (ROOT / "assets" / "app.ico").read_bytes()
    count = struct.unpack_from("<H", source, 4)[0]
    expected = set()
    for index in range(count):
        length, offset = struct.unpack_from("<II", source, 6 + index * 16 + 8)
        expected.add(source[offset:offset + length])
    with pefile.PE(str(EXE)) as image:
        actual = set()
        for resource in image.DIRECTORY_ENTRY_RESOURCE.entries:
            if resource.id == 3:  # RT_ICON
                for icon in resource.directory.entries:
                    for language in icon.directory.entries:
                        data = language.data.struct
                        actual.add(image.get_data(data.OffsetToData, data.Size))
        assert expected <= actual, "Executable is missing the application's icon resources"


def _check_missing_config() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        env, _ = _smoke_env(temporary)
        log_path = Path(temporary) / "worker.log"
        missing = _launch(temporary, env, "--bot", str(log_path))
        assert missing.returncode == 1, missing.returncode
        startup = log_path.read_text(encoding="utf-8")
        assert "Укажите ваш канал Twitch" in startup
        assert "APP_BUILD version=" in startup and "log_timezone=UTC" in startup
        metadata = ROOT / "build-info.json"
        if metadata.exists():
            assert "commit=" + json.loads(metadata.read_text(encoding="utf-8"))["commit"] in startup


def _check_worker_ready() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        env, data, log_path = _write_valid_fixture(temporary)
        ready = _launch(temporary, env, "--bot", str(log_path), "--self-test")
        assert ready.returncode == 0, (ready.returncode, log_path.read_text(encoding="utf-8"))
        assert "WORKER_READY" in log_path.read_text(encoding="utf-8")
        assert (data / "memory.json").exists()


def _check_pipe_subprocess() -> None:
    # Windowed PyInstaller has no Python stdout object; verify inherited pipe.
    with tempfile.TemporaryDirectory() as temporary:
        env, _, log_path = _write_valid_fixture(temporary)
        piped = _launch(temporary, env, "--bot", str(log_path), "--pipe", "--self-test", capture_output=True)
        assert piped.returncode == 0, piped.stderr.decode("utf-8", errors="replace")
        assert b"WORKER_READY" in piped.stdout


def _check_damaged_dictionary() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        env, data, log_path = _write_valid_fixture(temporary)
        dictionary = data / "local-context.json"
        dictionary.write_text("{ damaged dictionary", encoding="utf-8")
        degraded = _launch(temporary, env, "--bot", str(log_path), "--self-test")
        assert degraded.returncode == 0, (degraded.returncode, log_path.read_text(encoding="utf-8"))
        startup = log_path.read_text(encoding="utf-8")
        assert "WORKER_READY" in startup
        assert "Локальный контекст" in startup
        assert dictionary.read_text(encoding="utf-8") == "{ damaged dictionary"


def _check_invalid_profiles() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        env, data, log_path = _write_valid_fixture(temporary)
        (data / "profiles.json").write_text("broken", encoding="utf-8")
        invalid = _launch(temporary, env, "--bot", str(log_path), "--self-test")
        assert invalid.returncode == 1
        assert "profiles.json" in log_path.read_text(encoding="utf-8")


def _check_invalid_profiles_pipe() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        env, data, log_path = _write_valid_fixture(temporary)
        (data / "profiles.json").write_text("broken", encoding="utf-8")
        invalid_pipe = _launch(temporary, env, "--bot", str(log_path), "--pipe", "--self-test", capture_output=True)
        assert invalid_pipe.returncode == 1
        assert "profiles.json" in invalid_pipe.stdout.decode("utf-8")


def _check_gui() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        env, _, _ = _write_valid_fixture(temporary)
        gui = _launch(temporary, env, "--self-test-gui")
        assert gui.returncode == 0, f"GUI check failed with code {gui.returncode}"


def _check_pipe_qprocess() -> None:
    # Also verify the inherited pipe through the GUI's actual QProcess API.
    from PySide6.QtCore import QCoreApplication, QProcess, QProcessEnvironment

    with tempfile.TemporaryDirectory() as temporary:
        env, _, log_path = _write_valid_fixture(temporary)
        _application = QCoreApplication.instance() or QCoreApplication([])
        process = QProcess()
        environment = QProcessEnvironment()
        for key, value in env.items():
            environment.insert(key, value)
        process.setProcessEnvironment(environment)
        process.setWorkingDirectory(temporary)
        process.setProcessChannelMode(QProcess.MergedChannels)
        process.start(str(EXE), ["--bot", str(log_path), "--pipe", "--self-test"])
        assert process.waitForFinished(30000), process.errorString()
        assert process.exitCode() == 0
        assert b"WORKER_READY" in bytes(process.readAllStandardOutput())


def main() -> None:
    check_native_icon()
    checks = (
        _check_missing_config,
        _check_worker_ready,
        _check_pipe_subprocess,
        _check_damaged_dictionary,
        _check_invalid_profiles,
        _check_invalid_profiles_pipe,
        _check_gui,
    )
    workers = max(1, int(os.environ.get("TWITCH_AI_SMOKE_WORKERS", "2")))
    if workers == 1:
        for check in checks:
            check()
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(check) for check in checks]
            for future in futures:
                future.result()
    _check_pipe_qprocess()
    print("Packaged GUI and worker started successfully.")


if __name__ == "__main__":
    main()

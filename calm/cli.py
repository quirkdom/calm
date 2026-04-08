from __future__ import annotations

import argparse
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from calm.config import load_calm_cli_config
from calm.platform_support import ensure_supported_runtime
from calm.service import (
    LOG_DIR,
    ManagedService,
    debug_enabled,
    debug_log,
    find_custom_service,
    find_homebrew_service,
    install_service,
    managed_service_status,
    start_service,
    stop_service,
    uninstall_service,
)

DANGEROUS_TOKENS = {
    "rm",
    "mkfs",
    "dd",
    "shutdown",
    "reboot",
    "poweroff",
    "killall",
    "chmod",
    "chown",
    ">",
    ">>",
}
DAEMON_ACTIONS = ("install", "uninstall", "start", "stop", "offload")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="calm",
        description="[C]alm [A]nswers via (local) [L]anguage [M]odels. \
        calm is a CLI tool that answers simple questions using a local language model. \
        calm runs and communicates with the calmd LM server daemon.",
    )
    parser.add_argument(
        "-y", "--yolo", action="store_true", help="run command automatically"
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="allow dangerous commands; with -d stop, force shutdown",
    )
    parser.add_argument(
        "-c", "--command", action="store_true", help="force command output"
    )
    parser.add_argument(
        "-a", "--analysis", action="store_true", help="force analysis/answer output"
    )
    parser.add_argument(
        "-d",
        "--daemon",
        choices=DAEMON_ACTIONS,
        metavar="ACTION",
        help="manage calmd: install, uninstall, start, stop, offload",
    )
    parser.add_argument("query", nargs="?", help="question or task")
    return parser.parse_args()


def detect_stdin() -> str | None:
    if sys.stdin.isatty():
        return None
    data = sys.stdin.read()
    return data if data.strip() else None


def read_last_history_command() -> str | None:
    commands = read_recent_history_commands(limit=1)
    return commands[0] if commands else None


def read_recent_history_commands(limit: int = 5) -> list[str]:
    if limit <= 0:
        return []

    for path, parser in _history_sources():
        commands = _read_commands_from_history(path, parser, limit=limit)
        if commands:
            return commands
    return []


def format_history_context(limit: int = 5) -> str | None:
    commands = read_recent_history_commands(limit=limit)
    if not commands:
        return None

    parts = [f"Last Command:\n{commands[0]}"]
    if len(commands) > 1:
        recent = "\n".join(
            f"{index}. {command}" for index, command in enumerate(commands, 1)
        )
        parts.append(f"Last {len(commands)} Commands:\n{recent}")
    return "\n\n".join(parts)


def _history_sources() -> list[tuple[Path, Callable[[str], str | None]]]:
    shell_path = os.environ.get("SHELL", "")
    home = Path.home()
    shell_name = os.path.basename(shell_path)

    sources = {
        "zsh": (home / ".zsh_history", _parse_zsh_history),
        "bash": (home / ".bash_history", _parse_bash_history),
        "fish": (
            home / ".local" / "share" / "fish" / "fish_history",
            _parse_fish_history,
        ),
    }

    ordered: list[tuple[Path, Callable[[str], str | None]]] = []
    preferred = sources.get(shell_name)
    if preferred is not None:
        ordered.append(preferred)

    for name, source in sources.items():
        if name != shell_name:
            ordered.append(source)

    existing = [(path, parser) for path, parser in ordered if path.exists()]
    existing.sort(
        key=lambda item: (
            item[0] != (preferred[0] if preferred is not None else None),
            -item[0].stat().st_mtime,
        ),
    )
    return existing


def _read_commands_from_history(
    path: Path,
    parser: Callable[[str], str | None],
    limit: int,
) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    commands: list[str] = []
    for line in reversed(lines):
        cmd = parser(line)
        if cmd:
            normalized = _normalize_command(cmd)
            if not normalized or _looks_like_calm_invocation(normalized):
                continue
            commands.append(normalized)
            if len(commands) >= limit:
                break
    return commands


def _normalize_command(command: str) -> str:
    return " ".join(command.split())


def _tokenize_shell(command: str) -> list[str]:
    # A robust shell-like tokenizer that handles unbalanced quotes by treating
    # the rest of the string as part of the last token.
    tokens = []
    current = []
    quote = None
    escaped = False

    # Operators we care about for identifying command boundaries
    operators = {"|", ";", "&", ">", "<"}

    i = 0
    while i < len(command):
        char = command[i]
        if escaped:
            current.append(char)
            escaped = False
            i += 1
            continue

        if char == "\\":
            escaped = True
            i += 1
            continue

        if quote:
            if char == quote:
                quote = None
            else:
                current.append(char)
            i += 1
            continue

        if char in ("'", '"'):
            quote = char
            i += 1
            continue

        if char.isspace():
            if current:
                tokens.append("".join(current))
                current = []
            i += 1
            continue

        if char in operators:
            if current:
                tokens.append("".join(current))
                current = []

            # Check for two-char operators
            if i + 1 < len(command) and command[i : i + 2] in {"&&", "||", ">>", "<<"}:
                tokens.append(command[i : i + 2])
                i += 2
            else:
                tokens.append(char)
                i += 1
            continue

        current.append(char)
        i += 1

    if current:
        tokens.append("".join(current))
    return tokens


def _is_calm_command(tokens: list[str]) -> bool:
    # Skip environment variables and sudo
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if "=" in token and not token.startswith(("/", "./")):
            idx += 1
            continue
        if token == "sudo":
            idx += 1
            continue
        break

    if idx >= len(tokens):
        return False

    cmd_path = tokens[idx]
    cmd = os.path.basename(cmd_path)

    if cmd in ("calm", "calmd"):
        return True

    # python -m calm
    if (cmd == "python" or cmd.startswith("python")) and idx + 2 < len(tokens):
        if tokens[idx + 1] == "-m" and os.path.basename(tokens[idx + 2]) in (
            "calm",
            "calmd",
        ):
            return True

    # Check for other wrappers: uv run, uv tool run, uvx, pipx run
    is_wrapper = False
    start_search = -1

    if cmd == "uvx":
        is_wrapper = True
        start_search = idx + 1
    elif cmd == "pipx" and idx + 1 < len(tokens) and tokens[idx + 1] == "run":
        is_wrapper = True
        start_search = idx + 2
    elif cmd == "uv" and idx + 1 < len(tokens):
        if tokens[idx + 1] == "run":
            is_wrapper = True
            start_search = idx + 2
        elif (
            tokens[idx + 1] == "tool"
            and idx + 2 < len(tokens)
            and tokens[idx + 2] == "run"
        ):
            is_wrapper = True
            start_search = idx + 3

    if is_wrapper:
        for i in range(start_search, len(tokens)):
            if os.path.basename(tokens[i]) in ("calm", "calmd"):
                return True

    return False


def _looks_like_calm_invocation(command: str) -> bool:
    tokens = _tokenize_shell(command)
    if not tokens:
        return False

    # Split tokens into separate commands by shell operators
    commands = []
    current_cmd = []
    for token in tokens:
        if token in {"|", ";", "&&", "||"}:
            if current_cmd:
                commands.append(current_cmd)
                current_cmd = []
        else:
            current_cmd.append(token)
    if current_cmd:
        commands.append(current_cmd)

    for cmd_tokens in commands:
        if _is_calm_command(cmd_tokens):
            return True
    return False


def _parse_bash_history(line: str) -> str | None:
    text = line.strip()
    if text.startswith("#") and text[1:].isdigit():
        return None
    return text or None


def _parse_zsh_history(line: str) -> str | None:
    line = line.strip()
    if not line:
        return None
    if line.startswith(":") and ";" in line:
        return line.split(";", 1)[1].strip() or None
    return line


def _parse_fish_history(line: str) -> str | None:
    line = line.strip()
    prefix = "- cmd:"
    if not line.startswith(prefix):
        return None
    return _decode_fish_history_command(line[len(prefix) :].lstrip())


def _decode_fish_history_command(command: str) -> str | None:
    if not command:
        return None

    decoded: list[str] = []
    index = 0
    while index < len(command):
        char = command[index]
        if char != "\\":
            decoded.append(char)
            index += 1
            continue

        index += 1
        if index >= len(command):
            decoded.append("\\")
            break

        escaped = command[index]
        if escaped == "n":
            decoded.append("\n")
        elif escaped == "\\":
            decoded.append("\\")
        else:
            decoded.append(escaped)
        index += 1

    text = "".join(decoded).strip()
    return text or None


def make_request(payload: dict, ensure_running: bool = True) -> dict:
    config = load_calm_cli_config()
    if ensure_running:
        ensure_daemon_running()

    preflight_health = _check_daemon_health()
    if (
        debug_enabled()
        and preflight_health is not None
        and preflight_health.get("model_status") == "offloaded"
    ):
        return _make_request_with_reload_trace(payload, config)

    return _perform_request(payload, config)


def _perform_request(payload: dict, config) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(str(config.socket_path))
        client.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        data = _recv_line(client)

    return json.loads(data)


def _recv_line(client: socket.socket) -> str:
    chunks = []
    while True:
        chunk = client.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


def is_dangerous(command: str) -> bool:
    # Conservative static check for obvious destructive operations.
    try:
        tokens = shlex.split(command)
    except ValueError:
        return True

    token_set = set(tokens)
    if token_set.intersection(DANGEROUS_TOKENS):
        return True
    if any(
        token.startswith("/") and token in {"/", "/etc", "/usr", "/bin", "/sbin"}
        for token in tokens
    ):
        return True
    return False


def copy_to_clipboard(text: str) -> bool:
    try:
        process = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE, close_fds=True)
        process.communicate(input=text.encode("utf-8"))
        return process.returncode == 0
    except OSError:
        return False


def edit_command(command: str) -> str | None:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    with tempfile.NamedTemporaryFile(suffix=".sh", mode="w+", delete=False) as tf:
        tf.write(command)
        tf.flush()
        temp_path = tf.name

    try:
        proc = subprocess.run(f"{editor} {shlex.quote(temp_path)}", shell=True)
        if proc.returncode == 0:
            return Path(temp_path).read_text(encoding="utf-8").strip()
        return None
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def execute_command(command: str) -> int:
    proc = subprocess.run(command, shell=True)
    return proc.returncode


def ensure_daemon_running() -> None:
    config = load_calm_cli_config()
    health = _check_daemon_health()
    if health and health.get("status") in ("ready", "warming_up"):
        return

    last_note = 0.0
    last_status = ""
    trace = _LoadTrace(trigger="startup") if debug_enabled() else None
    if health is None:
        startup_note = start_calmd(skip_warmup=True)
        print(f"waiting for calmd ({startup_note})...", file=sys.stderr)
        last_note = time.time()
        last_status = "starting"

    remaining_budget = config.wait_timeout_secs
    last_tick = time.monotonic()
    poll_interval: float | None = None
    while remaining_budget > 0:
        health = _check_daemon_health()
        if trace is not None:
            trace.observe(health)
        if health and health.get("status") in ("ready", "warming_up"):
            if trace is not None:
                debug_log(trace.finish(health))
            return
        if health and health.get("status") == "error":
            if trace is not None:
                debug_log(trace.finish(health))
            message = health.get("message", "calmd failed to initialize")
            raise RuntimeError(f"calmd failed to initialize: {message}")
        now = time.time()
        status = _format_daemon_wait_status(health)
        if now - last_note >= 5.0 or status != last_status:
            print(f"waiting for calmd ({status})...", file=sys.stderr)
            last_note = now
            last_status = status
        current_tick = time.monotonic()
        if not _download_in_progress(health):
            remaining_budget -= current_tick - last_tick
        last_tick = current_tick
        poll_interval = _next_startup_poll_interval(
            health,
            previous_interval=poll_interval,
        )
        time.sleep(poll_interval)

    raise RuntimeError(
        f"calmd not ready after {int(config.wait_timeout_secs)}s; "
        "model download time is excluded; use CALMD_WAIT_TIMEOUT_SECS or set `wait_timeout_secs` in config file to increase wait duration"
    )


def notify_if_daemon_offloaded() -> None:
    health = _check_daemon_health()
    if not health:
        return
    if health.get("status") != "ready":
        return
    if health.get("model_status") != "offloaded":
        return
    print("waking calmd (model was offloaded)...", file=sys.stderr)


def _check_daemon_health() -> dict | None:
    config = load_calm_cli_config()
    if not config.socket_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1.0)
            client.connect(str(config.socket_path))
            client.sendall((json.dumps({"mode": "health"}) + "\n").encode("utf-8"))
            raw = _recv_line(client)
        response = json.loads(raw)
        if isinstance(response, dict) and response.get("type") == "status":
            return response
        # Backward compatibility with older daemon versions.
        return {"status": "ready", "message": "connected"}
    except OSError:
        return None
    except json.JSONDecodeError:
        return {"status": "initializing", "message": "invalid health response"}


def _format_daemon_wait_status(health: dict | None) -> str:
    if not health:
        return "starting"

    message = health.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()

    return str(health.get("status", "starting"))


def _download_in_progress(health: dict | None) -> bool:
    if not health:
        return False
    return health.get("init_phase") == "downloading"


def _next_startup_poll_interval(
    health: dict | None,
    *,
    previous_interval: float | None,
) -> float:
    if _download_in_progress(health):
        return 0.5
    return max(0.05, previous_interval * 0.8) if previous_interval else 0.5


def _phase_from_health(health: dict | None) -> str | None:
    if not health:
        return None
    status = health.get("status")
    if status == "warming_up":
        return "warmup"
    init_phase = health.get("init_phase")
    if init_phase == "downloading":
        return "download"
    if init_phase == "loading_cached":
        return "load_cached"
    if init_phase == "loading_local":
        return "load_local"
    if init_phase == "initializing_model":
        return "init"
    return None


class _LoadTrace:
    def __init__(self, trigger: str) -> None:
        self.trigger = trigger
        self.started_at = time.monotonic()
        self.last_at = self.started_at
        self.last_phase: str | None = None
        self.phase_ms: dict[str, float] = {}

    def observe(self, health: dict | None) -> None:
        now = time.monotonic()
        if self.last_phase is not None:
            self.phase_ms[self.last_phase] = (
                self.phase_ms.get(self.last_phase, 0.0) + (now - self.last_at) * 1000
            )
        self.last_at = now
        self.last_phase = _phase_from_health(health)

    def finish(self, health: dict | None) -> str:
        self.observe(health)
        parts = [f"load_cycle trigger={self.trigger}"]
        for label in ("download", "load_cached", "load_local", "init", "warmup"):
            if label in self.phase_ms:
                parts.append(f"{label}_ms={int(self.phase_ms[label])}")
        total_ms = int((time.monotonic() - self.started_at) * 1000)
        parts.append(f"total_ms={total_ms}")
        if health is not None:
            parts.append(f"status={health.get('status', 'unknown')}")
        return " ".join(parts)


def _make_request_with_reload_trace(payload: dict, config) -> dict:
    result: dict[str, dict] = {}
    error: dict[str, Exception] = {}
    done = threading.Event()

    def _worker() -> None:
        try:
            result["response"] = _perform_request(payload, config)
        except Exception as exc:
            error["exc"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_worker, daemon=True)
    trace = _LoadTrace(trigger="reload_after_offload")
    thread.start()

    health = None
    for _ in range(25):
        health = _check_daemon_health()
        trace.observe(health)
        if _phase_from_health(health) is not None or done.is_set():
            break
        if done.wait(timeout=0.01):
            break

    poll_interval = 0.05
    while not done.wait(timeout=poll_interval):
        health = _check_daemon_health()
        trace.observe(health)
        poll_interval = _next_startup_poll_interval(
            health,
            previous_interval=poll_interval,
        )

    final_health = _check_daemon_health()
    debug_log(trace.finish(final_health))
    if "exc" in error:
        raise error["exc"]
    return result["response"]


def start_calmd(skip_warmup: bool = False) -> str:
    started_at = time.monotonic()
    if debug_enabled():
        debug_log(f"start_calmd entered skip_warmup={skip_warmup}")
    service = find_homebrew_service() or find_custom_service()
    if service is not None:
        if debug_enabled():
            trigger = (
                "auto-triggered query startup"
                if skip_warmup
                else "explicit managed startup"
            )
            debug_log(f"{trigger} selected service source={service.source}")
        status, message = start_service(skip_warmup=skip_warmup, service=service)
        if status == 0:
            startup_note = _startup_note_for_service(service, skip_warmup=skip_warmup)
            debug_log(
                f"managed start completed elapsed_ms={int((time.monotonic() - started_at) * 1000)}"
            )
            return startup_note
        print(
            f"warning: failed to start managed calmd ({message}); falling back",
            file=sys.stderr,
        )
        debug_log(f"managed start failed: {message}")

    # Launch daemon as detached background process using the same Python env.
    cmd = [sys.executable, "-m", "calmd"]
    if "CALMD_SOCKET" in os.environ:
        cmd.extend(["--socket", os.environ["CALMD_SOCKET"]])
    env = os.environ.copy()
    if skip_warmup:
        env["CALMD_SKIP_WARMUP"] = "1"

    debug_log(f"starting unmanaged calmd cmd={cmd!r} skip_warmup={skip_warmup}")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with (LOG_DIR / "calmd.stdout.log").open("ab") as stdout_log:
        with (LOG_DIR / "calmd.stderr.log").open("ab") as stderr_log:
            subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout_log,
                stderr=stderr_log,
                start_new_session=True,
                close_fds=True,
            )
    debug_log(
        f"unmanaged start launched cmd={cmd!r} elapsed_ms={int((time.monotonic() - started_at) * 1000)}"
    )
    return "starting via detached process"


def _startup_note_for_service(service: ManagedService, skip_warmup: bool) -> str:
    if service.source == "homebrew":
        return (
            "starting via Homebrew run"
            if skip_warmup
            else "starting via Homebrew service"
        )
    if service.source == "launchd":
        return "starting via LaunchAgent"
    return f"starting via {service.source}"


def daemon_is_running() -> bool:
    health = _check_daemon_health()
    return health is not None


def offload_daemon() -> int:
    if not daemon_is_running():
        print("calmd is not running", file=sys.stderr)
        return 0

    try:
        response = make_request(
            {"mode": "control", "action": "offload"}, ensure_running=False
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    message = response.get("message", "calmd offloaded")
    if response.get("status") == "error":
        print(f"error: {message}", file=sys.stderr)
        return 1
    print(message)
    return 0


def stop_unmanaged_daemon(force: bool) -> int:
    config = load_calm_cli_config()
    if not daemon_is_running():
        print("calmd is not running", file=sys.stderr)
        return 0

    if force:
        return _send_shutdown_request(force=True)

    status = _send_shutdown_request(force=False)
    if status != 0:
        return status

    deadline = time.time() + config.shutdown_timeout_secs
    while time.time() < deadline:
        if not daemon_is_running():
            print("calmd stopped")
            return 0
        time.sleep(0.05)

    print("calmd did not stop gracefully; forcing shutdown", file=sys.stderr)
    status = _send_shutdown_request(force=True)
    if status != 0:
        return status

    deadline = time.time() + 1.0
    while time.time() < deadline:
        if not daemon_is_running():
            print("calmd stopped")
            return 0
        time.sleep(0.05)

    print("error: calmd is still running after forced shutdown", file=sys.stderr)
    return 1


def terminate_daemon(force: bool) -> int:
    service, _loaded = managed_service_status()
    if service is not None:
        status, message = stop_service()
        if status != 0:
            print(f"error: {message}", file=sys.stderr)
            return 1
        print(message)
        return 0
    print(
        "error: custom calmd LaunchAgent is not installed; run `calm -d install` first",
        file=sys.stderr,
    )
    return 1


def _send_shutdown_request(force: bool) -> int:
    try:
        response = make_request(
            {"mode": "control", "action": "shutdown", "force": force},
            ensure_running=False,
        )
    except Exception as exc:
        if force and not daemon_is_running():
            print("calmd stopped")
            return 0
        print(f"error: {exc}", file=sys.stderr)
        return 1

    message = response.get("message", "calmd stopping")
    if response.get("status") == "error":
        print(f"error: {message}", file=sys.stderr)
        return 1
    print(message)
    return 0


def handle_daemon_action(action: str, force: bool) -> int:
    if action == "install":
        status, message = install_service()
        print(message, file=sys.stderr if status != 0 else sys.stdout)
        return status
    if action == "uninstall":
        status, message = uninstall_service()
        print(message, file=sys.stderr if status != 0 else sys.stdout)
        return status
    if action == "start":
        if find_homebrew_service() is not None:
            print(
                "error: homebrew service detected; use `brew services` instead",
                file=sys.stderr,
            )
            return 1
        service = find_custom_service()
        if service is None:
            print(
                "error: custom calmd LaunchAgent is not installed; run `calm -d install` first",
                file=sys.stderr,
            )
            return 1
        if daemon_is_running() and managed_service_status()[1] is False:
            print(
                "stopping unmanaged calmd before starting LaunchAgent-managed daemon",
                file=sys.stderr,
            )
            status = stop_unmanaged_daemon(force=force)
            if status != 0:
                return status
        status, message = start_service(skip_warmup=False, service=service)
        print(message, file=sys.stderr if status != 0 else sys.stdout)
        return status
    if action == "stop":
        return terminate_daemon(force=force)
    if action == "offload":
        return offload_daemon()
    print(f"error: unsupported daemon action: {action}", file=sys.stderr)
    return 1


def main() -> int:
    args = parse_args()
    if args.daemon and args.query:
        print("error: cannot combine query with -d/--daemon", file=sys.stderr)
        return 1
    if not args.daemon and not args.query:
        print("error: query is required", file=sys.stderr)
        return 1
    if not ensure_supported_runtime("calm"):
        return 1

    if args.daemon:
        return handle_daemon_action(args.daemon, force=args.force)

    stdin_text = detect_stdin()
    notify_if_daemon_offloaded()

    payload = {
        "query": args.query,
        "mode": "smart",
        "stdin": stdin_text,
        "history": format_history_context(limit=5),
        "shell": os.path.basename(os.environ.get("SHELL", "")) or "unknown",
        "cwd": os.getcwd(),
        "os_name": os.uname().sysname,
        "stdout_isatty": sys.stdout.isatty(),
        "force_command": args.command,
        "force_analysis": args.analysis,
    }

    try:
        response = make_request(payload)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if response.get("type") == "status":
        print(
            f"error: calmd status={response.get('status')}: {response.get('message', '')}",
            file=sys.stderr,
        )
        return 1

    res_type = response.get("type", "analysis")
    content = response.get("content", "").strip()

    if res_type == "analysis":
        if args.command:
            print(f"error: no command generated; analysis: {content}", file=sys.stderr)
            return 1
        print(content)
        return 0

    if res_type != "command":
        print("error: invalid daemon response type", file=sys.stderr)
        return 1

    if args.analysis:
        print(f"error: no analysis generated; command: {content}", file=sys.stderr)
        return 1

    if not content:
        print("error: empty command generated", file=sys.stderr)
        return 1

    # In a piped chain, we only want the clean output on stdout.
    print(content)

    runnable = bool(response.get("runnable", False))
    if not runnable:
        return 0

    safe = bool(response.get("safe", True))
    dangerous = is_dangerous(content)

    if (dangerous or not safe) and not args.force:
        reason = "dangerous" if dangerous else "potentially unsafe (flagged by model)"
        print(f"Refusing {reason} command without --force", file=sys.stderr)
        return 1

    should_run = args.yolo
    # Only prompt if stdout is a terminal (so we don't corrupt the pipe)
    # AND stdin is a terminal (so we can actually read the user's input).
    if not should_run and sys.stdout.isatty() and sys.stdin.isatty():
        try:
            answer = input("\nRun this command? [y/N/c/e] ").strip().lower()
            if answer in {"y", "yes"}:
                should_run = True
            elif answer in {"c", "copy"}:
                if copy_to_clipboard(content):
                    print("Command copied to clipboard.")
                else:
                    print("error: failed to copy to clipboard", file=sys.stderr)
                return 0
            elif answer in {"e", "edit"}:
                edited_content = edit_command(content)
                if edited_content:
                    content = edited_content
                    should_run = True
                else:
                    return 0
        except EOFError:
            pass

    if should_run:
        return execute_command(content)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

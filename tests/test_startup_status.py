from pathlib import Path

from calm import cli
from calm.config import DEFAULT_WAIT_TIMEOUT_SECS
from calmd.backend.model_resolver import resolve_load_target
from calmd.daemon import CalmdServer


def test_format_daemon_wait_status_prefers_message() -> None:
    assert (
        cli._format_daemon_wait_status(
            {"status": "initializing", "message": "downloading repo/model"}
        )
        == "downloading repo/model"
    )
    assert cli._format_daemon_wait_status({"status": "warming_up"}) == "warming_up"
    assert cli._format_daemon_wait_status(None) == "starting"


def test_health_response_includes_load_message(tmp_path: Path) -> None:
    server = CalmdServer(
        model_path="mlx-community/Qwen3.5-9B-OptiQ-4bit",
        socket_path=tmp_path / "calmd.sock",
    )
    server._loading = True
    server._load_message = "downloading mlx-community/Qwen3.5-9B-OptiQ-4bit"
    server._load_phase = "downloading"

    health = server._health_response()

    assert health["status"] == "initializing"
    assert health["message"] == "downloading mlx-community/Qwen3.5-9B-OptiQ-4bit"
    assert health["model_path"] == "mlx-community/Qwen3.5-9B-OptiQ-4bit"
    assert health["init_phase"] == "downloading"


def test_download_in_progress_uses_init_phase() -> None:
    assert cli._download_in_progress({"init_phase": "downloading"}) is True
    assert cli._download_in_progress({"init_phase": "loading_cached"}) is False
    assert cli._download_in_progress(None) is False


def test_next_startup_poll_interval_relaxes_during_download() -> None:
    assert (
        cli._next_startup_poll_interval(
            {"init_phase": "downloading"},
            previous_interval=None,
        )
        == 0.5
    )


def test_next_startup_poll_interval_decays_after_download() -> None:
    assert (
        cli._next_startup_poll_interval(
            {"init_phase": "loading_cached"},
            previous_interval=0.5,
        )
        == 0.4
    )


def test_next_startup_poll_interval_ramps_down_to_floor() -> None:
    interval = cli._next_startup_poll_interval(
        {"init_phase": "loading_cached"},
        previous_interval=None,
    )
    assert interval == 0.5

    for _ in range(20):
        interval = cli._next_startup_poll_interval(
            {"init_phase": "loading_cached"},
            previous_interval=interval,
        )

    assert interval == 0.05


def test_default_wait_timeout_is_shorter() -> None:
    assert DEFAULT_WAIT_TIMEOUT_SECS == 30


def test_phase_from_health_maps_client_visible_phases() -> None:
    assert cli._phase_from_health({"init_phase": "downloading"}) == "download"
    assert cli._phase_from_health({"init_phase": "loading_cached"}) == "load_cached"
    assert cli._phase_from_health({"init_phase": "loading_local"}) == "load_local"
    assert cli._phase_from_health({"init_phase": "initializing_model"}) == "init"
    assert cli._phase_from_health({"status": "warming_up"}) == "warmup"
    assert cli._phase_from_health({"status": "ready"}) is None


def test_load_trace_formats_coarse_phase_durations(monkeypatch) -> None:
    tick = {"now": 100.0}
    monkeypatch.setattr(cli.time, "monotonic", lambda: tick["now"])

    trace = cli._LoadTrace(trigger="reload_after_offload")
    trace.observe({"init_phase": "loading_cached"})
    tick["now"] += 1.2
    trace.observe({"init_phase": "initializing_model"})
    tick["now"] += 0.34
    message = trace.finish({"status": "ready"})

    assert "trigger=reload_after_offload" in message
    assert "load_cached_ms=1200" in message
    assert "init_ms=340" in message
    assert "status=ready" in message


def test_resolve_load_target_prefers_local_path(tmp_path: Path) -> None:
    model_dir = tmp_path / "model"
    model_dir.mkdir()

    target, message = resolve_load_target(str(model_dir))

    assert target == str(model_dir)
    assert message == "loading local model"


def test_resolve_load_target_prefers_cached_snapshot(monkeypatch) -> None:
    cached_path = Path("/tmp/hf-cache/model-snapshot")

    monkeypatch.setattr(
        "calmd.backend.model_resolver._hf_repo_to_path",
        lambda repo_id: cached_path,
    )

    target, message = resolve_load_target("mlx-community/Qwen3.5-9B-OptiQ-4bit")

    assert target == str(cached_path)
    assert message == "loading cached mlx-community/Qwen3.5-9B-OptiQ-4bit"


def test_resolve_load_target_reports_download_when_cache_miss(monkeypatch) -> None:
    monkeypatch.setattr(
        "calmd.backend.model_resolver._hf_repo_to_path",
        lambda repo_id: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )

    target, message = resolve_load_target("mlx-community/Qwen3.5-9B-OptiQ-4bit")

    assert target == "mlx-community/Qwen3.5-9B-OptiQ-4bit"
    assert message == "downloading mlx-community/Qwen3.5-9B-OptiQ-4bit"

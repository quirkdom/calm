from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from calmd.daemon import CalmdServer


class RecordingBackend:
    def __init__(self) -> None:
        self.thread_ids: list[int] = []
        self.last_metrics: dict[str, Any] = {}

    def _record_thread(self) -> None:
        self.thread_ids.append(threading.get_ident())

    def load_model(self, model_path: str) -> None:
        self._record_thread()

    def unload_model(self) -> None:
        self._record_thread()

    def build_base_state(self, system_prompt: str) -> dict[str, str]:
        self._record_thread()
        return {"system_prompt": system_prompt, "user_prompt": ""}

    def clone_state(self, state: dict[str, str]) -> dict[str, str]:
        self._record_thread()
        return dict(state)

    def prefill(self, state: dict[str, str], tokens: str) -> None:
        self._record_thread()
        state["user_prompt"] += tokens

    def generate_completion(
        self,
        state: dict[str, str],
        params: dict[str, Any],
        prefill_response: str | None = None,
    ) -> str:
        self._record_thread()
        self.last_metrics = {"inference_ms": 1.0}
        return "[TYPE:ANALYSIS]\n[CONTENT]ok[/CONTENT]"


def test_backend_lifecycle_and_inference_run_on_single_worker_thread(
    tmp_path: Path,
) -> None:
    server = CalmdServer("test-model", tmp_path / "calmd.sock")
    backend = RecordingBackend()
    main_thread_id = threading.get_ident()

    def init_backend(model_path: str) -> RecordingBackend:
        backend.load_model(model_path)
        return backend

    server._init_backend = init_backend  # type: ignore[method-assign]
    server._load_skip_warmup = True

    try:
        server._load_backend()
        response = server._answer_smart({"mode": "smart", "query": "hello"})

        assert response["content"] == "ok"
        assert backend.thread_ids
        assert set(backend.thread_ids) != {main_thread_id}
        assert len(set(backend.thread_ids)) == 1
    finally:
        server.close()

from __future__ import annotations

from pathlib import Path


def resolve_load_target(model_path: str) -> tuple[str, str]:
    from mlx_lm.utils import hf_repo_to_path  # type: ignore

    model_fs_path = Path(model_path).expanduser()
    if model_fs_path.exists():
        return str(model_fs_path), "loading local model"

    try:
        cached_path = hf_repo_to_path(model_path)
    except Exception:
        return model_path, f"downloading {model_path}"

    return str(cached_path), f"loading cached {model_path}"

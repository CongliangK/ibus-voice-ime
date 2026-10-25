"""Strict VRAM failure protocol. Diagnostic text alone never authorizes upload."""
from __future__ import annotations

import sys


class QwenVramError(RuntimeError):
    """An explicit local CUDA memory failure, safe to consider for opt-in fallback."""

    def __init__(self, message: str, error_code: str = "cuda_oom") -> None:
        if error_code not in {"cuda_oom", "vram_insufficient"}:
            raise ValueError("invalid VRAM error code")
        super().__init__(message)
        self.error_code = error_code


def cuda_memory_error_code(exc: BaseException, device_map: str) -> str:
    """Only internal preflight or an actual CUDA OOM type qualifies.

    Do not import torch in the engine (or just to classify arbitrary errors).
    CUDA-side operations necessarily imported torch already. CPU MemoryError,
    generic RuntimeError and legacy diagnostic 'oom' strings do not qualify.
    """
    if not device_map.startswith("cuda"):
        return ""
    if isinstance(exc, QwenVramError):
        return exc.error_code
    torch = sys.modules.get("torch")
    oom_type = getattr(getattr(torch, "cuda", None), "OutOfMemoryError", None)
    if isinstance(oom_type, type) and isinstance(exc, oom_type):
        # Recent torch aliases CPU and CUDA OOM types. Reject explicit CPU OOM
        # even when a CUDA model happened to allocate host memory while loading.
        if "cpu" not in str(exc).lower():
            return "cuda_oom"
    return ""

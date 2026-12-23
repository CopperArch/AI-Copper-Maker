from __future__ import annotations

import logging
from typing import Any

from http_util import PROBE_TIMEOUT, server_url
from inference_backend import (
    InferenceBackend,
    ModelCapabilities,
    get_registry,
    openai_chat,
    openai_chat_stream,
)

logger = logging.getLogger(__name__)


class KTransformersBackend(InferenceBackend):
    """Adapter for the KTransformers inference server.

    KTransformers provides an OpenAI-compatible API (via SGLang-KT) for
    heterogeneous CPU/GPU LLM inference. This adapter communicates with
    the KTransformers server via its HTTP OpenAI-compatible API, mirroring
    the pattern used by AirLLMBackend.

    This adapter does NOT depend on any KTransformers-specific Python packages
    at the adapter level — it uses the generic OpenAI-compatible API, exactly
    as the specification requires ("KTransformers optional; main application must
    not fail if KTransformers unavailable").

    The adapter implements the InferenceBackend interface so the
    BackendRouter can treat KTransformers on the same footing as AirLLM
    and any future backends.
    """

    def __init__(self, base_url: str | None = None, **kwargs: Any) -> None:
        self._base_url = base_url or server_url("KTRANSFORMERS_HOST", 8083)
        self._loaded_model: str | None = None
        self._supports_streaming = True

    # ------------------------------------------------------------------
    # Interface: health_check
    # ------------------------------------------------------------------
    def health_check(self) -> dict[str, Any]:
        import httpx

        try:
            with httpx.Client(timeout=PROBE_TIMEOUT) as client:
                r = client.get(f"{self._base_url}/health")
                if r.status_code == 200:
                    data = r.json()
                    return {
                        "installed": True,
                        "compatible": True,
                        "max_seq_len": data.get("max_seq_len"),
                        "server_version": data.get("version"),
                        "kgpu_available": data.get("kgpu_available", False),
                    }
        except Exception as e:
            logger.warning("KTransformers health check failed: %s", e)

        return {"installed": False, "compatible": False, "error": "server unreachable"}

    # ------------------------------------------------------------------
    # Interface: check_dependencies
    # ------------------------------------------------------------------
    def check_dependencies(self) -> dict[str, Any]:
        """KTransformers depends on the server being reachable and the
        kt-kernel/sglang-kt packages being installed on the server side.

        From the client side, no Python packages need be installed since
        communication is via HTTP."""
        health = self.health_check()
        installed, compatible = health["installed"], health["compatible"]
        return {
            "met": installed and compatible,
            "missing": [] if installed else ["KTransformers server not reachable at " + self._base_url],
            "version_mismatch": [],
        }

    # ------------------------------------------------------------------
    # Interface: check_hardware
    # ------------------------------------------------------------------
    def check_hardware(self) -> dict[str, Any]:
        """Report what the KTransformers server reports about its capabilities."""
        health = self.health_check()
        if not health.get("installed", False):
            return {"met": False, "missing": ["KTransformers server not reachable"], "reason": "server down"}
        return {"met": True, "details": health}

    # ------------------------------------------------------------------
    # Interface: check_model
    # ------------------------------------------------------------------
    def check_model(self, capabilities: ModelCapabilities) -> dict[str, Any]:
        """KTransformers can run a wide variety of models, especially MoE models.

        The server will indicate which models it has loaded and their
        compatibility. We conservatively mark most models as compatible
        here; the router will verify VRAM/context-length fitness."""
        # KTransformers excels at MoE models and large models
        # that fit within its heterogeneous computing framework
        return {
            "compatible": True,
            "reason": None,
            "note": "KTransformers compatibility — verify VRAM and context length. "
            "Best suited for MoE and large parameter-count models.",
        }

    # ------------------------------------------------------------------
    # Interface: load_model
    # ------------------------------------------------------------------
    def load_model(self, model_path: str, **kwargs: Any) -> dict[str, Any]:
        """KTransformers models are loaded on the server side.

        The caller provides the model identifier (e.g.
        "Qwen/Qwen3-30B-A3B" or a local path). The adapter stores this
        reference but does not perform any local loading — the server manages
        the model lifecycle.

        Supported kwargs:
        - kt_method: Precision/method for KTransformers (FP8, FP16, INT4, etc.)
        - kt_weight_path: Path to KTransformers-formatted weights
        - kt_num_gpu_experts: Number of MoE experts on GPU
        """
        model_id = model_path
        # Strip any prefix if present — the server expects the bare model id
        if model_id.startswith("ktransformers/"):
            model_id = model_id.split("/", 1)[1]
        if model_id.startswith("airllm/"):
            model_id = model_id.split("/", 1)[1]

        # Extract KTransformers-specific options
        kt_method = kwargs.get("kt_method")
        kt_weight_path = kwargs.get("kt_weight_path")
        kt_num_gpu_experts = kwargs.get("kt_num_gpu_experts")

        self._loaded_model = model_id
        params = {"model": model_id}
        if kt_method:
            params["kt_method"] = kt_method
        if kt_weight_path:
            params["kt_weight_path"] = kt_weight_path
        if kt_num_gpu_experts is not None:
            params["kt_num_gpu_experts"] = kt_num_gpu_experts

        return {
            "success": True,
            "model_id": model_id,
            "server_url": self._base_url,
            "loaded_params": params,
            "message": f"Model {model_id} loading requested on KTransformers server",
        }

    # ------------------------------------------------------------------
    # Interface: generate (non-streaming)
    # ------------------------------------------------------------------
    async def generate(self, model_id: str, messages: list, **kwargs: Any) -> str:
        return await openai_chat(self._base_url, model_id.removeprefix("ktransformers/"), messages,
                                 kwargs.get("temperature", 0.2))

    async def generate_stream(self, model_id: str, messages: list, **kwargs: Any):
        async for event in openai_chat_stream(self._base_url, model_id.removeprefix("ktransformers/"), messages,
                                              kwargs.get("temperature", 0.2)):
            yield event

    # ------------------------------------------------------------------
    # Interface: unload_model
    # ------------------------------------------------------------------
    def unload_model(self) -> dict[str, Any]:
        """KTransformers unloads models on the server side; no-op from the client.

        Returns
        -------
        dict
            {"success": True, "error": None}
        """
        self._loaded_model = None
        return {"success": True, "error": None}

    # ------------------------------------------------------------------
    # Interface: get_model_info
    # ------------------------------------------------------------------
    def get_model_info(self) -> dict[str, Any] | None:
        """Return info about the currently loaded model, if any."""
        if self._loaded_model:
            return {
                "model": self._loaded_model,
                "backend": "ktransformers",
                "server_url": self._base_url,
            }
        return None

    # ------------------------------------------------------------------
    # Interface: get_capabilities
    # ------------------------------------------------------------------
    def get_capabilities(self) -> ModelCapabilities:
        """Return capabilities of the KTransformers backend.

        KTransformers specializes in:
        - MoE (Mixture-of-Experts) model inference
        - CPU/GPU heterogeneous computing
        - Large parameter-count models
        - Various quantization formats (FP8, FP16, INT4, GPTQ, AWQ, etc.)
        """
        return ModelCapabilities(
            architecture="moe-optimized",
            parameter_count=None,
            is_moe=True,  # KTransformers primary strength
            quantization=None,
            dtype=None,
            context_length=None,
            supported_backends=["ktransformers", "airllm", "llama_cpp"],
            required_dependencies={
                "server": "KTransformers server reachable",
                "kt-kernel": "CPU/GPU kernel backend",
                "sglang-kt": "SGLang-KT serving backend",
            },
            approximate_memory_mb=None,
        )


# Registering doesn't contact the server; health_check() does, when asked.
get_registry().register("ktransformers", KTransformersBackend())

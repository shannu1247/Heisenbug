"""All settings in one place. Values come from environment variables (or a .env file).

Every variable starts with HB_, for example HB_MODEL=qwen3:4b.
No secrets are stored in code.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HB_", env_file=".env", extra="ignore")

    # LLM provider: "groq" (default, free tier, cloud) or "ollama" (local fallback)
    llm_provider: Literal["groq", "ollama"] = "groq"
    # The key is read from GROQ_API_KEY (or HB_GROQ_API_KEY). SecretStr hides it in logs/prints.
    groq_api_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("HB_GROQ_API_KEY", "GROQ_API_KEY")
    )
    # Chosen in Phase 7 (scripts/bench_llm.py, data/bench_llm.json): 12/12 correct, fastest native
    # tool calls. All Groq models are on the free plan (1000 requests/day, 8000 tokens/min EACH).
    groq_model: str = "openai/gpt-oss-120b"
    # Used when the main model hits its rate limit. Limits are per model, so this adds capacity.
    groq_fallback_model: str = "qwen/qwen3.8-27b"
    # gpt-oss "thinks" before answering; thinking tokens count toward the 8000 tokens/min limit.
    groq_reasoning_effort: Literal["low", "medium", "high"] = "low"
    ollama_host: str = "http://localhost:11434"
    model: str = "qwen3:4b"  # Ollama model
    # Embeddings stay local (small model, ~0.3 GB) — no need to send code to the cloud for this.
    embed_model: str = "nomic-embed-text"
    llm_num_ctx: int = Field(8192, ge=2048)
    llm_timeout_s: float = Field(180.0, gt=0)

    # Storage
    data_dir: Path = PROJECT_ROOT / "data"

    # Sandbox
    sandbox_image: str = "heisenbug-sandbox:py3.12"
    sandbox_cpus: float = Field(2.0, gt=0)
    sandbox_memory: str = "1g"
    max_parallel_experiments: int = Field(2, ge=1, le=4)

    # MCP
    testlab_url: str = "http://127.0.0.1:8765/mcp"
    permissions_file: Path = PROJECT_ROOT / "config" / "permissions.yaml"

    # Safety: investigations may only target repos under these folders.
    allowed_repo_roots: list[Path] = [PROJECT_ROOT / "flaky_zoo"]

    @property
    def app_db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def checkpoint_db_path(self) -> Path:
        return self.data_dir / "checkpoints.db"


@lru_cache
def get_settings() -> Settings:
    return Settings()

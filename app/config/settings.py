"""
Simple Configuration Management System
"""

import os
import re
import toml
from pathlib import Path
from typing import Dict, List, Optional
from pydantic import BaseModel
from dotenv import load_dotenv


class AppConfig(BaseModel):
    """Application configuration"""

    name: str = "Code Reviewer Agent"
    version: str = "1.0.0"
    debug: bool = False
    log_level: str = "INFO"
    log_to_file: bool = True
    log_file_path: str = "logs/app.log"


class APIConfig(BaseModel):
    """API server configuration"""

    host: str = "0.0.0.0"
    port: int = 8000
    cors_origins: List[str] = ["*"]
    rate_limit_requests: int = 100
    rate_limit_window: int = 60


class DatabaseConfig(BaseModel):
    """Database configuration"""

    url: str


class RedisConfig(BaseModel):
    """Redis configuration"""

    url: str


class CeleryConfig(BaseModel):
    """Celery configuration"""

    broker_url: str
    result_backend: str
    task_time_limit: int = 60 * 20  # 20 minutes
    task_soft_time_limit: int = 60 * 19  # 19 minutes
    worker_prefetch_multiplier: int = 1
    worker_max_tasks_per_child: int = 1000


class GitHubConfig(BaseModel):
    """GitHub API configuration"""

    api_url: str = "https://api.github.com"
    timeout: int = 30
    max_retries: int = 3
    max_files_per_pr: int = 50
    max_file_size_kb: int = 1024
    # Master switch for posting review comments back to PRs; the analyze
    # request must also opt in per-run.
    post_comments: bool = False


class WorkspaceConfig(BaseModel):
    """Ephemeral per-review checkout configuration."""

    enabled: bool = True
    root_dir: str = "/tmp/code-review-workspaces"
    fetch_depth: int = 50


class SandboxConfig(BaseModel):
    """Execution sandbox for commands run over PR checkouts.

    provider: "local" (hardened subprocess, env scrubbed to an allowlist)
    or "sandboxes" (cloud microVM via the cased/sandboxes SDK).
    sandboxes_provider: backend passed to the SDK when provider="sandboxes"
    (e.g. "e2b", "modal", "daytona").
    strict: when True, refuse to fall back to local execution if the cloud
    executor is unavailable — the multi-tenant posture.
    command_timeout: per-command wall-clock cap in seconds.
    """

    provider: str = "local"
    sandboxes_provider: str = "e2b"
    strict: bool = False
    command_timeout: int = 30


class KBConfig(BaseModel):
    """Per-repo knowledge-base configuration.

    `embedding_model` is a LiteLLM string (e.g.
    "openai/text-embedding-3-small"); when None, search runs FTS-only.
    """

    enabled: bool = True
    embedding_model: Optional[str] = None
    embedding_dim: int = 1536
    max_file_kb: int = 256
    search_top_k: int = 8
    profile_sample_files: int = 15


class LLMConfig(BaseModel):
    """LLM configuration.

    Model strings use LiteLLM's provider-prefixed format, e.g.
    "openai/gpt-4o", "anthropic/claude-sonnet-4-5", "ollama/qwen3",
    "hosted_vllm/meta-llama/Llama-3.3-70B-Instruct".
    API keys are read from the environment (OPENAI_API_KEY,
    ANTHROPIC_API_KEY, ...) and must never live in config files.
    """

    model: str = "openai/gpt-4o"
    fallback_models: List[str] = []
    tiers: Dict[str, str] = {}
    request_timeout: int = 120
    max_retries: int = 2
    api_base: Optional[str] = None

    def model_for(self, tier: str) -> str:
        """Model for a pipeline tier, falling back to the default model."""
        return self.tiers.get(tier, self.model)


class AgentConfig(BaseModel):
    """AI Agent configuration"""

    max_analysis_time: int = 300
    max_concurrent_analyses: int = 5
    max_tool_rounds: int = 6
    retry_attempts: int = 3
    lenses: List[str] = ["correctness", "security", "tests", "clarity"]
    analysis_languages: List[str] = [
        "python",
        "javascript",
        "typescript",
        "java",
        "go",
        "rust",
        "cpp",
        "c#",
        "php",
        "ruby",
    ]


class CacheConfig(BaseModel):
    """Cache configuration"""

    ttl_analysis_results: int = 86400
    ttl_pr_data: int = 3600
    ttl_github_user_data: int = 7200
    max_cache_size_mb: int = 512
    github_repo_ttl: int = 300  # 5 minutes


class SecurityConfig(BaseModel):
    """Security configuration"""

    api_key_header: str = "X-API-Key"
    secret_key: str


class Settings(BaseModel):
    """Main application settings"""

    app: AppConfig
    api: APIConfig
    database: DatabaseConfig
    redis: RedisConfig
    celery: CeleryConfig
    github: GitHubConfig
    workspace: WorkspaceConfig
    sandbox: SandboxConfig = SandboxConfig()
    kb: KBConfig
    llm: LLMConfig
    agent: AgentConfig
    cache: CacheConfig
    security: SecurityConfig


def substitute_env_vars(config_str: str) -> str:
    """Substitute environment variables in config string"""
    pattern = r"\$([A-Z_][A-Z0-9_]*)"

    def replacer(match):
        var_name = match.group(1)
        return os.getenv(var_name, f"${var_name}")

    return re.sub(pattern, replacer, config_str)


def load_config() -> Settings:
    """Load configuration from TOML file"""
    load_dotenv()

    config_path = Path("config.toml")
    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    config_data = toml.load(config_path)
    config_str = toml.dumps(config_data)
    config_str = substitute_env_vars(config_str)
    config_data = toml.loads(config_str)

    # Create nested configuration objects
    settings = Settings(
        app=AppConfig(**config_data.get("app", {})),
        api=APIConfig(**config_data.get("api", {})),
        database=DatabaseConfig(**config_data.get("database", {})),
        redis=RedisConfig(**config_data.get("redis", {})),
        celery=CeleryConfig(**config_data.get("celery", {})),
        github=GitHubConfig(**config_data.get("github", {})),
        workspace=WorkspaceConfig(**config_data.get("workspace", {})),
        sandbox=SandboxConfig(**config_data.get("sandbox", {})),
        kb=KBConfig(**config_data.get("kb", {})),
        llm=LLMConfig(**config_data.get("llm", {})),
        agent=AgentConfig(**config_data.get("agent", {})),
        cache=CacheConfig(**config_data.get("cache", {})),
        security=SecurityConfig(**config_data.get("security", {})),
    )

    return settings


# Global settings instance
_settings: Optional[Settings] = None


def get_settings() -> Settings:
    """Get global settings instance"""
    global _settings
    if _settings is None:
        _settings = load_config()
    return _settings


def reload_settings() -> Settings:
    """Force reload of settings"""
    global _settings
    _settings = None
    return get_settings()

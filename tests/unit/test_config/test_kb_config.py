"""Knowledge-base configuration."""

from app.config.settings import KBConfig


def test_kb_config_defaults():
    cfg = KBConfig()
    assert cfg.enabled is True
    assert cfg.embedding_model is None
    assert cfg.embedding_dim == 1536
    assert cfg.max_file_kb == 256
    assert cfg.search_top_k == 8
    assert cfg.profile_sample_files == 15


def test_kb_config_accepts_embedding_model():
    cfg = KBConfig(embedding_model="openai/text-embedding-3-small")
    assert cfg.embedding_model == "openai/text-embedding-3-small"

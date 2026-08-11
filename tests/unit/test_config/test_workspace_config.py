"""Workspace + tool-loop configuration."""

from app.config.settings import AgentConfig, WorkspaceConfig


def test_workspace_config_defaults():
    cfg = WorkspaceConfig()
    assert cfg.enabled is True
    assert cfg.root_dir == "/tmp/code-review-workspaces"
    assert cfg.fetch_depth == 50


def test_agent_config_has_tool_rounds():
    assert AgentConfig().max_tool_rounds == 6

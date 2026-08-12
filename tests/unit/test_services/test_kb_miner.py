"""Why-comment and agent-docs mining into knowledge notes."""

import textwrap

from app.services.kb.miner import mine_agent_docs, mine_comments

SHA = "abcdef0123456789"


class TestMineComments:
    def test_why_comment_kept(self):
        source = textwrap.dedent(
            """
            # HACK: retry twice because the API drops the first request
            x = 1
            """
        )
        notes = mine_comments("app/x.py", source, SHA)
        assert len(notes) == 1
        note = notes[0]
        assert note.layer == "rationale"
        assert "retry twice because" in note.claim
        assert note.source == f"app/x.py:2@{SHA[:10]}"
        assert note.trust == 0.5

    def test_what_comment_dropped(self):
        notes = mine_comments("x.py", "# increment i\ni += 1\n", SHA)
        assert notes == []

    def test_short_comment_dropped(self):
        notes = mine_comments("x.py", "# never do\nx = 1\n", SHA)
        assert notes == []

    def test_consecutive_lines_merged(self):
        source = textwrap.dedent(
            """
            # WARNING: never call this twice per request,
            # otherwise the rate limiter bans the token
            def f():
                pass
            """
        )
        notes = mine_comments("x.py", source, SHA)
        assert len(notes) == 1
        assert "never call this twice" in notes[0].claim
        assert "rate limiter bans" in notes[0].claim

    def test_tokenize_failure_returns_empty(self):
        notes = mine_comments("x.py", "def broken(:\n  '''\n", SHA)
        assert notes == []


class TestMineAgentDocs:
    def test_missing_docs_return_empty(self, tmp_path):
        assert mine_agent_docs(str(tmp_path)) == []

    def test_agents_md_sections_split(self, tmp_path):
        (tmp_path / "AGENTS.md").write_text(
            textwrap.dedent(
                """
                ## Conventions

                Use loguru for all logging.

                ## Testing

                Run pytest before committing.
                """
            )
        )
        notes = mine_agent_docs(str(tmp_path))
        assert len(notes) == 2
        assert all(n.layer == "convention" for n in notes)
        assert all(n.trust == 0.9 for n in notes)
        assert all(n.source == "AGENTS.md" for n in notes)
        claims = "\n".join(n.claim for n in notes)
        assert "Use loguru" in claims
        assert "Run pytest" in claims

    def test_sections_capped_at_1500_chars(self, tmp_path):
        (tmp_path / "CLAUDE.md").write_text("## Rules\n\n" + "x" * 5000)
        notes = mine_agent_docs(str(tmp_path))
        assert len(notes) == 1
        assert len(notes[0].claim) <= 1500

    def test_rules_directory_of_md_files(self, tmp_path):
        rules = tmp_path / ".cursor" / "rules"
        rules.mkdir(parents=True)
        (rules / "style.md").write_text("## Style\n\nFour-space indents only.")
        notes = mine_agent_docs(str(tmp_path))
        assert len(notes) == 1
        assert notes[0].source == ".cursor/rules/style.md"
        assert "Four-space indents" in notes[0].claim

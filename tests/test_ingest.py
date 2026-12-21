"""Tests for ``mdwiki.ingest`` — orchestrator for one source."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from mdwiki.ingest import IngestError, apply_ingest_plan, ingest_source
from mdwiki.init import init_wiki
from mdwiki.llm.base import CompleteResult
from mdwiki.page_index import rebuild_page_index
from mdwiki.plan import parse_plan_dict
from mdwiki.state import connect


@pytest.fixture
def wiki_with_one_source(tmp_path: Path) -> Path:
    (tmp_path / "ai.md").write_text(
        "# Attention\n\n## Intro\n\nThis paper introduces attention sinks for long contexts.\n\n## Method\n\nWe drop tokens after position 1024.\n"
    )
    init_wiki(tmp_path)
    return tmp_path


def _good_plan_json() -> str:
    return json.dumps(_good_plan_dict())


def _good_plan_dict() -> dict:
    return {
        "verdict": "ingest",
        "rationale": "One core concept, worth a new page.",
        "updates": [],
        "new_pages": [
            {
                "path": "wiki/concepts/attention-sinks.md",
                "kind": "concept",
                "content": "# Attention Sinks\n\nA technique for long-context attention.",
                "claims": [
                    {
                        "source_section_id": "ai.md/Intro",
                        "quote": "this paper introduces attention sinks for long contexts",
                    }
                ],
            }
        ],
        "cross_refs": [],
    }


class SequencedProvider:
    name = "anthropic"
    supports_tool_use = True

    def __init__(self, results: list[CompleteResult]) -> None:
        self.results = results
        self.messages: list[list] = []

    def complete(self, *, messages: list, **_kwargs) -> CompleteResult:  # type: ignore[no-untyped-def]
        self.messages.append(messages)
        return self.results.pop(0)


def _tool_result(payload: dict) -> CompleteResult:
    return CompleteResult(text="", input_tokens=10, output_tokens=10, tool_input=payload)


def _mock_provider(mocker: MockerFixture, plan_json: str) -> None:
    mocker.patch(
        "mdwiki.llm.anthropic.AnthropicProvider.complete",
        return_value=CompleteResult(text=plan_json, input_tokens=100, output_tokens=50),
    )


class StubEmbedder:
    def embed_text(self, text: str) -> list[float]:
        return [float("attention" in text.lower()), 0.0, 0.0]


class RecordingEmbedder:
    def __init__(self) -> None:
        self.inputs: list[str] = []

    def embed_text(self, text: str) -> list[float]:
        self.inputs.append(text)
        return [1.0, 0.0, 0.0]


@pytest.fixture(autouse=True)
def _api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")


@pytest.mark.unit
def test_ingest_resolves_source_by_original_path(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    _mock_provider(mocker, _good_plan_json())
    result = ingest_source(wiki_with_one_source, "ai.md", yes=True)
    assert result.applied is True
    assert result.source_id is not None


@pytest.mark.unit
def test_ingest_resolves_source_by_short_hash(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    db_path = wiki_with_one_source / ".mdwiki" / "state.db"
    with connect(db_path) as conn:
        sid = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]

    _mock_provider(mocker, _good_plan_json())
    result = ingest_source(wiki_with_one_source, sid[:6], yes=True)
    assert result.source_id == sid


@pytest.mark.unit
def test_ingest_refuses_unknown_source(wiki_with_one_source: Path) -> None:
    with pytest.raises(IngestError) as excinfo:
        ingest_source(wiki_with_one_source, "does-not-exist.md", yes=True)
    assert "not registered" in str(excinfo.value).lower() or "not found" in str(excinfo.value).lower()


@pytest.mark.unit
def test_ingest_strips_dot_slash_prefix(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    _mock_provider(mocker, _good_plan_json())
    result = ingest_source(wiki_with_one_source, "./ai.md", yes=True)
    assert result.applied is True


@pytest.mark.unit
def test_ingest_normalizes_zsh_escaped_spaces(tmp_path: Path, mocker: MockerFixture) -> None:
    """Users who quote AND backslash-escape (a zsh tarpit) get literal `\\ ` in the path."""
    src = tmp_path / "with spaces.md"
    src.write_text("# x\n\n## body\n\nthis paper introduces attention sinks for long contexts\n")
    init_wiki(tmp_path)

    plan_json = json.dumps(
        {
            "verdict": "ingest",
            "rationale": "x",
            "updates": [],
            "new_pages": [
                {
                    "path": "wiki/concepts/x.md",
                    "kind": "concept",
                    "content": "...",
                    "claims": [
                        {
                            "source_section_id": "with spaces.md/body",
                            "quote": "this paper introduces attention sinks for long contexts",
                        }
                    ],
                }
            ],
            "cross_refs": [],
        }
    )
    _mock_provider(mocker, plan_json)

    result = ingest_source(tmp_path, r"with\ spaces.md", yes=True)
    assert result.applied is True


@pytest.mark.unit
def test_ingest_resolves_filesystem_path(tmp_path: Path, mocker: MockerFixture) -> None:
    """Tab-completion gives a real filesystem path; resolve it to the registered source."""
    sub = tmp_path / "sub"
    sub.mkdir()
    src = sub / "doc.md"
    src.write_text("# x\n\n## body\n\nattention sinks reduce drift in long contexts\n")
    init_wiki(tmp_path)

    plan_json = json.dumps(
        {
            "verdict": "ingest",
            "rationale": "x",
            "updates": [],
            "new_pages": [
                {
                    "path": "wiki/concepts/x.md",
                    "kind": "concept",
                    "content": "...",
                    "claims": [
                        {
                            "source_section_id": "sub/doc.md/body",
                            "quote": "attention sinks reduce drift in long contexts",
                        }
                    ],
                }
            ],
            "cross_refs": [],
        }
    )
    _mock_provider(mocker, plan_json)

    result = ingest_source(tmp_path, str(src), yes=True)
    assert result.applied is True


@pytest.mark.unit
def test_ingest_unknown_source_suggests_close_matches(wiki_with_one_source: Path) -> None:
    with pytest.raises(IngestError) as excinfo:
        ingest_source(wiki_with_one_source, "ai", yes=True)
    msg = str(excinfo.value)
    assert "ai.md" in msg  # the close match should be suggested


@pytest.mark.unit
def test_ingest_idempotent_for_already_ingested_source(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    _mock_provider(mocker, _good_plan_json())
    first = ingest_source(wiki_with_one_source, "ai.md", yes=True)
    assert first.applied is True

    second = ingest_source(wiki_with_one_source, "ai.md", yes=True)
    assert second.applied is False
    assert "already" in second.message.lower()


@pytest.mark.unit
def test_ingest_aborts_when_quote_verification_fails(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    bad_plan = json.dumps(
        {
            "verdict": "ingest",
            "rationale": "x",
            "updates": [],
            "new_pages": [
                {
                    "path": "wiki/concepts/x.md",
                    "kind": "concept",
                    "content": "...",
                    "claims": [{"source_section_id": "ai.md/Intro", "quote": "this quote was never in the source"}],
                }
            ],
            "cross_refs": [],
        }
    )
    _mock_provider(mocker, bad_plan)
    with pytest.raises(IngestError) as excinfo:
        ingest_source(wiki_with_one_source, "ai.md", yes=True)
    assert "quote" in str(excinfo.value).lower()


@pytest.mark.unit
def test_ingest_retries_when_quote_verification_fails(wiki_with_one_source: Path) -> None:
    bad_plan = _good_plan_dict()
    bad_plan["new_pages"][0]["claims"][0]["quote"] = "this quote was never in the source"
    provider = SequencedProvider([_tool_result(bad_plan), _tool_result(_good_plan_dict())])

    result = ingest_source(wiki_with_one_source, "ai.md", yes=True, embedder=StubEmbedder(), provider=provider)

    assert result.applied is True
    assert len(provider.messages) == 2
    assert "quote not found in source" in provider.messages[1][2].content


@pytest.mark.unit
def test_ingest_allows_multiple_corrective_plan_retries_by_default(wiki_with_one_source: Path) -> None:
    target = wiki_with_one_source / "wiki" / "concepts" / "attention-sinks.md"
    target.parent.mkdir(parents=True)
    target.write_text("# Existing\n\nDo not overwrite.")
    corrected = {
        "verdict": "ingest",
        "rationale": "Update the existing page instead of creating it.",
        "updates": [
            {
                "page": "wiki/concepts/attention-sinks.md",
                "content": "# Existing\n\nDo not overwrite.\n\nAdds attention sinks for long contexts.",
                "claims": [
                    {
                        "source_section_id": "ai.md/Intro",
                        "quote": "this paper introduces attention sinks for long contexts",
                    }
                ],
            }
        ],
        "new_pages": [],
        "cross_refs": [],
    }
    provider = SequencedProvider([_tool_result(_good_plan_dict()), _tool_result(_good_plan_dict()), _tool_result(corrected)])

    result = ingest_source(wiki_with_one_source, "ai.md", yes=True, embedder=StubEmbedder(), provider=provider)

    assert result.applied is True
    assert len(provider.messages) == 3


@pytest.mark.unit
def test_ingest_does_not_apply_when_user_rejects(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    _mock_provider(mocker, _good_plan_json())
    result = ingest_source(wiki_with_one_source, "ai.md", yes=False, confirm=lambda _: False)
    assert result.applied is False
    assert "reject" in result.message.lower() or "abort" in result.message.lower()
    assert not (wiki_with_one_source / "wiki" / "concepts" / "attention-sinks.md").exists()


@pytest.mark.unit
def test_ingest_retries_when_new_page_path_exists_on_disk(wiki_with_one_source: Path) -> None:
    target = wiki_with_one_source / "wiki" / "concepts" / "attention-sinks.md"
    target.parent.mkdir(parents=True)
    target.write_text("# Existing\n\nDo not overwrite.")

    corrected = {
        "verdict": "ingest",
        "rationale": "Update the existing page instead of creating it.",
        "updates": [
            {
                "page": "wiki/concepts/attention-sinks.md",
                "content": "# Existing\n\nDo not overwrite.\n\nAdds attention sinks for long contexts.",
                "claims": [
                    {
                        "source_section_id": "ai.md/Intro",
                        "quote": "this paper introduces attention sinks for long contexts",
                    }
                ],
            }
        ],
        "new_pages": [],
        "cross_refs": [],
    }
    provider = SequencedProvider([_tool_result(_good_plan_dict()), _tool_result(corrected)])

    result = ingest_source(wiki_with_one_source, "ai.md", yes=True, embedder=StubEmbedder(), provider=provider)

    assert result.applied is True
    assert len(provider.messages) == 2
    assert "Validation failed" in provider.messages[1][2].content
    assert "wiki/concepts/attention-sinks.md" in provider.messages[1][2].content
    assert "Adds attention sinks" in target.read_text()


@pytest.mark.unit
def test_ingest_retries_when_tool_plan_has_wrong_typed_fields(wiki_with_one_source: Path) -> None:
    bad_payload = {
        "verdict": "ingest",
        "rationale": "Malformed tool payload.",
        "updates": "update wiki/concepts/attention-sinks.md",
        "new_pages": [],
        "cross_refs": [],
    }
    provider = SequencedProvider([_tool_result(bad_payload), _tool_result(_good_plan_dict())])

    result = ingest_source(wiki_with_one_source, "ai.md", yes=True, embedder=StubEmbedder(), provider=provider)

    assert result.applied is True
    assert len(provider.messages) == 2
    assert "updates" in provider.messages[1][2].content
    assert (wiki_with_one_source / "wiki" / "concepts" / "attention-sinks.md").is_file()


@pytest.mark.unit
def test_page_index_rebuild_restores_existing_pages_as_ingest_candidates(
    wiki_with_one_source: Path,
    mocker: MockerFixture,
) -> None:
    existing = wiki_with_one_source / "wiki" / "concepts" / "attention-sinks.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("# Attention Sinks\n\nExisting page about attention sinks.")
    captured: dict[str, str] = {}

    def fake_complete(*, system: str, messages: list, **kwargs):  # type: ignore[no-untyped-def]
        captured["prompt"] = messages[0].content
        return CompleteResult(
            text=json.dumps(
                {
                    "verdict": "low-quality",
                    "rationale": "prompt inspection only",
                    "updates": [],
                    "new_pages": [],
                    "cross_refs": [],
                }
            ),
            input_tokens=10,
            output_tokens=10,
        )

    mocker.patch("mdwiki.llm.anthropic.AnthropicProvider.complete", side_effect=fake_complete)
    rebuild_page_index(wiki_with_one_source, embedder=StubEmbedder())

    ingest_source(wiki_with_one_source, "ai.md", yes=True, embedder=StubEmbedder())

    assert "wiki/concepts/attention-sinks.md" in captured["prompt"]


@pytest.mark.unit
def test_ingest_applies_writes_wiki_file(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    _mock_provider(mocker, _good_plan_json())
    ingest_source(wiki_with_one_source, "ai.md", yes=True)
    page = wiki_with_one_source / "wiki" / "concepts" / "attention-sinks.md"
    assert page.is_file()
    assert "Attention Sinks" in page.read_text()


@pytest.mark.unit
def test_ingest_marks_source_ingested_in_db(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    import json

    _mock_provider(mocker, _good_plan_json())
    ingest_source(wiki_with_one_source, "ai.md", yes=True)

    db_path = wiki_with_one_source / ".mdwiki" / "state.db"
    with connect(db_path) as conn:
        row = conn.execute("SELECT status, ingested_at FROM sources WHERE original_path='ai.md'").fetchone()
    assert row["status"] == "ingested"
    assert row["ingested_at"] is not None

    sidecar = json.loads((wiki_with_one_source / "raw" / ".sources.json").read_text())
    source_meta = next(meta for meta in sidecar.values() if meta["original_path"] == "ai.md")
    assert source_meta["status"] == "ingested"
    assert source_meta["ingested_at"] is not None


@pytest.mark.unit
def test_ingest_records_backref_for_each_claim(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    _mock_provider(mocker, _good_plan_json())
    ingest_source(wiki_with_one_source, "ai.md", yes=True)

    db_path = wiki_with_one_source / ".mdwiki" / "state.db"
    with connect(db_path) as conn:
        rows = conn.execute("SELECT page_path, source_id, quote FROM backrefs").fetchall()
    assert len(rows) == 1
    assert rows[0]["page_path"] == "wiki/concepts/attention-sinks.md"
    assert "attention sinks" in rows[0]["quote"]


@pytest.mark.unit
def test_apply_ingest_plan_materializes_relative_cross_ref_and_undo_restores_source(
    wiki_with_one_source: Path,
) -> None:
    source_page = wiki_with_one_source / "wiki" / "concepts" / "source.md"
    target_page = wiki_with_one_source / "wiki" / "templates" / "target.md"
    source_page.parent.mkdir(parents=True)
    target_page.parent.mkdir(parents=True)
    source_page.write_text("# Source\n\nExisting body.\n")
    target_page.write_text("# Target\n\nReusable target.\n")
    with connect(wiki_with_one_source / ".mdwiki" / "state.db") as conn:
        source_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]
    plan = parse_plan_dict(
        {
            "verdict": "ingest",
            "rationale": "Connect related pages.",
            "updates": [],
            "new_pages": [],
            "cross_refs": [
                {
                    "from_page": "wiki/concepts/source.md",
                    "to_page": "wiki/templates/target.md",
                    "anchor_text": "Target workflow",
                }
            ],
        }
    )

    result = apply_ingest_plan(
        wiki_with_one_source,
        source_id=source_id,
        original_path="ai.md",
        plan=plan,
        embedder=None,
    )

    assert result.applied is True
    assert "[Target workflow](../templates/target.md)" in source_page.read_text()
    from mdwiki.undo import undo_last

    undo_last(wiki_with_one_source)
    assert source_page.read_text() == "# Source\n\nExisting body.\n"


@pytest.mark.unit
def test_apply_ingest_plan_drops_cross_ref_to_missing_unplanned_endpoint(wiki_with_one_source: Path) -> None:
    """A model-planned edge to a page that neither exists nor is written is dropped, not fatal."""
    source_page = wiki_with_one_source / "wiki" / "concepts" / "source.md"
    target_page = wiki_with_one_source / "wiki" / "concepts" / "target.md"
    source_page.parent.mkdir(parents=True)
    source_page.write_text("# Source\n\nExisting body.\n")
    target_page.write_text("# Target\n\n[Source](source.md)\n")
    with connect(wiki_with_one_source / ".mdwiki" / "state.db") as conn:
        source_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]
    plan = parse_plan_dict(
        {
            "verdict": "ingest",
            "rationale": "One good edge and one hallucinated endpoint.",
            "updates": [],
            "new_pages": [],
            "cross_refs": [
                {"from_page": "wiki/concepts/source.md", "to_page": "wiki/concepts/missing.md", "anchor_text": "Missing"},
                {"from_page": "wiki/concepts/source.md", "to_page": "wiki/concepts/target.md", "anchor_text": "Target"},
            ],
        }
    )

    result = apply_ingest_plan(wiki_with_one_source, source_id=source_id, original_path="ai.md", plan=plan, embedder=None)

    written = source_page.read_text()
    assert "[Target](target.md)" in written
    assert "missing.md" not in written
    assert "dropped cross-ref wiki/concepts/source.md -> wiki/concepts/missing.md" in result.message
    assert "1 cross-ref(s)" in result.message


@pytest.mark.unit
def test_cross_ref_embedding_input_equals_committed_version_chained_content(wiki_with_one_source: Path) -> None:
    source_page = wiki_with_one_source / "wiki" / "concepts" / "source.md"
    target_page = wiki_with_one_source / "wiki" / "concepts" / "target.md"
    source_page.parent.mkdir(parents=True)
    source_page.write_text("# Source\n\nExisting body.\n")
    target_page.write_text("# Target\n")
    with connect(wiki_with_one_source / ".mdwiki" / "state.db") as conn:
        source_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]
    embedder = RecordingEmbedder()
    plan = parse_plan_dict(
        {
            "verdict": "ingest",
            "rationale": "Connect pages.",
            "updates": [],
            "new_pages": [],
            "cross_refs": [
                {
                    "from_page": "wiki/concepts/source.md",
                    "to_page": "wiki/concepts/target.md",
                    "anchor_text": "Target",
                }
            ],
        }
    )

    apply_ingest_plan(
        wiki_with_one_source,
        source_id=source_id,
        original_path="ai.md",
        plan=plan,
        embedder=embedder,
    )

    assert embedder.inputs == [source_page.read_text()]


@pytest.mark.unit
def test_ingest_update_replaces_entire_page_content(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    """An update to an existing page must replace its content, not append."""
    page = wiki_with_one_source / "wiki" / "concepts" / "attention.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("# Old\n\nold body that must be removed")

    update_plan = json.dumps(
        {
            "verdict": "ingest",
            "rationale": "Update the existing page",
            "updates": [
                {
                    "page": "wiki/concepts/attention.md",
                    "content": "# Attention\n\nfully revised page body",
                    "claims": [
                        {
                            "source_section_id": "ai.md/Intro",
                            "quote": "this paper introduces attention sinks for long contexts",
                        }
                    ],
                }
            ],
            "new_pages": [],
            "cross_refs": [],
        }
    )
    _mock_provider(mocker, update_plan)

    ingest_source(wiki_with_one_source, "ai.md", yes=True)

    body = page.read_text()
    # Phase 4 (page version chain): wiki page overwrites embed previous_hash:
    # in YAML frontmatter linking back to the prior body. Assert the chain is
    # set AND the body content matches expected when frontmatter is stripped.
    from mdwiki.version_chain import extract_previous_hash, strip_frontmatter

    assert extract_previous_hash(body) is not None, "expected previous_hash chain"
    assert strip_frontmatter(body) == "# Attention\n\nfully revised page body"
    assert "old body that must be removed" not in body


@pytest.mark.unit
def test_ingest_low_quality_verdict_marks_ingested_without_writes(wiki_with_one_source: Path, mocker: MockerFixture) -> None:
    low_quality = json.dumps({"verdict": "low-quality", "rationale": "not enough signal", "updates": [], "new_pages": [], "cross_refs": []})
    _mock_provider(mocker, low_quality)
    result = ingest_source(wiki_with_one_source, "ai.md", yes=True)
    assert result.applied is True
    assert "low-quality" in result.message
    db_path = wiki_with_one_source / ".mdwiki" / "state.db"
    with connect(db_path) as conn:
        row = conn.execute("SELECT status FROM sources WHERE original_path='ai.md'").fetchone()
    assert row["status"] == "ingested"


@pytest.fixture
def wiki_with_linked_sources(tmp_path: Path) -> Path:
    """Docs root whose source documents link to each other with source-relative paths."""
    (tmp_path / "data-architecture").mkdir()
    (tmp_path / "vocabulary").mkdir()
    (tmp_path / "data-architecture" / "data-sources.md").write_text(
        "# Data sources\n\n## Overview\n\n"
        "Terms follow the [current vocabulary](../vocabulary/README.md) and the "
        "[vendor data model](vendor-data-model.md).\n"
    )
    (tmp_path / "data-architecture" / "vendor-data-model.md").write_text("# Vendor data model\n\n## Body\n\nVendor tables.\n")
    (tmp_path / "vocabulary" / "README.md").write_text("# Vocabulary\n\n## Body\n\nBusiness terms.\n")
    init_wiki(tmp_path)
    existing = {
        "wiki/concepts/data-architecture-vendor-data-model.md": "data-architecture/vendor-data-model.md",
        "wiki/entities/minty-business-vocabulary.md": "vocabulary/README.md",
    }
    with connect(tmp_path / ".mdwiki" / "state.db") as conn:
        for page_path, original_path in existing.items():
            page = tmp_path / page_path
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(f"# {page.stem}\n")
            source_id = conn.execute("SELECT id FROM sources WHERE original_path = ?", (original_path,)).fetchone()["id"]
            kind = "concept" if "/concepts/" in page_path else "entity"
            conn.execute("INSERT INTO pages (path, kind, last_touched_at) VALUES (?, ?, 0)", (page_path, kind))
            conn.execute(
                "INSERT INTO backrefs (page_path, source_id, section_anchor, quote) VALUES (?, ?, NULL, 'x')",
                (page_path, source_id),
            )
        conn.commit()
    return tmp_path


@pytest.mark.unit
def test_apply_ingest_plan_rewrites_source_relative_links_to_wiki_pages(wiki_with_linked_sources: Path) -> None:
    """Links copied verbatim from the source resolve against the wiki page, not the source file."""
    from mdwiki.lint import lint_wiki

    root = wiki_with_linked_sources
    with connect(root / ".mdwiki" / "state.db") as conn:
        source_id = conn.execute(
            "SELECT id FROM sources WHERE original_path = 'data-architecture/data-sources.md'"
        ).fetchone()["id"]
    page_path = "wiki/concepts/data-architecture-data-sources.md"
    plan = parse_plan_dict(
        {
            "verdict": "ingest",
            "rationale": "Data source overview.",
            "updates": [],
            "new_pages": [
                {
                    "path": page_path,
                    "kind": "concept",
                    "content": (
                        "# Data sources\n\n"
                        "Terms follow the [current vocabulary](../vocabulary/README.md) and the "
                        "[vendor data model](vendor-data-model.md#tables).\n\n"
                        "See also [retired notes](retired-notes.md) and [the index](../index.md).\n"
                    ),
                    "claims": [{"source_section_id": "data-architecture/data-sources.md/Overview", "quote": "Terms follow"}],
                }
            ],
            "cross_refs": [],
        }
    )

    apply_ingest_plan(root, source_id=source_id, original_path="data-architecture/data-sources.md", plan=plan, embedder=None)

    written = (root / page_path).read_text()
    assert "[current vocabulary](../entities/minty-business-vocabulary.md)" in written
    assert "[vendor data model](data-architecture-vendor-data-model.md)" in written
    assert "See also retired notes and [the index](../index.md)." in written
    findings = lint_wiki(root).findings
    assert [f for f in findings if f.kind == "broken-ref"] == []
    assert [f.page_path for f in findings if f.kind == "orphan"] == []
    vocabulary = (root / "wiki/entities/minty-business-vocabulary.md").read_text()
    assert "[Data sources](../concepts/data-architecture-data-sources.md)" in vocabulary


def _add_existing_page(root: Path, path: str, content: str) -> None:
    page = root / path
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(content)
    with connect(root / ".mdwiki" / "state.db") as conn:
        conn.execute("INSERT INTO pages (path, kind, last_touched_at) VALUES (?, 'concept', 0)", (path,))
        conn.commit()


def _lint_kinds(root: Path, kind: str) -> list[str]:
    from mdwiki.lint import lint_wiki

    return [f.page_path for f in lint_wiki(root).findings if f.kind == kind]


@pytest.mark.unit
def test_ingest_drops_hallucinated_cross_ref_and_links_new_page_from_its_related_page(wiki_with_one_source: Path) -> None:
    """Regression: a cross-ref to an unplanned page must not fail the source, and the new page must not be orphaned."""
    root = wiki_with_one_source
    _add_existing_page(root, "wiki/concepts/transformers.md", "# Transformers\n\nArchitecture overview.\n")
    plan = _good_plan_dict()
    plan["cross_refs"] = [
        {"from_page": "wiki/concepts/attention-sinks.md", "to_page": "wiki/concepts/ui-design-standards.md", "anchor_text": "UI standards"},
        {"from_page": "wiki/concepts/attention-sinks.md", "to_page": "wiki/concepts/transformers.md", "anchor_text": "Transformers"},
    ]
    provider = SequencedProvider([_tool_result(plan)])

    result = ingest_source(root, "ai.md", yes=True, embedder=StubEmbedder(), provider=provider)

    assert result.applied is True
    assert len(provider.messages) == 1
    assert "ui-design-standards.md" not in (root / "wiki/concepts/attention-sinks.md").read_text()
    assert "[Attention Sinks](attention-sinks.md)" in (root / "wiki/concepts/transformers.md").read_text()
    assert _lint_kinds(root, "broken-ref") == []
    assert _lint_kinds(root, "orphan") == []


@pytest.mark.unit
def test_apply_ingest_plan_links_new_page_from_updated_page_when_no_cross_ref_names_it(wiki_with_one_source: Path) -> None:
    root = wiki_with_one_source
    _add_existing_page(root, "wiki/concepts/transformers.md", "# Transformers\n\nArchitecture overview.\n")
    with connect(root / ".mdwiki" / "state.db") as conn:
        source_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]
    payload = _good_plan_dict()
    payload["updates"] = [
        {
            "page": "wiki/concepts/transformers.md",
            "content": "# Transformers\n\nArchitecture overview.\n\nPosition 1024 is a cutoff.\n",
            "claims": [{"source_section_id": "ai.md/Method", "quote": "We drop tokens after position 1024."}],
        }
    ]

    apply_ingest_plan(root, source_id=source_id, original_path="ai.md", plan=parse_plan_dict(payload), embedder=None)

    assert "[Attention Sinks](attention-sinks.md)" in (root / "wiki/concepts/transformers.md").read_text()
    assert "wiki/concepts/attention-sinks.md" not in _lint_kinds(root, "orphan")


@pytest.mark.unit
def test_apply_ingest_plan_reports_new_page_with_no_page_to_link_from(wiki_with_one_source: Path) -> None:
    """An unrelated new page in a populated wiki is applied, and the residual orphan is reported, not hidden."""
    root = wiki_with_one_source
    _add_existing_page(root, "wiki/concepts/transformers.md", "# Transformers\n\nArchitecture overview.\n")
    with connect(root / ".mdwiki" / "state.db") as conn:
        source_id = conn.execute("SELECT id FROM sources LIMIT 1").fetchone()["id"]

    result = apply_ingest_plan(root, source_id=source_id, original_path="ai.md", plan=parse_plan_dict(_good_plan_dict()), embedder=None)

    assert result.applied is True
    assert "warning: new page wiki/concepts/attention-sinks.md has no page to link from" in result.message
    assert (root / "wiki/concepts/transformers.md").read_text() == "# Transformers\n\nArchitecture overview.\n"


@pytest.mark.unit
def test_ingest_retries_when_ingest_verdict_cites_no_source_claims(wiki_with_one_source: Path) -> None:
    """An ``ingest`` verdict that yields no backrefs would be a coverage gap; retry instead of marking it ingested."""
    empty_ingest = {"verdict": "ingest", "rationale": "Nothing to write.", "updates": [], "new_pages": [], "cross_refs": []}
    provider = SequencedProvider([_tool_result(empty_ingest), _tool_result(_good_plan_dict())])

    result = ingest_source(wiki_with_one_source, "ai.md", yes=True, embedder=StubEmbedder(), provider=provider)

    assert result.applied is True
    assert len(provider.messages) == 2
    assert "cites no source claims" in provider.messages[1][2].content
    assert _lint_kinds(wiki_with_one_source, "coverage-gap") == []

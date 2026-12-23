from app.schemas.agent import AgentCitation
from app.services.agent_service import (
    INSUFFICIENT_SENTINEL,
    STRICT_REFUSAL_TEXT,
    _select_returned_citations,
)
from app.services.employee_memory_service import (
    EmployeeMemoryItem,
    format_memories_for_prompt,
)


def test_refusal_drops_citations_and_formats_memories_safely() -> None:
    """Verifies sentinel refusal stays grounded and memory blocks remain non-authoritative."""
    assert STRICT_REFUSAL_TEXT.startswith(INSUFFICIENT_SENTINEL)

    cite = AgentCitation(
        citation_id="S1",
        chunk_id="00000000-0000-0000-0000-000000000001",
        document_id="00000000-0000-0000-0000-000000000002",
        document_version_id="00000000-0000-0000-0000-000000000003",
        revision_number=1,
        title="SOP-101",
        doc_type="sop",
        department_code="ENG",
        department_name="Engineering",
        scope_key=None,
        match_source="hybrid",
        rrf_score=0.5,
        similarity_score=0.8,
        keyword_score=0.2,
        excerpt="Calibration procedure.",
    )
    selected = _select_returned_citations("Check SOP [S1].", {"S1": cite})
    assert len(selected) == 1
    assert selected[0].citation_id == "S1"

    mem = EmployeeMemoryItem(
        id=cite.document_id,
        memory_key="note:test",
        content="Reviewed Press X200 torque spec.",
        source_document_ids=[cite.document_id],
        source_feedback_id=None,
    )
    formatted = format_memories_for_prompt([mem])
    assert "<employee_memory" in formatted
    assert "Non-authoritative personal recall" in formatted
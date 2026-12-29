from probatum.kernel.prompt_context import task_text
from probatum.kernel.retrieval import select_prompt_sources, select_relevant_excerpt


def test_task_brief_avoids_repeating_original_request_but_keeps_confirmed_requirements():
    spec = {
        "brief": "Prepare a concise market-entry assessment.",
        "execution_brief": "Prepare a concise market-entry assessment.",
        "criteria": [{"id": "c1", "text": "Compare three target markets."}],
        "constraints": {"evidence": "Use current public evidence."},
        "clarifications": ["Focus on West Africa."],
        "assumptions": ["Use USD for comparisons."],
    }
    raw_request = "Please do an enormous, very detailed, extensive market entry plan"
    result = task_text(spec, {"original_request": raw_request})
    assert "Prepare a concise market-entry assessment" in result
    assert "Compare three target markets" in result
    assert "Use current public evidence" in result
    assert "Focus on West Africa" in result
    assert "Use USD for comparisons" in result
    assert raw_request not in result


def test_relevant_excerpt_selects_exact_passage_beyond_document_prefix_and_stays_bounded():
    opening = ("This is unrelated introductory material about company history. " * 45)
    relevant = "The report confirms that the coastal logistics market in Ghana grew by 18 percent."
    ending = (" This is unrelated appendix material. " * 45)
    source = opening + relevant + ending
    excerpt = select_relevant_excerpt(source, "coastal logistics market Ghana growth", max_chars=700,
                                      chunk_chars=350, max_chunks=2)
    assert len(excerpt) <= 700
    assert relevant in excerpt
    for part in excerpt.split("\n[... intervening source text omitted ...]\n"):
        assert part in source


def test_prompt_source_selection_finds_relevant_source_after_first_page():
    sources = [{"source_id": i, "ref": f"doc-{i}", "text": "unrelated company background details"}
               for i in range(8)]
    sources.append({"source_id": 8, "ref": "market-report", "text": "Ghana coastal logistics market growth data"})
    selected, ranked, omitted = select_prompt_sources("Ghana coastal logistics market", sources, limit=4)
    assert [item["source_id"] for item in selected] == [8]
    assert [item["source_id"] for item in ranked] == [8]
    assert {item["source_id"] for item in omitted} == set(range(8))

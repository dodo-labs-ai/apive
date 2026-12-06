"""Focused presentation cannot replace source authority or hide Required changes."""
import pytest
from pydantic import ValidationError
from apive.llm.structured import ProjectionFragmentMemoryCandidate
@pytest.mark.parametrize("displays", [[], [{"ref": "unknown", "text": "A rule."}],
    [{"ref": "p1", "text": "A rule."}, {"ref": "p1", "text": "Duplicate."}]])
def test_missing_extra_or_duplicate_display_is_a_technical_failure(displays):
    with pytest.raises(ValidationError, match="evidence_displays"):
        ProjectionFragmentMemoryCandidate(content="A rule.", memory_type="fact", primary_ref="p1",
                                          evidence_displays=displays)



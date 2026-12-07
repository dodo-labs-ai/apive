"""Gateway tool-use responses sometimes serialize container fields as JSON
strings (for example ``{"items": "[...]"}``). A structured schema decodes
those before validation, so a stringified container still parses.
"""

from apive.llm.structured import StructuredResponseModel


class _Item(StructuredResponseModel):
    content: str
    tags: list[str] = []


class _ItemsResponse(StructuredResponseModel):
    items: list[_Item]


class _RankingResponse(StructuredResponseModel):
    ranking: list[int]


def test_a_stringified_array_is_decoded():
    parsed = _ItemsResponse.model_validate({"items": '[{"content": "pay-api uses PostgreSQL 15"}]'})
    assert [item.content for item in parsed.items] == ["pay-api uses PostgreSQL 15"]


def test_a_native_array_is_unchanged():
    assert _ItemsResponse.model_validate({"items": [{"content": "x"}]}).items[0].content == "x"


def test_a_nested_stringified_list_field_is_decoded():
    parsed = _ItemsResponse.model_validate({"items": [{"content": "x", "tags": '["pay-api", "postgresql"]'}]})
    assert parsed.items[0].tags == ["pay-api", "postgresql"]


def test_a_string_scalar_field_is_not_decoded():
    assert _Item.model_validate({"content": "[brackets] in text"}).content == "[brackets] in text"


def test_a_stringified_int_list_is_decoded():
    assert _RankingResponse.model_validate({"ranking": "[3, 1, 2]"}).ranking == [3, 1, 2]

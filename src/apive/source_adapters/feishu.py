"""Project each Docx object as one page, independent of its Wiki location."""

from apive.source_adapters.contracts import MARKDOWN_STRUCTURAL_PROFILE

CURRENT_OBSERVATION_PROFILES = {"page_body": MARKDOWN_STRUCTURAL_PROFILE}


def project_native(*, source_id, item, native, normalized):
    from apive.genes.feishu_gene import feishu_envelope
    from apive.genes.feishu_markdown import feishu_markdown
    from apive.source_adapters.contracts import _NativeProjection, _ObservationInput, _UnitEndpoint, _unit_title
    from apive.sources.projection import ProjectionCoverage, SourceRelationType
    from apive.sources.time import SOURCE_UPDATED_AT_KEY

    envelope = feishu_envelope(native, item)
    obj = envelope["document"]["document_id"]
    body = feishu_markdown(envelope)
    locator = {"obj_token": obj, "node_token": item.extra.get("node_token"), "url": item.source_url}
    parent = item.extra.get("parent_obj_token")
    space = item.extra.get("space_id") or item.space_or_project
    relations = ()
    if parent or space:
        endpoint = _UnitEndpoint("feishu_page", parent) if parent else _UnitEndpoint("feishu_wiki_space", space)
        relations = ((SourceRelationType.CONTAINED_BY, "$unit", endpoint, f"{obj}:parent", {}),)
    return _NativeProjection(
        unit_type="feishu_page",
        provider_key=obj,
        observations=(
            _ObservationInput(
                "page_body", f"{obj}:body", body, body, locator, normalized.source_semantics.get(SOURCE_UPDATED_AT_KEY)
            ),
        ),
        relations=relations,
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        locator=locator,
        title=_unit_title("Feishu page", ("Title", item.title)),
    )

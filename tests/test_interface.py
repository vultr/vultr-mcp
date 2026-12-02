"""The interface layer: validation, compilation, runtime, and wiring.

The layer exists because generated tool definitions are ambiguous enough to get
picked wrongly (§5 of the product requirements doc: Claude reached for a VKE
tool when asked about a Compute Cluster). Its definitions are hand-reviewed but
drafted by a model against a 1.6MB spec, so the tests that matter most are the
ones proving a confidently invented field fails the build rather than the call.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import pytest
import yaml
from fastmcp import Client

from vultr_mcp.interface import runtime
from vultr_mcp.interface.scaffold import _snake
from vultr_mcp.interface.compiler import InterfaceError, compile_interface
from vultr_mcp.interface.validator import area_files
from vultr_mcp.interface.tools import InterfaceTool
from vultr_mcp.server import create_server, load_spec

REPO_ROOT = Path(__file__).resolve().parent.parent
INTERFACE_DIR = REPO_ROOT / "interface"

CLUSTER_TOOL = "vultr_compute_clusters_list"


def area_document(area: str) -> dict:
    """Every file backing a product area, merged as the layer reads them.

    Two things this hides from the tests. Area files are grouped into a
    directory per product family, and a large area may be split over several
    files (interface/compute/instances/) that are still one area -- so "the
    instances definitions" means the merge, exactly as drift computes it.
    Resolving through the manifest and the production helper means a
    reorganization moves files without touching a test.
    """
    manifest = yaml.safe_load(
        (INTERFACE_DIR / "interface.yaml").read_text(encoding="utf-8")
    )
    merged: dict = {"tools": [], "declined": {}, "excluded": {}}
    for path in area_files(INTERFACE_DIR, manifest["product_areas"][area]):
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        merged["tools"].extend(document.get("tools") or [])
        merged["declined"].update(document.get("declined") or {})
        merged["excluded"].update(document.get("excluded") or {})
    return merged


@pytest.fixture(scope="module")
def spec():
    return load_spec()


@pytest.fixture(scope="module")
def compiled(spec):
    return compile_interface(INTERFACE_DIR, spec)


@pytest.fixture(scope="module")
def cluster_tool(compiled):
    return next(tool for tool in compiled.tools if tool.name == CLUSTER_TOOL)


def _cluster(label: str, **overrides):
    """A cluster shaped like the one in openapi.json's own example."""
    item = {
        "id": f"id-{label}",
        "region": "ewr",
        "label": label,
        "plan": "vbm-256c-3072gb-8-mi325x-aac-gpu",
        "min_pool_count": 1,
        "desired_pool_count": 2,
        "hostname": f"{label}-host",
        "status": "active",
        "state": "running",
        "date_created": "2026-01-15T10:30:00+00:00",
        "cluster_type": "fabric",
        "type": "cluster",
        "instances": [{"id": "a"}, {"id": "b"}],
        "vpc_networks": [{"id": "v", "description": "default"}],
    }
    item.update(overrides)
    return item


def _payload(*labels, total=None, next_cursor=""):
    clusters = [_cluster(label) for label in labels]
    return {
        "clusters": clusters,
        "meta": {
            "total": total if total is not None else len(clusters),
            "links": {"next": next_cursor, "prev": ""},
        },
    }


# --------------------------------------------------------------------------
# Validation: the shipped layer, and each way a drafted file can drift.
# --------------------------------------------------------------------------


def test_shipped_interface_validates(spec):
    from vultr_mcp.interface.validator import validate_manifest

    problems = validate_manifest(INTERFACE_DIR, spec)
    assert problems == [], "\n".join(str(problem) for problem in problems)


def _scratch_interface(tmp_path: Path, tool: dict | list) -> Path:
    """A scratch interface directory, sharing the real schema file."""
    tools = tool if isinstance(tool, list) else [tool]
    schema = json.loads(
        (INTERFACE_DIR / "schema" / "interface.schema.json").read_text(encoding="utf-8")
    )
    (tmp_path / "schema").mkdir()
    (tmp_path / "schema" / "interface.schema.json").write_text(
        json.dumps(schema), encoding="utf-8"
    )
    (tmp_path / "interface.yaml").write_text(
        yaml.safe_dump(
            {
                "version": "test",
                "schema": "schema/interface.schema.json",
                "product_areas": {"clusters": "clusters.yaml"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "clusters.yaml").write_text(
        yaml.safe_dump(
            {"product_area": "clusters", "family": "compute", "tools": tools}
        ),
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def definition() -> dict:
    """The shipped cluster tool, as a mutable starting point for drift tests."""
    document = area_document("clusters")
    return copy.deepcopy(document["tools"][0])


def _problems(tmp_path, definition, spec) -> list[str]:
    from vultr_mcp.interface.validator import validate_manifest

    directory = _scratch_interface(tmp_path, definition)
    return [str(problem) for problem in validate_manifest(directory, spec)]


def test_unknown_operation_fails(tmp_path, definition, spec):
    definition["operation"] = "list-clusters-v2"
    assert any("not in openapi.json" in p for p in _problems(tmp_path, definition, spec))


def test_write_operation_mislabelled_read_fails(tmp_path, definition, spec):
    definition["operation"] = "delete-cluster"
    problems = _problems(tmp_path, definition, spec)
    assert any("which changes state" in p for p in problems)


def test_input_that_is_neither_mapped_nor_filtered_fails(tmp_path, definition, spec):
    # The most likely drafting error: an input the API has never heard of, with
    # no filter block, which would be silently dropped at runtime.
    definition["input"]["properties"]["hostname"] = {
        "type": "string",
        "description": "Cluster hostname.",
    }
    problems = _problems(tmp_path, definition, spec)
    assert any("is not a parameter of list-clusters" in p for p in problems)


def test_filter_on_field_the_api_does_not_return_fails(tmp_path, definition, spec):
    definition["input"]["properties"]["owner"] = {
        "type": "string",
        "description": "Who owns it.",
        "filter": {"field": "owner", "match": "equals"},
    }
    problems = _problems(tmp_path, definition, spec)
    assert any("does not return" in p for p in problems)


def test_include_of_unknown_field_fails(tmp_path, definition, spec):
    definition["output"]["include"].append("cost_per_month")
    problems = _problems(tmp_path, definition, spec)
    assert any("is not in the 200 response" in p for p in problems)


def test_invented_expression_function_fails(tmp_path, definition, spec):
    definition["computed"]["instance_count"]["from"] = "count(instances)"
    problems = _problems(tmp_path, definition, spec)
    # The schema pattern rejects it before the semantic pass even runs.
    assert problems


def test_expression_reading_absent_field_fails(tmp_path, definition, spec):
    definition["computed"]["instance_count"]["from"] = "length(nodes)"
    problems = _problems(tmp_path, definition, spec)
    assert any("does not return" in p for p in problems)


def test_computed_field_colliding_with_a_real_one_fails(tmp_path, definition, spec):
    definition["computed"]["hostname"] = {
        "type": "string",
        "description": "Duplicate of a real field.",
        "from": "label",
    }
    problems = _problems(tmp_path, definition, spec)
    assert any("already exists in the response" in p for p in problems)


def test_path_item_parameters_are_accepted(tmp_path, spec):
    """Most Vultr path params are declared on the path item, not the operation.

    Reading only ``operation.parameters`` would reject every by-id tool, so this
    pins that the whole path is considered.
    """
    tool = {
        "name": "vultr_compute_clusters_get",
        "access": "read",
        "enabled": True,
        "description": (
            "Gets one Vultr Compute Cluster by ID, including its instances and "
            "current state. Do not use this tool for VKE clusters."
        ),
        "operation": "get-cluster",
        "input": {
            "type": "object",
            "required": ["cluster_id"],
            "properties": {
                "cluster_id": {
                    "type": "string",
                    "description": "ID of the cluster to fetch.",
                    "maps_to": "cluster-id",
                }
            },
        },
    }
    assert _problems(tmp_path, tool, spec) == []


def test_required_api_parameter_with_no_input_fails(tmp_path, spec):
    tool = {
        "name": "vultr_compute_clusters_get",
        "access": "read",
        "enabled": True,
        "description": (
            "Gets one Vultr Compute Cluster by ID, including its instances and "
            "current state. Do not use this tool for VKE clusters."
        ),
        "operation": "get-cluster",
        "input": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Cluster label.",
                    "filter": {"field": "label", "match": "equals"},
                }
            },
        },
    }
    problems = _problems(tmp_path, tool, spec)
    assert any("which no input supplies" in p for p in problems)


def test_name_must_carry_the_declared_family(tmp_path, definition, spec):
    """The family prefix is what stops a name being mistakable for another product.

    vultr_clusters_list reads fine on its own and loses the distinction from
    VKE clusters, so the file's declared family is enforced rather than trusted.
    """
    definition["name"] = "vultr_clusters_list"
    problems = _problems(tmp_path, definition, spec)
    assert any("must start with 'vultr_compute_'" in p for p in problems)


def test_an_invented_verb_fails(tmp_path, definition, spec):
    """The verb is what an agent matches on across every product area.

    One tool named `_find` and another `_list` for the same shape, and the
    surface stops being predictable in exactly the way the layer exists to fix.
    """
    definition["name"] = "vultr_compute_clusters_find"
    problems = _problems(tmp_path, definition, spec)
    assert any("not in the verb vocabulary" in p for p in problems)


def test_search_is_no_longer_a_verb(tmp_path, definition, spec):
    """`search` reads like finding one item, which collides with `get`."""
    definition["name"] = "vultr_compute_clusters_search"
    problems = _problems(tmp_path, definition, spec)
    assert any("not in the verb vocabulary" in p for p in problems)


def test_an_unknown_family_fails(tmp_path, definition, spec):
    from vultr_mcp.interface.validator import validate_manifest

    directory = _scratch_interface(tmp_path, definition)
    document = yaml.safe_load((directory / "clusters.yaml").read_text(encoding="utf-8"))
    document["family"] = "widgets"
    (directory / "clusters.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")

    assert [p for p in validate_manifest(directory, spec) if p.is_error]


def test_declared_family_is_required(tmp_path, definition, spec):
    from vultr_mcp.interface.validator import validate_manifest

    directory = _scratch_interface(tmp_path, definition)
    document = yaml.safe_load((directory / "clusters.yaml").read_text(encoding="utf-8"))
    del document["family"]
    (directory / "clusters.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")

    assert [str(p) for p in validate_manifest(directory, spec)]


def test_a_broken_disabled_tool_warns_rather_than_failing(tmp_path, definition, spec):
    """A draft must not be able to stop the server from starting.

    Scaffolded definitions land disabled and unreviewed. They are never
    registered, so their problems cannot reach an agent -- but they are still
    reported, because a draft nobody looks at is how drift gets in.
    """
    from vultr_mcp.interface.validator import validate_manifest

    draft = copy.deepcopy(definition)
    draft["name"] = "vultr_compute_clusters_draft"
    draft["operation"] = "list-clusters-v2-does-not-exist"
    draft["enabled"] = False

    directory = _scratch_interface(tmp_path, [definition, draft])
    problems = validate_manifest(directory, spec)

    assert [p for p in problems if not p.is_error], "the draft should be reported"
    assert not [p for p in problems if p.is_error], "but not as a build failure"

    compiled = compile_interface(directory, spec)
    assert [tool.name for tool in compiled.tools] == ["vultr_compute_clusters_list"]


def test_the_same_problem_is_fatal_once_the_tool_is_enabled(tmp_path, definition, spec):
    draft = copy.deepcopy(definition)
    draft["name"] = "vultr_compute_clusters_draft"
    draft["operation"] = "list-clusters-v2-does-not-exist"
    draft["enabled"] = True

    directory = _scratch_interface(tmp_path, [definition, draft])
    with pytest.raises(InterfaceError):
        compile_interface(directory, spec)


async def test_declining_an_operation_does_not_hide_its_generated_tool():
    """Declining is bookkeeping for drift reports, not suppression.

    list-service-alerts is a read sent as a POST with a required body, which the
    layer cannot model; declining it must not quietly remove it from the
    served surface.
    """
    names = await _tool_names(create_server())
    assert "list_service_alerts" in names


def test_declined_operations_are_compiled_with_their_reasons(compiled):
    declined = {entry.operation_id: entry for entry in compiled.declined}
    assert "list-service-alerts" in declined
    assert declined["list-service-alerts"].product_area == "managed_databases"
    # The reason is for whoever revisits the decision, so it has to say why.
    assert "request body" in declined["list-service-alerts"].reason.lower()


async def test_generated_tools_that_leak_or_cannot_work_are_not_served():
    """Found by the eval: generated tools left exposed beside the curated surface.

    Read_Robot returns a robot account's password; get_custom_subscription and
    read_replication can never build a valid URL; the rest are deprecated reads
    with curated replacements that OAuth tokens are denied anyway.
    """
    names = await _tool_names(create_server())
    for gone in (
        "Read_Robot",
        "get_custom_subscription",
        "read_replication",
        "list_networks",
        "get_network",
        "list_marketplace_app_variables",
    ):
        assert gone not in names, gone
    # A generated read with nothing wrong with it stays.
    assert "Read_Artifact" in names


def test_an_operation_without_an_operation_id_can_be_excluded_by_route(compiled):
    excluded = {entry.operation_id: entry for entry in compiled.excluded}
    robot = excluded["GET /registry/{registry-id}/robot/{robot-name}"]
    assert (robot.method, robot.path_template) == ("GET", "/registry/{registry-id}/robot/{robot-name}")


def test_an_exclusion_naming_no_real_route_fails(tmp_path, definition, spec):
    directory = _scratch_interface(tmp_path, definition)
    area = directory / "clusters.yaml"
    document = yaml.safe_load(area.read_text(encoding="utf-8"))
    document["excluded"] = {"GET /registry/{registry-id}/robots/{robot-name}": {"reason": "A typo in the route, so this would exclude nothing while reading as though it protected something."}}
    area.write_text(yaml.safe_dump(document), encoding="utf-8")

    with pytest.raises(InterfaceError, match="not in openapi.json"):
        compile_interface(directory, spec)


def test_a_stale_decline_warns_without_failing(tmp_path, definition, spec):
    from vultr_mcp.interface.validator import validate_manifest

    directory = _scratch_interface(tmp_path, definition)
    document = yaml.safe_load((directory / "clusters.yaml").read_text(encoding="utf-8"))
    document["declined"] = {
        "get-cluster-that-was-removed": {
            "reason": "Recorded before the operation disappeared from the spec."
        }
    }
    (directory / "clusters.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")

    problems = validate_manifest(directory, spec)
    assert any("the decision is stale" in str(p) for p in problems)
    assert not [p for p in problems if p.is_error]


def test_declining_an_operation_that_also_has_a_tool_fails(tmp_path, definition, spec):
    from vultr_mcp.interface.validator import validate_manifest

    directory = _scratch_interface(tmp_path, definition)
    document = yaml.safe_load((directory / "clusters.yaml").read_text(encoding="utf-8"))
    document["declined"] = {
        "list-clusters": {"reason": "Contradicts the tool defined in this same file."}
    }
    (directory / "clusters.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")

    problems = validate_manifest(directory, spec)
    assert any("also has a tool" in str(p) for p in problems)
    assert [p for p in problems if p.is_error]


def test_compile_refuses_an_invalid_layer(tmp_path, definition, spec):
    definition["operation"] = "list-clusters-v2"
    directory = _scratch_interface(tmp_path, definition)
    with pytest.raises(InterfaceError):
        compile_interface(directory, spec)


# --------------------------------------------------------------------------
# Compilation
# --------------------------------------------------------------------------


def test_compiled_tool_splits_parameters_from_filters(cluster_tool):
    passed = {plan.agent_name: plan.api_name for plan in cluster_tool.parameters}
    filtered = {plan.agent_name for plan in cluster_tool.filters}

    # GET /clusters accepts only per_page and cursor, so everything else has to
    # be applied here.
    assert passed == {"page_size": "per_page", "cursor": "cursor"}
    assert filtered == {"label", "region", "plan", "status", "state", "cluster_type"}


def test_input_schema_hides_layer_directives(cluster_tool):
    for prop in cluster_tool.input_schema["properties"].values():
        assert "maps_to" not in prop
        assert "filter" not in prop
    assert cluster_tool.input_schema["properties"]["page_size"]["default"] == 100


def test_output_plan_keeps_the_container_key(cluster_tool):
    assert cluster_tool.output.container_key == "clusters"
    assert cluster_tool.output.is_collection
    assert "clusters" in cluster_tool.output.envelope_include
    assert "label" in cluster_tool.output.item_include


def test_a_tool_without_an_output_block_still_filters(tmp_path, spec):
    """Finding the results does not depend on declaring how to trim them."""
    directory = _scratch_interface(
        tmp_path,
        {
            "name": "vultr_compute_clusters_list",
            "access": "read",
            "enabled": True,
            "description": (
                "Searches Vultr Compute Clusters by label. Do not use this tool "
                "for VKE or Object Storage clusters."
            ),
            "operation": "list-clusters",
            "input": {
                "type": "object",
                "properties": {
                    "label": {
                        "type": "string",
                        "description": "Text contained in the label.",
                        "filter": {"field": "label", "match": "contains_ci"},
                    }
                },
            },
        },
    )
    tool = compile_interface(directory, spec).tools[0]
    assert tool.output.container_key == "clusters"

    result = runtime.shape_response(_payload("alpha", "beta"), tool, {"label": "alph"})
    assert [item["label"] for item in result["clusters"]] == ["alpha"]
    # Nothing was trimmed, because nothing asked to be.
    assert "hostname" in result["clusters"][0]


def test_pagination_is_detected_from_the_spec(cluster_tool):
    assert cluster_tool.pagination is not None
    assert cluster_tool.pagination.agent_page_param == "page_size"
    assert cluster_tool.pagination.api_page_param == "per_page"


# --------------------------------------------------------------------------
# Runtime: request building and shaping, no I/O.
# --------------------------------------------------------------------------


def test_build_request_renames_and_defaults(cluster_tool):
    path, query = runtime.build_request(cluster_tool, {})
    assert path == "/clusters"
    # The agent said nothing about paging, so the declared default is applied
    # here — MCP clients do not fill in JSON Schema defaults.
    assert query == {"per_page": 100}

    _, query = runtime.build_request(cluster_tool, {"page_size": 7})
    assert query == {"per_page": 7}


def test_build_request_substitutes_path_parameters(tmp_path, spec):
    from vultr_mcp.interface.compiler import compile_interface as compile_layer

    directory = _scratch_interface(
        tmp_path,
        {
            "name": "vultr_compute_clusters_get",
            "access": "read",
            "enabled": True,
            "description": (
                "Gets one Vultr Compute Cluster by ID. Do not use this tool for "
                "VKE clusters."
            ),
            "operation": "get-cluster",
            "input": {
                "type": "object",
                "required": ["cluster_id"],
                "properties": {
                    "cluster_id": {
                        "type": "string",
                        "description": "ID of the cluster.",
                        "maps_to": "cluster-id",
                    }
                },
            },
        },
    )
    tool = compile_layer(directory, spec).tools[0]
    path, query = runtime.build_request(tool, {"cluster_id": "abc/123"})
    assert path == "/clusters/abc%2F123"
    assert query == {}


def test_shaping_trims_fields_and_adds_computed(cluster_tool):
    result = runtime.shape_response(_payload("alpha"), cluster_tool, {})
    item = result["clusters"][0]

    assert item["instance_count"] == 2
    assert "hostname" not in item, "field outside include should be dropped"
    assert "vpc_networks" not in item
    assert item["label"] == "alpha"


def test_filtering_is_case_insensitive_on_label(cluster_tool):
    payload = _payload("Production GPU", "staging", "prod-backup")
    result = runtime.shape_response(payload, cluster_tool, {"label": "PROD"})

    assert [item["label"] for item in result["clusters"]] == [
        "Production GPU",
        "prod-backup",
    ]


def test_filters_are_anded(cluster_tool):
    payload = {
        "clusters": [
            _cluster("one", region="ewr", status="active"),
            _cluster("two", region="lax", status="active"),
            _cluster("three", region="ewr", status="pending"),
        ],
        "meta": {"total": 3, "links": {"next": "", "prev": ""}},
    }
    result = runtime.shape_response(
        payload, cluster_tool, {"region": "ewr", "status": "active"}
    )
    assert [item["label"] for item in result["clusters"]] == ["one"]


def test_filtered_response_reports_what_it_scanned(cluster_tool):
    payload = _payload("alpha", "beta", "gamma", total=3)
    result = runtime.shape_response(payload, cluster_tool, {"label": "alpha"})

    filtered = result["meta"]["filtered"]
    assert filtered == {"matched": 1, "scanned": 3, "complete": True}
    # The API's own total is left alone: it counts the collection, not the match.
    assert result["meta"]["total"] == 3


def test_unfiltered_response_is_not_annotated(cluster_tool):
    result = runtime.shape_response(_payload("alpha"), cluster_tool, {})
    assert "filtered" not in result["meta"]


def test_matches_beyond_page_size_are_truncated_and_flagged(cluster_tool):
    payload = _payload("prod-1", "prod-2", "prod-3")
    result = runtime.shape_response(payload, cluster_tool, {"label": "prod", "page_size": 2})

    assert len(result["clusters"]) == 2
    filtered = result["meta"]["filtered"]
    assert filtered["matched"] == 3
    assert filtered["complete"] is False
    assert "page_size" in filtered["note"]


def test_partial_scan_is_never_reported_as_complete(cluster_tool):
    payload = _payload("prod-1")
    result = runtime.shape_response(
        payload, cluster_tool, {"label": "prod"}, scan={"pages": 10, "complete": False}
    )
    filtered = result["meta"]["filtered"]
    assert filtered["complete"] is False
    assert filtered["pages_fetched"] == 10
    assert "partial count" in filtered["note"]


# --------------------------------------------------------------------------
# Runtime: the fetch policy, against a mocked API.
# --------------------------------------------------------------------------


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="https://api.vultr.example/v2", transport=httpx.MockTransport(handler)
    )


async def test_unfiltered_call_makes_one_request(cluster_tool):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=_payload("alpha", next_cursor="more"))

    async with _client(handler) as client:
        result = await runtime.execute(cluster_tool, {"page_size": 5}, client)

    assert len(calls) == 1
    assert calls[0].url.params["per_page"] == "5"
    assert len(result["clusters"]) == 1


async def test_filtering_pages_through_the_collection(cluster_tool):
    pages = [
        _payload("alpha", "prod-1", next_cursor="page2"),
        _payload("beta", "prod-2", next_cursor=""),
    ]
    seen = []

    def handler(request):
        seen.append(request.url.params.get("cursor"))
        return httpx.Response(200, json=pages[len(seen) - 1])

    async with _client(handler) as client:
        result = await runtime.execute(cluster_tool, {"label": "prod"}, client)

    assert seen == [None, "page2"], "second page fetched with the returned cursor"
    assert [item["label"] for item in result["clusters"]] == ["prod-1", "prod-2"]
    filtered = result["meta"]["filtered"]
    assert filtered == {"matched": 2, "scanned": 4, "complete": True, "pages_fetched": 2}


async def test_paging_stops_at_the_cap_and_says_so(cluster_tool, monkeypatch):
    monkeypatch.setenv("VULTR_MCP_INTERFACE_MAX_PAGES", "2")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=_payload("prod-1", next_cursor="always-more"))

    async with _client(handler) as client:
        result = await runtime.execute(cluster_tool, {"label": "prod"}, client)

    assert len(calls) == 2
    assert result["meta"]["filtered"]["complete"] is False
    assert "partial" in result["meta"]["filtered"]["note"]


async def test_a_container_the_api_does_not_send_is_not_invented(cluster_tool):
    """A wrong container in the spec must not become a fabricated empty field.

    Three live endpoints declare a container they do not send. Auto-paging
    collected `payload[container]` across pages and wrote the result back, so a
    wrong name collected nothing and then assigned it -- making the declared
    container present, so shaping proceeded and the envelope allowlist dropped
    the collection the API really sent. No rows, and nothing raised.
    """
    def handler(request):
        # The collection is here under a name the tool does not expect.
        return httpx.Response(
            200,
            json={
                "clusters_v2": [_cluster("prod-1")],
                "meta": {"total": 1, "links": {"next": "", "prev": ""}},
            },
        )

    async with _client(handler) as client:
        result = await runtime.execute(cluster_tool, {"label": "prod"}, client)

    assert "clusters" not in result, "invented the declared container as an empty list"
    assert result["clusters_v2"] == [_cluster("prod-1")], "real collection altered"


async def test_a_missing_container_is_not_reported_as_a_filtered_scan(cluster_tool):
    """No shaping happened, so meta must not claim a filter ran.

    A fabricated `filtered` block would say the collection was scanned and
    nothing matched, which reads as "you have no production clusters" when the
    truth is that the tool could not find the rows at all.
    """
    def handler(request):
        return httpx.Response(
            200,
            json={
                "clusters_v2": [_cluster("prod-1")],
                "meta": {"total": 1, "links": {"next": "", "prev": ""}},
            },
        )

    async with _client(handler) as client:
        result = await runtime.execute(cluster_tool, {"label": "prod"}, client)

    assert "filtered" not in result.get("meta", {})


async def test_the_container_is_still_written_back_when_it_is_present(cluster_tool):
    """The guard must not disturb the case it was added to protect."""
    pages = [
        _payload("alpha", "prod-1", next_cursor="page2"),
        _payload("beta", "prod-2", next_cursor=""),
    ]
    seen = []

    def handler(request):
        seen.append(request.url.params.get("cursor"))
        return httpx.Response(200, json=pages[len(seen) - 1])

    async with _client(handler) as client:
        result = await runtime.execute(cluster_tool, {"label": "prod"}, client)

    assert [item["label"] for item in result["clusters"]] == ["prod-1", "prod-2"]
    assert result["meta"]["filtered"]["pages_fetched"] == 2


async def test_an_explicit_cursor_disables_auto_paging(cluster_tool):
    """A cursor means the agent is walking pages itself; don't scan under it."""
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=_payload("prod-1", next_cursor="next"))

    async with _client(handler) as client:
        result = await runtime.execute(
            cluster_tool, {"label": "prod", "cursor": "abc"}, client
        )

    assert len(calls) == 1
    assert calls[0].url.params["cursor"] == "abc"
    # One page of a longer collection is not a complete search, and saying so
    # is the difference between a right answer and a confident wrong count.
    assert result["meta"]["filtered"]["complete"] is False


async def test_api_errors_carry_the_api_message(cluster_tool):
    def handler(request):
        return httpx.Response(403, json={"error": "Forbidden: read-only key"})

    async with _client(handler) as client:
        with pytest.raises(runtime.VultrAPIError) as caught:
            await runtime.execute(cluster_tool, {}, client)

    assert "403" in str(caught.value)
    assert "read-only key" in str(caught.value)


async def test_tool_run_returns_the_shaped_payload(cluster_tool):
    def handler(request):
        return httpx.Response(200, json=_payload("alpha"))

    async with _client(handler) as client:
        tool = InterfaceTool.build(cluster_tool, client)
        result = await tool.run({})

    body = json.loads(result.content[0].text)
    assert body["clusters"][0]["instance_count"] == 2


async def test_calling_through_a_client_returns_shaped_json(cluster_tool):
    """The whole path an agent takes: list, call, read the result."""
    from fastmcp import FastMCP

    def handler(request):
        assert request.url.params["per_page"] == "500", "filtered search scans"
        return httpx.Response(200, json=_payload("prod-1", "staging"))

    async with _client(handler) as http_client:
        server = FastMCP("interface-test")
        server.add_tool(InterfaceTool.build(cluster_tool, http_client))
        async with Client(server) as client:
            result = await client.call_tool(CLUSTER_TOOL, {"label": "prod"})

    body = json.loads(result.content[0].text)
    assert [item["label"] for item in body["clusters"]] == ["prod-1"]
    assert body["meta"]["filtered"]["scanned"] == 2


# --------------------------------------------------------------------------
# Scaffolding: drafts a human reviews, never a surface anyone serves.
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def index(spec):
    from vultr_mcp.interface.spec_index import SpecIndex

    return SpecIndex.load(spec)


def test_every_tag_scaffolds_into_something_that_validates(tmp_path, spec, index):
    """The whole point of deriving from the spec: it cannot be wrong about it.

    Run over all 41 tags rather than a sample, because the failures worth
    catching are the odd ones -- an operation with no parameters at all, a
    response field named after a date, a description containing a colon.
    """
    from vultr_mcp.interface.scaffold import scaffold_area, slug
    from vultr_mcp.interface.validator import validate_manifest

    (tmp_path / "schema").mkdir()
    (tmp_path / "schema" / "interface.schema.json").write_text(
        (INTERFACE_DIR / "schema" / "interface.schema.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    tags = sorted({tag for op in index.operations.values() for tag in op.tags})
    areas = {}
    for tag in tags:
        drafted = scaffold_area(tag, "compute", index)
        if not drafted.tool_count:
            continue
        area = slug(tag)
        (tmp_path / f"{area}.yaml").write_text(drafted.text, encoding="utf-8")
        yaml.safe_load(drafted.text)  # must parse
        areas[area] = f"{area}.yaml"

    (tmp_path / "interface.yaml").write_text(
        yaml.safe_dump(
            {
                "version": "scaffold-test",
                "schema": "schema/interface.schema.json",
                "product_areas": areas,
            }
        ),
        encoding="utf-8",
    )

    problems = validate_manifest(tmp_path, spec)
    assert not [p for p in problems if p.is_error], "\n".join(
        str(p) for p in problems if p.is_error
    )


def test_scaffolded_tools_are_disabled_with_stub_descriptions(index):
    from vultr_mcp.interface.scaffold import scaffold_area

    document = yaml.safe_load(scaffold_area("instances", "compute", index).text)
    for tool in document["tools"]:
        assert tool["enabled"] is False
        assert "TODO review" in tool["description"]


def test_scaffolding_withholds_credential_shaped_fields(index):
    """GET /instances returns a live password and a console link.

    A draft that put those in the include list would eventually have one
    accepted, so they are commented out and have to be added back deliberately.
    """
    from vultr_mcp.interface.scaffold import scaffold_area

    drafted = scaffold_area("instances", "compute", index)
    assert set(drafted.withheld_fields) == {"default_password", "kvm"}

    document = yaml.safe_load(drafted.text)
    for tool in document["tools"]:
        include = (tool.get("output") or {}).get("include") or []
        assert "default_password" not in include
        assert "kvm" not in include


def test_scaffolded_names_follow_the_family_convention(index):
    from vultr_mcp.interface.scaffold import tool_name

    names = {
        operation.operation_id: tool_name("compute", "instances", operation)
        for operation in index.operations.values()
        if operation.operation_id in ("list-instances", "get-instance", "get-instance-bandwidth")
    }
    # The same names we arrived at by hand for the two tools that exist.
    assert names["list-instances"] == "vultr_compute_instances_list"
    assert names["get-instance"] == "vultr_compute_instances_get"
    assert names["get-instance-bandwidth"] == "vultr_compute_instances_bandwidth_get"


def test_descriptions_with_yaml_metacharacters_survive(index):
    """'Filter upgrade by type: - all (applications, os, plans)' is a real one."""
    from vultr_mcp.interface.scaffold import scaffold_area

    document = yaml.safe_load(scaffold_area("instances", "compute", index).text)
    upgrades = next(
        tool for tool in document["tools"] if tool["operation"] == "get-instance-upgrades"
    )
    assert "type:" in upgrades["input"]["properties"]["type"]["description"]


# --------------------------------------------------------------------------
# Drift: what the spec grew that nobody has looked at.
# --------------------------------------------------------------------------


def test_drift_reports_only_covered_areas(spec):
    """A report over the whole spec would say 500+ uncovered, which is noise.

    Which areas are covered grows as files are added, so this checks the report
    matches the manifest rather than a remembered list.
    """
    from vultr_mcp.interface.drift import detect_drift

    manifest = yaml.safe_load(
        (INTERFACE_DIR / "interface.yaml").read_text(encoding="utf-8")
    )
    report = detect_drift(INTERFACE_DIR, spec)
    assert {area.product_area for area in report.areas} == set(manifest["product_areas"])
    assert report.areas, "the manifest should cover at least one area"


def test_declined_operations_are_not_reported_as_unreviewed(spec):
    """The whole reason the declined marker exists.

    A report listing every operation somebody already decided about would bury
    anything genuinely new. The exact counts belong to the spec and are free to
    change; what must hold is that a decline keeps an operation out of the
    report and a non-decline does not.
    """
    from vultr_mcp.interface.drift import detect_drift

    report = detect_drift(INTERFACE_DIR, spec)
    instances = next(a for a in report.areas if a.product_area == "instances")

    # instances declines both reads and writes, so both halves of the report
    # have to be checked -- a decline that only quietened one would still bury
    # the operation somewhere.
    unreviewed = {
        ref.operation_id
        for ref in instances.unreviewed_reads + instances.unreviewed_writes
    }
    declared = area_document("instances")["declined"]

    assert instances.declined == len(declared)
    for operation_id in declared:
        assert operation_id not in unreviewed
    # And the other half: something nobody has declined still shows up, or the
    # report would be quiet for the wrong reason.
    assert "create-instance" in unreviewed


def test_a_new_operation_in_a_covered_area_is_reported(tmp_path, definition, spec):
    from vultr_mcp.interface.drift import detect_drift

    directory = _scratch_interface(tmp_path, definition)
    report = detect_drift(directory, spec)
    clusters = next(a for a in report.areas if a.product_area == "clusters")

    assert clusters.served == 1
    # Everything else carrying the clusters tag is unreviewed, by definition.
    # Named rather than enumerated: the spec may add more, and that is the
    # report doing its job rather than a test breaking.
    unreviewed = {ref.operation_id for ref in clusters.unreviewed_reads}
    assert "get-cluster" in unreviewed
    assert "list-clusters" not in unreviewed, "the served operation must be excluded"
    assert not report.is_clean


def test_a_drafted_tool_counts_as_reviewed_not_unreviewed(tmp_path, definition, spec):
    """A scaffolded draft is somebody's work in progress, not a blind spot."""
    from vultr_mcp.interface.drift import detect_drift

    draft = copy.deepcopy(definition)
    draft["name"] = "vultr_compute_clusters_get"
    draft["operation"] = "get-cluster"
    draft["enabled"] = False
    draft["input"] = {
        "type": "object",
        "required": ["cluster_id"],
        "properties": {
            "cluster_id": {
                "type": "string",
                "description": "ID of the cluster.",
                "maps_to": "cluster-id",
            }
        },
    }
    draft.pop("output", None)
    draft.pop("computed", None)

    directory = _scratch_interface(tmp_path, [definition, draft])
    clusters = next(
        a for a in detect_drift(directory, spec).areas if a.product_area == "clusters"
    )

    assert clusters.served == 1
    assert clusters.drafted == 1
    assert "get-cluster" not in {ref.operation_id for ref in clusters.unreviewed_reads}


def test_a_stale_reference_is_reported_as_stale(tmp_path, definition, spec):
    from vultr_mcp.interface.drift import detect_drift

    definition["operation"] = "list-clusters-that-no-longer-exists"
    directory = _scratch_interface(tmp_path, definition)
    report = detect_drift(directory, spec)

    assert report.stale == 1
    clusters = next(a for a in report.areas if a.product_area == "clusters")
    assert clusters.stale == ("list-clusters-that-no-longer-exists",)


def test_deprecated_unreviewed_is_derived_not_hardcoded(spec):
    """Whatever is deprecated AND unaccounted for must show up, and only that.

    Which operations are deprecated belongs to the spec, and how many are
    outstanding belongs to whoever last reviewed a product area -- both move.
    So this asserts the report agrees with the files rather than pinning a
    count, and it holds when the answer is zero.
    """
    from vultr_mcp.interface.drift import detect_drift
    from vultr_mcp.interface.spec_index import SpecIndex

    index = SpecIndex.load(spec)
    report = detect_drift(INTERFACE_DIR, spec)

    for area in report.areas:
        document = area_document(area.product_area)
        accounted = {tool["operation"] for tool in document["tools"]}
        accounted |= set(document.get("declined") or {})
        accounted |= set(document.get("excluded") or {})

        expected = {
            operation.operation_id
            for operation in index.operations.values()
            if area.tag in operation.tags
            and operation.is_deprecated
            and operation.operation_id not in accounted
        }
        reported = {ref.operation_id for ref in area.deprecated_unreviewed}
        assert reported == expected, f"{area.product_area}: {reported} != {expected}"


def test_the_deprecated_marker_renders(spec):
    """Built by hand, so it tests the rendering and not the current backlog."""
    from vultr_mcp.interface.drift import AreaDrift, DriftReport, OperationRef, format_report

    area = AreaDrift(
        product_area="clusters",
        tag="clusters",
        served=1,
        drafted=0,
        declined=0,
        unreviewed_reads=(
            OperationRef("list-old-thing", "GET", "/old", deprecated=True),
            OperationRef("list-new-thing", "GET", "/new", deprecated=False),
        ),
    )
    rendered = format_report(DriftReport(version="test", areas=(area,)))

    assert "list-old-thing" in rendered and "[deprecated]" in rendered
    assert "list-new-thing  GET /new" in rendered.replace("   ", "  ") or (
        "list-new-thing" in rendered
    )
    # The line for the non-deprecated one must not carry the marker.
    line = next(l for l in rendered.splitlines() if "list-new-thing" in l)
    assert "[deprecated]" not in line
    assert "the claim is the spec's" in rendered


def test_a_tool_on_a_deprecated_operation_is_reported(tmp_path, definition, spec, index):
    """Hand-authoring a name for something Vultr is retiring is worth knowing."""
    from vultr_mcp.interface.drift import detect_drift, format_report

    # Any deprecated read the spec currently carries will do.
    victim = next(
        operation
        for operation in index.operations.values()
        if operation.is_deprecated
        and not operation.is_write
        and not operation.has_request_body
    )
    definition["name"] = "vultr_compute_deprecated_thing_get"
    definition["operation"] = victim.operation_id
    definition["input"] = {
        "type": "object",
        "required": [_snake(p.name) for p in victim.parameters.values() if p.location == "path"],
        "properties": {
            _snake(parameter.name): {
                "type": "string",
                "description": f"Path parameter {parameter.name}.",
                "maps_to": parameter.name,
            }
            for parameter in victim.parameters.values()
            if parameter.location == "path"
        },
    }
    definition.pop("output", None)
    definition.pop("computed", None)

    directory = _scratch_interface(tmp_path, definition)
    report = detect_drift(directory, spec)

    assert report.deprecated_in_use == 1
    assert "DEPRECATED but covered by a tool here" in format_report(report)


def test_writes_are_counted_separately_from_reads(spec):
    """Read-only is the shipped posture, so an unreviewed write is not urgent."""
    from vultr_mcp.interface.drift import detect_drift, format_report

    report = detect_drift(INTERFACE_DIR, spec)
    assert report.unreviewed_writes > report.unreviewed_reads

    quiet = format_report(report)
    assert "create-instance" not in quiet
    assert "create-instance" in format_report(report, show_writes=True)


# --------------------------------------------------------------------------
# Wiring: the interface tool replaces the generated one.
# --------------------------------------------------------------------------


async def _tool_names(server) -> list[str]:
    async with Client(server) as client:
        return [tool.name for tool in await client.list_tools()]


async def test_interface_tool_replaces_its_generated_counterpart():
    names = await _tool_names(create_server())
    assert CLUSTER_TOOL in names
    assert "list_clusters" not in names, "one operation must not yield two tools"


async def test_interface_can_be_switched_off():
    names = await _tool_names(create_server(use_interface=False))
    assert CLUSTER_TOOL not in names
    assert "list_clusters" in names


async def test_interface_read_tool_survives_the_read_only_surface():
    assert CLUSTER_TOOL in await _tool_names(create_server())


async def test_category_exclusions_still_apply_to_interface_tools():
    # The layer must not be a way around the category gate: excluding clusters
    # drops the hand-authored tool too, not just the generated ones.
    names = await _tool_names(create_server(exclude_categories={"clusters"}))
    assert CLUSTER_TOOL not in names


async def test_missing_interface_directory_is_not_fatal(tmp_path):
    names = await _tool_names(create_server(interface_dir=tmp_path))
    assert "list_clusters" in names


# --------------------------------------------------------------------------
# Unwrapped responses, and the credentials they used to carry.
# --------------------------------------------------------------------------


def test_audit_log_credentials_are_shaped_out(compiled):
    """The whole reason the logs category came back onto the surface.

    ListAuditLogs returns the S3 access key and secret key for the bucket audit
    data is delivered to. Excluding the category was the blunt fix; this is the
    exact one, and it has to keep holding.
    """
    tool = next(
        t for t in compiled.tools if t.name == "vultr_account_audit_log_subscriptions_list"
    )
    payload = {
        "subscriptions": [
            {
                "id": "sub-1",
                "label": "prod audit",
                "bucket_name": "audit-prod",
                "s3_hostname": "ewr1.vultrobjects.com",
                "s3_access_key": "AKIAREALLOOKINGKEY",
                "s3_secret_key": "sUp3r-s3cr3t-value",
            }
        ]
    }
    shaped = runtime.shape_response(payload, tool, {})
    row = shaped["subscriptions"][0]

    assert "s3_access_key" not in row
    assert "s3_secret_key" not in row
    assert "AKIAREALLOOKINGKEY" not in json.dumps(shaped)
    assert "sUp3r-s3cr3t-value" not in json.dumps(shaped)
    # and the useful half survived
    assert row["bucket_name"] == "audit-prod"
    assert row["s3_hostname"] == "ewr1.vultrobjects.com"


def test_an_unwrapped_response_is_shaped_at_the_top_level(compiled):
    """GetAuditLog returns the subscription itself, not a wrapper around one.

    The shape reader used to call that "no readable schema", which left nothing
    to allowlist against and no way to withhold anything.
    """
    tool = next(
        t for t in compiled.tools if t.name == "vultr_account_audit_log_subscriptions_get"
    )
    assert tool.output.unwrapped, "GetAuditLog's 200 is the resource itself"

    payload = {
        "id": "sub-1",
        "label": "prod audit",
        "bucket_name": "audit-prod",
        "s3_access_key": "AKIAREALLOOKINGKEY",
        "s3_secret_key": "sUp3r-s3cr3t-value",
    }
    shaped = runtime.shape_response(payload, tool, {})

    assert shaped["id"] == "sub-1"
    assert shaped["label"] == "prod audit"
    assert "s3_access_key" not in shaped
    assert "s3_secret_key" not in shaped


def test_marketplace_vendor_keeps_the_vendor_the_api_nests(compiled):
    """The spec documents the vendor fields unwrapped; the API nests them under ``vendor``.

    An allowlist built from the spec ran at the top level and returned ``{}``,
    which an agent faithfully reported as "no vendor configured".
    """
    tool = next(t for t in compiled.tools if t.name == "vultr_marketplace_vendor_get")
    payload = {
        "vendor": {
            "vendor_name": "testVendor",
            "x_handle": "vultr",
            "website_url": "https://vultr.com",
            "git_url": "https://github.com/vultr",
            "slack_url": "https://vultr.slack.com",
        }
    }

    assert runtime.shape_response(copy.deepcopy(payload), tool, {}) == payload


async def test_no_generated_logs_tool_survives():
    """Exclusion is per-category; replacement is per-operation.

    Re-admitting the category is only safe while every read in it is covered.
    An uncovered one would return as its generated self, credentials included.
    """
    names = set(await _tool_names(create_server()))
    for generated in ("ListAuditLogs", "GetAuditLog", "ListAuditLogsClusters", "list_logs"):
        assert generated not in names, f"{generated} is unshaped and back on the surface"


def test_options_operations_count_as_writes(spec):
    """Vultr's docker-credentials routes mint credentials despite the verb.

    The generated surface drops them via WRITE_METHODS. The interface layer
    listed only POST/PUT/PATCH/DELETE, so it would have *required*
    ``access: read`` on one -- and a read-only server keeps read tools, walking
    a credential-minting operation back onto the safe surface.
    """
    from vultr_mcp.interface.spec_index import SpecIndex

    index = SpecIndex.load(spec)
    for operation_id in (
        "create-registry-docker-credentials",
        "create-registry-kubernetes-docker-credentials",
    ):
        operation = index.get(operation_id)
        assert operation.method == "options"
        assert operation.is_write, f"{operation_id} mints credentials; it is not a read"


def test_kafka_urls_carrying_the_admin_password_are_withheld(compiled):
    """Vultr embeds the Kafka admin password in the REST and schema registry URLs.

    Found by the eval: vultr_database_clusters_get returned both, so any agent
    reading a Kafka cluster was handed its admin credentials.
    """
    tool = next(t for t in compiled.tools if t.name == "vultr_database_clusters_get")
    payload = {
        "database": {
            "id": "db1",
            "label": "events",
            "database_engine": "kafka",
            "enable_kafka_rest": True,
            "enable_schema_registry": True,
            "kafka_rest_uri": "https://vultradmin:KAFKA-ADMIN-PASSWORD@kafka-rest.example.vultrdb.com:443",
            "schema_registry_uri": "https://vultradmin:KAFKA-ADMIN-PASSWORD@schema.example.vultrdb.com:443",
        }
    }

    shaped = runtime.shape_response(copy.deepcopy(payload), tool, {})

    assert "KAFKA-ADMIN-PASSWORD" not in json.dumps(shaped)
    assert shaped["database"]["enable_kafka_rest"] is True
    assert shaped["database"]["enable_schema_registry"] is True


def test_log_metadata_carrying_request_bodies_is_withheld(compiled):
    """Found in a production check: every log line carried the caller's IP, user ID and full request body."""
    tool = next(t for t in compiled.tools if t.name == "vultr_account_logs_list")
    payload = {
        "logs": [
            {
                "timestamp": "2026-10-15T06:15:30+00:00",
                "log_level": "debug",
                "message": "Instance created",
                "resource_type": "instances",
                "resource_id": "i-1",
                "metadata": {"ip_address": "203.0.113.9", "request_body": '{"root_pass": "LOG-SECRET"}'},
            }
        ]
    }

    shaped = runtime.shape_response(copy.deepcopy(payload), tool, {"start_time": "2026-10-15T00:00:00Z"})

    assert "LOG-SECRET" not in json.dumps(shaped)
    assert "203.0.113.9" not in json.dumps(shaped)
    assert shaped["logs"][0]["message"] == "Instance created"


def test_vke_application_config_carrying_chart_values_is_withheld(compiled):
    """A deployment's config is its Helm values, which commonly hold chart passwords."""
    tool = next(t for t in compiled.tools if t.name == "vultr_kubernetes_clusters_applications_get")
    payload = {"app_deployment": {"id": "d-1", "app_name": "Bitnami NGINX", "status": "active", "config": "auth: {password: HELM-SECRET}"}}

    shaped = runtime.shape_response(copy.deepcopy(payload), tool, {"vke_id": "c-1", "application_id": "d-1"})

    assert "HELM-SECRET" not in json.dumps(shaped)
    assert shaped["app_deployment"]["status"] == "active"


def test_the_bare_metal_reverse_ipv6_read_the_api_refuses_is_excluded(compiled):
    """The spec documents a GET on a POST-only path, so its generated tool always answered 405."""
    excluded = {entry.operation_id: entry for entry in compiled.excluded}

    assert (excluded["list-baremetal-reverse-ipv6"].method, excluded["list-baremetal-reverse-ipv6"].path_template) == (
        "GET",
        "/bare-metals/{baremetal-id}/ipv4/reverse/default",
    )


def test_nested_credentials_are_dropped_with_their_parent(compiled):
    """include allowlists the top level; a nested object comes through whole.

    Every container registry carries root_user.password one level down, which a
    flat scan of response fields cannot see. There is no way to keep
    root_user.username and drop root_user.password, so the whole object goes.
    """
    tool = next(t for t in compiled.tools if t.name == "vultr_registry_registries_list")
    payload = {
        "registries": [
            {
                "id": "r1",
                "name": "prod",
                "storage": {"allowed": 10, "used": 2},
                "root_user": {"username": "admin", "password": "ROOT-PASSWORD-HERE"},
            }
        ]
    }
    shaped = runtime.shape_response(payload, tool, {})

    assert "root_user" not in shaped["registries"][0]
    assert "ROOT-PASSWORD-HERE" not in json.dumps(shaped)
    # the useful nested object survives
    assert shaped["registries"][0]["storage"] == {"allowed": 10, "used": 2}


def test_a_response_carrying_scalars_is_not_an_envelope(spec):
    """GET /registry/{id} returns the registry, not a wrapper around one.

    Reading one of its nested objects as the container would shape the wrong
    level -- and would leave root_user in the envelope untouched.
    """
    from vultr_mcp.interface.spec_index import SpecIndex

    index = SpecIndex.load(spec)
    assert index.get("read-registry").response.unwrapped
    # A true wrapper still reads as one.
    assert index.get("get-instance").response.container_key == "instance"
    assert not index.get("get-instance").response.unwrapped


# --------------------------------------------------------------------------
# An area split over several files. Large areas (instances) are broken up for
# readability, but must stay ONE product area: drift matches an area name
# against an OpenAPI tag, so siblings would match no tag and each file's
# operations would be reported as drift in the others.
# --------------------------------------------------------------------------


def _split_scratch_interface(tmp_path: Path, first: dict, second: dict) -> Path:
    """A scratch directory whose single area is spread over two files."""
    schema = json.loads(
        (INTERFACE_DIR / "schema" / "interface.schema.json").read_text(encoding="utf-8")
    )
    (tmp_path / "schema").mkdir()
    (tmp_path / "schema" / "interface.schema.json").write_text(
        json.dumps(schema), encoding="utf-8"
    )
    (tmp_path / "clusters").mkdir()
    (tmp_path / "interface.yaml").write_text(
        yaml.safe_dump(
            {
                "version": "test",
                "schema": "schema/interface.schema.json",
                "product_areas": {
                    "clusters": ["clusters/core.yaml", "clusters/extra.yaml"]
                },
            }
        ),
        encoding="utf-8",
    )
    for name, tools in (("core", [first]), ("extra", [second])):
        (tmp_path / "clusters" / f"{name}.yaml").write_text(
            yaml.safe_dump(
                {"product_area": "clusters", "family": "compute", "tools": tools}
            ),
            encoding="utf-8",
        )
    return tmp_path


@pytest.fixture
def second_definition() -> dict:
    """A second shipped tool from the same area, for the split fixtures."""
    return copy.deepcopy(area_document("clusters")["tools"][1])


def test_a_split_area_compiles_every_file(tmp_path, definition, second_definition, spec):
    directory = _split_scratch_interface(tmp_path, definition, second_definition)
    compiled = compile_interface(directory, spec)

    assert {tool.name for tool in compiled.tools} == {
        definition["name"],
        second_definition["name"],
    }
    # Both halves are the same area, whichever file they came from.
    assert {tool.product_area for tool in compiled.tools} == {"clusters"}


def test_a_split_area_is_measured_as_one_area(
    tmp_path, definition, second_definition, spec
):
    """The reason this must stay one area rather than becoming two."""
    from vultr_mcp.interface.drift import detect_drift

    directory = _split_scratch_interface(tmp_path, definition, second_definition)
    report = detect_drift(directory, spec)

    assert len(report.areas) == 1
    area = report.areas[0]
    assert area.tag is not None, "a split area must still match its OpenAPI tag"
    assert area.served == 2, "both files count toward the one area"
    # The failure this guards: a sibling's operation reported as undetected.
    unreviewed = {
        ref.operation_id for ref in area.unreviewed_reads + area.unreviewed_writes
    }
    assert second_definition["operation"] not in unreviewed


def test_a_name_collision_between_sibling_files_is_caught(tmp_path, definition, spec):
    """Splitting a file must not open a way to define one name twice."""
    from vultr_mcp.interface.validator import validate_manifest

    directory = _split_scratch_interface(tmp_path, definition, copy.deepcopy(definition))
    problems = [str(problem) for problem in validate_manifest(directory, spec)]

    assert any("already defined in" in problem for problem in problems)


def test_every_shipped_split_area_holds_together(spec):
    """The split areas as they actually ship, whichever ones those are."""
    manifest = yaml.safe_load(
        (INTERFACE_DIR / "interface.yaml").read_text(encoding="utf-8")
    )
    split = {
        area: entry
        for area, entry in manifest["product_areas"].items()
        if not isinstance(entry, str)
    }
    assert split, "the multi-file form is unused; this test is measuring nothing"

    compiled = compile_interface(INTERFACE_DIR, spec)
    for area, entry in split.items():
        # Every file is its own document, and all of them claim the same area
        # and family -- the validator rejects a mismatch, so this is the
        # positive case for what ships.
        families = set()
        for path in area_files(INTERFACE_DIR, entry):
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            assert document["product_area"] == area, path
            families.add(document["family"])
        assert len(families) == 1, f"{area} declares more than one family"

        served = {tool.name for tool in compiled.tools if tool.product_area == area}
        assert len(served) == len(area_document(area)["tools"]), area


def test_no_area_file_is_unreasonably_long():
    """Why the split exists: a file nobody wants to open is the failure.

    Generous on purpose -- this is a smell threshold, not a style rule. It
    catches an area growing back into a 1,200-line file, which is what the
    directory form was introduced to fix.
    """
    too_long = {
        path.relative_to(INTERFACE_DIR).as_posix(): len(
            path.read_text(encoding="utf-8").splitlines()
        )
        for path in INTERFACE_DIR.rglob("*.yaml")
        if path.name != "interface.yaml" and "schema" not in path.parts
    }
    over = {name: n for name, n in too_long.items() if n > 450}
    assert not over, f"split these into a directory for the area: {over}"


# --------------------------------------------------------------------------
# Exclusion: the one block that removes an operation from the surface.
# Declining is bookkeeping and leaves the generated tool served; excluding
# drops it. The distinction is the whole point, so it is what these pin.
# --------------------------------------------------------------------------


def _excluding(tmp_path: Path, definition: dict, operation_id: str, reason: str) -> Path:
    """A scratch area that serves one tool and excludes one operation."""
    directory = _scratch_interface(tmp_path, definition)
    document = yaml.safe_load((directory / "clusters.yaml").read_text(encoding="utf-8"))
    document["excluded"] = {operation_id: {"reason": reason}}
    (directory / "clusters.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return directory


REASON = (
    "Serving this operation is itself the harm, which is the bar for excluding "
    "rather than declining it."
)


def test_an_excluded_operation_compiles_with_its_route(tmp_path, definition, spec):
    """The route map matches on method and path, so both must survive."""
    directory = _excluding(tmp_path, definition, "delete-cluster", REASON)
    compiled = compile_interface(directory, spec)

    assert [e.operation_id for e in compiled.excluded] == ["delete-cluster"]
    excluded = compiled.excluded[0]
    assert excluded.method == "DELETE"
    assert excluded.path_template == "/clusters/{cluster-id}"
    assert excluded.product_area == "clusters"


def test_excluding_an_operation_that_also_has_a_tool_fails(tmp_path, definition, spec):
    """The tool would be served, so the exclusion would protect nothing."""
    from vultr_mcp.interface.validator import validate_manifest

    directory = _excluding(tmp_path, definition, definition["operation"], REASON)
    problems = validate_manifest(directory, spec)

    assert any("also has a tool" in str(p) for p in problems)
    assert [p for p in problems if p.is_error]


def test_excluding_and_declining_the_same_operation_fails(tmp_path, definition, spec):
    """Opposite decisions on one operation means nobody decided."""
    from vultr_mcp.interface.validator import validate_manifest

    directory = _excluding(tmp_path, definition, "delete-cluster", REASON)
    document = yaml.safe_load((directory / "clusters.yaml").read_text(encoding="utf-8"))
    document["declined"] = {"delete-cluster": {"reason": "Contradicts the exclusion."}}
    (directory / "clusters.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")

    problems = validate_manifest(directory, spec)
    assert any("both declined and excluded" in str(p) for p in problems)
    assert [p for p in problems if p.is_error]


def test_an_exclusion_that_matches_nothing_is_an_error(tmp_path, definition, spec):
    """A stale decline is a warning; a stale exclusion is a lie.

    It reads as protection that is not there, so it fails the build rather than
    warning -- the opposite of how a stale decline is treated.
    """
    from vultr_mcp.interface.validator import validate_manifest

    directory = _excluding(tmp_path, definition, "delete-cluster-v2", REASON)
    problems = validate_manifest(directory, spec)

    assert any("excludes nothing" in str(p) for p in problems)
    assert [p for p in problems if p.is_error]


def test_an_excluded_operation_counts_as_reviewed_not_drift(tmp_path, definition, spec):
    """Excluding is the strongest decision, so drift must not call it unreviewed."""
    from vultr_mcp.interface.drift import detect_drift

    directory = _excluding(tmp_path, definition, "delete-cluster", REASON)
    report = detect_drift(directory, spec)

    area = next(a for a in report.areas if a.product_area == "clusters")
    assert area.excluded == 1
    unreviewed = {
        ref.operation_id for ref in area.unreviewed_reads + area.unreviewed_writes
    }
    assert "delete-cluster" not in unreviewed


def test_the_shipped_exclusion_removes_the_tool_from_the_surface(spec):
    """purge-pullzone: a state change Vultr serves over GET.

    The read-only gate classifies by HTTP method, so it reads as safe and would
    be served. Declining would not remove it -- a decline leaves the generated
    tool exposed -- which is why the exclusion mechanism exists at all.
    """
    import asyncio

    compiled = compile_interface(INTERFACE_DIR, spec)
    excluded = {e.operation_id for e in compiled.excluded}
    assert "purge-pullzone" in excluded

    async def served() -> set[str]:
        server = create_server(spec)
        async with Client(server) as client:
            return {tool.name for tool in await client.list_tools()}

    names = asyncio.run(served())
    assert not [n for n in names if "purge" in n.lower()], (
        "purge-pullzone is still reachable; the exclusion is not wired to the "
        "route maps"
    )


# --------------------------------------------------------------------------
# A path parameter that never arrived.
# --------------------------------------------------------------------------


def test_missing_path_parameter_is_an_error_not_a_templated_url(compiled):
    """Never send a placeholder upstream as though it were an id.

    Observed in the field: a caller supplying `cluster_id` to a tool whose
    parameter is `vke_id` produced `GET /kubernetes/clusters/{vke-id}/resources`
    against the API, which answered 404 "Invalid resource ID" -- a message that
    reads as "your cluster does not exist" and sent two people looking at the
    wrong layer. The caller's mistake has to surface as the caller's mistake.
    """
    tool = next(
        t for t in compiled.tools if t.name == "vultr_kubernetes_clusters_resources_get"
    )

    with pytest.raises(ValueError) as caught:
        runtime.build_request(tool, {"cluster_id": "8534d058-8bd9-45dc-96df-c79b46a3e543"})

    # Audit counts an ArgumentError as the caller's fault; a plain ValueError was counted as the server's.
    assert isinstance(caught.value, runtime.ArgumentError)
    message = str(caught.value)
    assert tool.name in message
    # The message has to name the argument, or it cannot be acted on.
    assert "vke_id" in message


def test_a_supplied_path_parameter_still_resolves(compiled):
    """The fix must not break the ordinary case it guards."""
    tool = next(
        t for t in compiled.tools if t.name == "vultr_kubernetes_clusters_resources_get"
    )
    path, _ = runtime.build_request(tool, {"vke_id": "8534d058-8bd9-45dc-96df-c79b46a3e543"})

    assert path == "/kubernetes/clusters/8534d058-8bd9-45dc-96df-c79b46a3e543/resources"
    assert "{" not in path


# --------------------------------------------------------------------------
# An argument the tool does not have.
# --------------------------------------------------------------------------
#
# The cases are the real ones from the eval harness's audit records: 5 of 2,014
# calls used an argument name the tool lacks, and 4 of those "succeeded" by
# silently ignoring it.


def _tool(compiled, name):
    return next(t for t in compiled.tools if t.name == name)


def test_a_wrong_name_for_the_one_required_argument_is_named_and_corrected(compiled):
    """The VKE resources ticket: cluster_id where the tool takes vke_id."""
    tool = _tool(compiled, "vultr_kubernetes_clusters_resources_get")
    with pytest.raises(runtime.ArgumentError) as caught:
        runtime.check_arguments(tool, {"cluster_id": "8534d058-8bd9-45dc-96df-c79b46a3e543"})
    assert str(caught.value) == (
        "vultr_kubernetes_clusters_resources_get has no argument 'cluster_id' "
        "(did you mean 'vke_id'?). It accepts: vke_id (required)."
    )


def test_an_unsupported_filter_is_refused_rather_than_silently_ignored(compiled):
    """label_contains on a tool with only label returned the unfiltered list,
    and the agent reported it as filtered. No guess: steering it to the exact
    `label` filter would answer a question it did not ask."""
    tool = _tool(compiled, "vultr_storage_blocks_list")
    with pytest.raises(runtime.ArgumentError) as caught:
        runtime.check_arguments(tool, {"label_contains": "KEEP"})
    message = str(caught.value)
    assert "'label_contains'" in message and "did you mean" not in message
    assert "label" in message.split("It accepts:")[1]


def test_the_accepted_names_make_the_retry_obvious(compiled):
    """per_page is page_size here; the list says so without a guess."""
    tool = _tool(compiled, "vultr_compute_baremetal_list")
    with pytest.raises(runtime.ArgumentError) as caught:
        runtime.check_arguments(tool, {"per_page": 100})
    assert "page_size" in str(caught.value).split("It accepts:")[1]


def test_a_close_misspelling_gets_a_suggestion(compiled):
    tool = _tool(compiled, "vultr_kubernetes_clusters_resources_get")
    with pytest.raises(runtime.ArgumentError) as caught:
        runtime.check_arguments(tool, {"vke_id": "x", "vkeid": "y"})
    assert "(did you mean 'vke_id'?)" in str(caught.value)


def test_an_empty_stray_argument_asks_for_nothing_and_is_allowed(compiled):
    tool = _tool(compiled, "vultr_kubernetes_clusters_resources_get")
    runtime.check_arguments(tool, {"vke_id": "8534d058", "cluster_id": None, "extra": ""})


def test_correct_arguments_pass(compiled):
    tool = _tool(compiled, "vultr_compute_baremetal_list")
    runtime.check_arguments(tool, {"page_size": 50, "label": "web"})


async def test_a_refused_call_never_reaches_the_api(compiled):
    tool = _tool(compiled, "vultr_kubernetes_clusters_resources_get")

    def refuse(request):
        raise AssertionError(f"an API call was made: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse), base_url="https://api.test/v2") as client:
        with pytest.raises(runtime.ArgumentError):
            await runtime.execute(tool, {"cluster_id": "8534d058"}, client)


async def test_a_refused_argument_is_the_callers_fault_in_the_audit_record(capsys, monkeypatch):
    """Not ours: an eval that separates model mistakes from infrastructure
    failures reads the fault field to do it."""
    import json as _json

    from fastmcp import Client as _Client

    from vultr_mcp.server import load_spec

    monkeypatch.setenv("VULTR_MCP_AUDIT_LOG", "true")
    server = create_server(load_spec())
    async with _Client(server) as client:
        result = await client.call_tool(
            "vultr_kubernetes_clusters_resources_get", {"cluster_id": "8534d058"}, raise_on_error=False
        )
    assert result.is_error
    # STDIO by default, so the record is on stderr: stdout is the protocol.
    records = [_json.loads(l) for l in capsys.readouterr().err.splitlines() if '"mcp.tool_call"' in l]
    assert records[-1]["fault"] == "caller"
    assert "ArgumentError" in records[-1]["error_chain"]


def test_the_instance_list_names_the_application_it_runs(compiled):
    """A Marketplace instance is identified only by image_id / app_id.

    It is typically deployed with no label and the hostname "vultr.guest", and
    its os reads as the base system, so without these the list cannot tell a
    Minecraft server from an OpenClaw box and an agent has to fetch every
    instance to find one. Found testing the live /instances route, 2026-09-28.
    """
    tool = next(t for t in compiled.tools if t.name == "vultr_compute_instances_list")
    assert {"image_id", "app_id"} <= set(tool.output.item_include)

    getter = next(t for t in compiled.tools if t.name == "vultr_compute_instances_get")
    omitted = getter.description.split("Call this one for what the list omits:")[1].split(".")[0]
    assert "image_id" not in omitted and "app_id" not in omitted, (
        "the get tool still tells agents the list omits fields it now returns"
    )


# Operations that return something an agent could act with rather than
# information: an admin kubeconfig, a console session, and cloud-init payloads
# that routinely carry tokens and passwords. Decided 2026-09-28: the server gives
# information, never a credential. Excluded, so neither a hand-authored nor the
# generated tool is served.
CREDENTIAL_OPERATIONS = {
    "get-kubernetes-clusters-config",
    "get-bare-metal-vnc",
    "get-bare-metal-userdata",
    "get-instance-userdata",
    "get-vpn-endpoint-config",
}


def test_operations_that_hand_out_access_are_excluded(compiled):
    excluded = {e.operation_id for e in compiled.excluded}
    assert CREDENTIAL_OPERATIONS <= excluded
    served = {t.operation_id for t in compiled.tools}
    assert not CREDENTIAL_OPERATIONS & served


def test_no_startup_script_tool_returns_the_body(compiled):
    """Script bodies are where node tokens and join passwords live."""
    for name in ("vultr_compute_startup_scripts_list", "vultr_compute_startup_scripts_get"):
        tool = next(t for t in compiled.tools if t.name == name)
        allowed = set(tool.output.item_include or ()) | set(tool.output.envelope_include or ())
        assert "script" not in allowed, f"{name} returns the script body"


def test_every_area_lives_under_its_endpoints_directory():
    """interface/<endpoint>/ holds what /mcp/<endpoint> serves.

    The layout follows ENDPOINT_GROUPS so someone looking for what an endpoint
    serves finds it in one directory. Nothing enforces that at runtime -- the
    compiler only resolves the manifest's paths -- so this does.
    """
    import yaml

    from vultr_mcp.app import ENDPOINT_GROUPS

    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "interface" / "interface.yaml").read_text(encoding="utf-8"))
    group_of = {c: g for g, cats in ENDPOINT_GROUPS.items() for c in cats}
    misplaced = []
    for area, files in manifest["product_areas"].items():
        group = group_of.get(area.replace("_", "-"))
        assert group, f"area {area!r} belongs to no endpoint group"
        for path in [files] if isinstance(files, str) else files:
            if not path.startswith(f"{group}/"):
                misplaced.append(f"{path} (area {area}) belongs under {group}/")
    assert not misplaced, "\n".join(misplaced)

"""Cloud VPN tools, shaped from responses laid out the way api.vultr.com builds them."""

from __future__ import annotations

from pathlib import Path

import pytest

from vultr_mcp.interface import runtime
from vultr_mcp.interface.compiler import compile_interface
from vultr_mcp.server import load_spec

INTERFACE_DIR = Path(__file__).resolve().parent.parent / "interface"


@pytest.fixture(scope="module")
def compiled():
    return compile_interface(INTERFACE_DIR, load_spec())


@pytest.fixture(scope="module")
def tools(compiled):
    return {tool.name: tool for tool in compiled.tools if tool.name.startswith(("vultr_network_vpn", "vultr_network_vpns"))}


def _vpn(vpn_id: str, vpc_id: str, protocol: str) -> dict:
    return {
        "id": vpn_id, "vpc_id": vpc_id, "nat_gateway_id": "natgw-1", "label": vpn_id, "status": "active",
        "date_created": "2026-07-14 08:48:19", "protocol": protocol, "subnet": "11.1.112.0", "subnet_prefix": 20,
        "public_key": "SERVERPUB=" if protocol == "wireguard" else "", "billing": {"charges": 0, "monthly": 0},
    }


def _wireguard_endpoint() -> dict:
    return {
        "id": "ep-wg", "label": "user1", "created_at": "2026-07-14 08:49:35", "updated_at": "2026-07-14 08:49:35",
        "remote_subnets": [],
        "config": {"ip_address": "11.1.112.1", "private_key": "SECRET-PRIVATE=", "public_key": "CLIENTPUB=",
                   "server_public_key": "SERVERPUB=", "pre_shared_key": "SECRET-PSK="},
    }


def _ipsec_endpoint() -> dict:
    return {
        "id": "ep-ipsec", "label": "site-b", "created_at": "2026-07-16 14:14:30", "updated_at": "2026-07-16 14:14:30",
        "remote_subnets": [{"subnet": "10.1.0.0", "subnet_prefix": 24}],
        "config": {"ip_address": "54.0.6.3", "pre_shared_key": "SECRET-PSK=", "remote_identifier": "54.0.6.3"},
    }


def test_all_four_tools_compile(tools):
    assert set(tools) == {"vultr_network_vpns_list", "vultr_network_vpns_get",
                          "vultr_network_vpn_endpoints_list", "vultr_network_vpn_endpoints_get"}


def test_the_config_file_is_never_served(compiled):
    """The client config file carries the endpoint's private key or pre-shared key."""
    assert "get-vpn-endpoint-config" in {e.operation_id for e in compiled.excluded}
    assert "get-vpn-endpoint-config" not in {t.operation_id for t in compiled.tools}


def test_vpn_filters_apply_to_the_listed_vpns(tools):
    payload = {"vpns": [_vpn("a", "vpc-1", "wireguard"), _vpn("b", "vpc-2", "ipsec"), _vpn("c", "vpc-1", "openvpn")],
               "meta": {"total": 3, "links": {"next": "", "prev": ""}}}
    rows = runtime.shape_response(payload, tools["vultr_network_vpns_list"], {"vpc_id": "vpc-1", "protocol": "openvpn"})["vpns"]
    assert [row["id"] for row in rows] == ["c"]
    assert rows[0]["nat_gateway_id"] == "natgw-1"


def test_endpoint_keys_never_reach_the_agent(tools):
    payload = {"endpoints": [_wireguard_endpoint(), _ipsec_endpoint()], "meta": {"total": 2, "links": {"next": "", "prev": ""}}}
    result = runtime.shape_response(payload, tools["vultr_network_vpn_endpoints_list"], {})
    assert "SECRET" not in repr(result)
    wireguard, ipsec = result["endpoints"]
    assert (wireguard["ip_address"], wireguard["public_key"]) == ("11.1.112.1", "CLIENTPUB=")
    assert ipsec["ip_address"] == "54.0.6.3" and "public_key" not in ipsec
    assert ipsec["remote_subnets"] == [{"subnet": "10.1.0.0", "subnet_prefix": 24}]
    assert all("config" not in row for row in result["endpoints"])


def test_get_shapes_one_endpoint_the_same_way(tools):
    shaped = runtime.shape_response({"endpoint": _wireguard_endpoint()}, tools["vultr_network_vpn_endpoints_get"], {})
    assert "SECRET" not in repr(shaped)
    assert shaped["endpoint"]["ip_address"] == "11.1.112.1"

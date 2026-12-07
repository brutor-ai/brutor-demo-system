"""setup.py asks the Control Plane to discover an MCP server's tools with no request
body. The body of that call is an administrator's review of metadata a scan refused
(`metadata_hash` and `reason`, both required): `{}` is a review with neither, and the
Control Plane answers it 422."""

import setup
from test_release_identity import FakeCP, provisioner

SID = "mcp-1"
DISCOVER = f"/v1/admin/mcp-servers/{SID}/discover-capabilities"


def test_discovery_sends_no_body_and_reads_the_tools():
    cp = FakeCP({
        ("POST", DISCOVER): {"success": True, "discovered": True},
        ("GET", f"/v1/admin/mcp-servers/{SID}"): {"server": {"capabilities": {"tools": [{"name": "a"}, {"name": "b"}]}}},
    })
    assert provisioner(cp)._discover("bureau", SID) == ["a", "b"]
    assert cp.writes() == [("POST", DISCOVER, None)]

"""Seeded NetOps Markdown knowledge base chunked via chunk_markdown()."""
from __future__ import annotations

from src.ingestion.chunker import chunk_markdown

RAW_NETOPS_DOCS = [
    {
        "source": "rfc2328-troubleshoot",
        "section": "ospf-adjacency-mtu",
        "trust_tier": "rfc-verified",
        "markdown": """# OSPF Adjacency Troubleshooting (RFC 2328)
OSPF neighbor troubleshooting: use `show ip ospf neighbor` to verify FULL state.
If stuck in EXSTART or EXCHANGE, check interface MTU parity on both peers with `show interfaces status` and `show ip ospf interface`.
RFC 2328 defines OSPF adjacency states (Down, Init, 2-Way, ExStart, Exchange, Loading, Full).
Area mismatches, subnet mask mismatches, or hello/dead timer drift also stall neighbors before FULL.""",
    },
    {
        "source": "iosxe-interface",
        "section": "interface-addressing",
        "trust_tier": "runbook-verified",
        "markdown": """# Cisco IOS-XE Interface Configuration Runbook
IOS-XE interface config: enter `configure terminal`, select `interface GigabitEthernet1`, assign `ip address 10.0.0.1 255.255.255.0`, and bring the link up with `no shutdown`.
Verify applied addressing and state with `show running-config interface GigabitEthernet1` and `show ip interface brief`.
Always stage configuration changes in read-only review before applying to production routers.""",
    },
    {
        "source": "rfc4271-bgp",
        "section": "bgp-peering-selection",
        "trust_tier": "rfc-verified",
        "markdown": """# BGP Path Selection & Peering (RFC 4271)
BGP basics: eBGP uses TCP 179 for session transport. Check active peers and prefixes with `show ip bgp summary` and `show ip bgp neighbors`.
RFC 4271 describes BGP path selection order: highest Local Preference, shortest AS_PATH, lowest Origin, lowest MED, eBGP over iBGP, lowest IGP metric to next-hop, and lowest Router ID.
TCP 179 ACL drops or BGP ASN mismatches cause peering flaps between Idle and Active.""",
    },
    {
        "source": "diagnostics-ping",
        "section": "ping-traceroute",
        "trust_tier": "runbook-verified",
        "markdown": """# Link Loss & Reachability Diagnostics
Ping/traceroute diagnostics: run `ping 8.8.8.8 source GigabitEthernet1` and `traceroute 8.8.8.8` to isolate packet loss hops.
Packet loss points to physical link errors, duplex mismatch, QoS tail drops, or MTU blackholing along the path.
Inspect interface CRC/input errors with `show interfaces` before escalating to carrier links.""",
    },
]


def load_chunked_corpus(chunk_size: int = 420, overlap: int = 40) -> tuple[list[str], list[dict]]:
    texts: list[str] = []
    metas: list[dict] = []
    for doc in RAW_NETOPS_DOCS:
        chunks = chunk_markdown(doc["markdown"], chunk_size=chunk_size, overlap=overlap)
        for idx, ch in enumerate(chunks):
            texts.append(ch)
            metas.append({
                "source": doc["source"],
                "section": f"{doc['source']}#{doc['section']}-{idx}",
                "trust_tier": doc["trust_tier"],
            })
    return texts, metas

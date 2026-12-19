"""Wording of the search_documents tool description.

The old description claimed documents were "never auto-injected"; in fact
Paperless documents live in the same collection with source=paperless and are
recalled unless NEXUS_RECALL_EXCLUDE_SOURCES=paperless is set. The description
must say so and must mention the 4000-candidate cap on counts and sums.
"""

from pathlib import Path

import nexus_memory.mcp_server as mcp


MODULE_PATH = Path(mcp.__file__)


async def test_search_documents_description_is_honest():
    tools = await mcp.handle_list_tools(role="know")
    tool = next(t for t in tools if t.name == "search_documents")
    desc = tool.description or ""

    assert "source=paperless" in desc
    assert "NEXUS_RECALL_EXCLUDE_SOURCES" in desc
    assert "estimates when that cap is reached" in desc


def test_old_never_auto_injected_wording_is_gone():
    text = MODULE_PATH.read_text(encoding="utf-8")
    assert "never auto-injected" not in text

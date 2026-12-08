"""agent_bridge: lets local coding agents drive Krita through krita-mcp.

Krita loads this package when `[python] enable_agent_bridge=true` is set in the
profile's kritarc. Outside Krita (the MCP server, unit tests) importing it is a
no-op so `agent_bridge.rules` stays importable.
"""

try:
    from krita import Krita
except ImportError:  # not running inside Krita
    Krita = None

if Krita is not None:
    from .bridge import AgentBridgeExtension

    Krita.instance().addExtension(AgentBridgeExtension(Krita.instance()))

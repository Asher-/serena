"""
The double of :meth:`serena.mcp.SerenaMCPFactory.serve` for the tests that replace the factory ``start-mcp-server`` builds.
"""

from collections.abc import Awaitable


async def awaited_serve(serving: Awaitable[None]) -> None:
    """
    Awaits the serving it is given, as :meth:`serena.mcp.SerenaMCPFactory.serve` does, closing no timing file.

    :param serving: the serving of the server
    """
    await serving

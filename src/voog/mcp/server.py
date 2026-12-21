"""MCP server entry point. Hosts tools/resources for one or more Voog sites.

Each tool takes a ``site: str`` parameter (except ``voog_list_sites``).
The server resolves it to a SiteConfig from the global config, then
constructs a per-call VoogClient via ``client_factory``. Clients are
cached by site name for the lifetime of the server.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server

from voog._secrets import (
    PLACEHOLDER,
    contains_placeholder,
    scrub_contents,
    scrub_exception,
)
from voog.client import VoogClient
from voog.config import (
    ConfigError,
    GlobalConfig,
    default_global_config_path,
    find_env_file,
    load_env_file,
    load_global_config,
    resolve_site_token,
)
from voog.errors import error_response
from voog.logging import silence_transport_loggers
from voog.mcp.resources import articles as articles_resources
from voog.mcp.resources import layouts as layouts_resources
from voog.mcp.resources import pages as pages_resources
from voog.mcp.resources import products as products_resources
from voog.mcp.resources import redirects as redirects_resources
from voog.mcp.tools import articles as articles_tools
from voog.mcp.tools import assets as assets_tools
from voog.mcp.tools import cart_rules as cart_rules_tools
from voog.mcp.tools import categories as categories_tools
from voog.mcp.tools import clone as clone_tools
from voog.mcp.tools import comments as comments_tools
from voog.mcp.tools import content_partials as content_partials_tools
from voog.mcp.tools import discounts as discounts_tools
from voog.mcp.tools import ecommerce_settings as ecommerce_settings_tools
from voog.mcp.tools import elements as elements_tools
from voog.mcp.tools import layouts as layouts_tools
from voog.mcp.tools import layouts_sync as layouts_sync_tools
from voog.mcp.tools import me as me_tools
from voog.mcp.tools import media_sets as media_sets_tools
from voog.mcp.tools import multilingual as multilingual_tools
from voog.mcp.tools import orders as orders_tools
from voog.mcp.tools import pages as pages_tools
from voog.mcp.tools import pages_mutate as pages_mutate_tools
from voog.mcp.tools import products as products_tools
from voog.mcp.tools import products_images as products_images_tools
from voog.mcp.tools import raw as raw_tools
from voog.mcp.tools import redirects as redirects_tools
from voog.mcp.tools import search as search_tools
from voog.mcp.tools import shipping as shipping_tools
from voog.mcp.tools import site as site_tools
from voog.mcp.tools import snapshot as snapshot_tools
from voog.mcp.tools import tags as tags_tools
from voog.mcp.tools import texts as texts_tools
from voog.mcp.tools import webhooks as webhooks_tools

logger = logging.getLogger("voog")

# Content-bearing keys whose values are replaced with "<redacted>" in the
# DEBUG log regardless of size. These commonly carry HTML, page content,
# product attributes, or translation maps — material that is high-cardinality,
# may include PII, and is rarely useful in raw form when troubleshooting tool
# dispatch. Long string values under any OTHER key are length-capped via the
# second pass — see _STRING_CAP and _redact_arguments.
_REDACTED_KEYS = frozenset(
    {
        "body",  # article/page/content_partial body, layout source
        "data",  # arbitrary kv data on pages/articles/site
        "value",  # element value in element_create/update
        "values",  # element value-map (plural form on elements list/get)
        "source",  # webhook event source, layout source
        "translations",  # per-language string maps on products / variants
        "attributes",  # product create/update attributes dict (price, stock, etc.)
        "fields",  # legacy product fields
        # PR #125 — voog_list_my_sites raw-token fallback. The tool's
        # own description acknowledges "transcripts and host logs" as
        # exposure surfaces; this redacts the **host logs** half (the
        # transcript half is owned by the MCP host's UI). `token_env`
        # is intentionally NOT redacted — it's just an env-var NAME,
        # not a secret, and seeing it in the log is useful operationally.
        "token",
        "api_token",
        "api_key",
    }
)
_STRING_CAP = 500  # characters; any single string value longer than this is truncated

# Tools that do NOT require a `site` argument — they either probe a
# different resource (voog_list_sites returns config) or build a one-off
# client from token+host (voog_list_my_sites). The dispatcher in
# handle_call_tool bypasses the standard "site is required" gate for
# these tool names and dispatches without a client lookup.
_BUILTIN_NO_SITE_TOOLS = frozenset({"voog_list_sites", "voog_list_my_sites"})


def _redact_arguments(arguments: object) -> dict:
    """Return a sanitised copy of *arguments* safe for DEBUG logging.

    Rules applied in order:
    1. If *arguments* is not a dict, return an empty dict (defensive).
    2. Values whose key is in ``_REDACTED_KEYS`` are replaced with
       ``"<redacted>"`` regardless of size (they are content-bearing fields
       that may contain PII or large HTML).
    3. All other string values longer than ``_STRING_CAP`` characters are
       replaced with ``"<truncated, N chars>"``.
    4. Everything else is kept as-is (bool, int, list, nested dict, …).

    The *arguments* dict is **never mutated**.
    """
    if not isinstance(arguments, dict):
        return {}
    result: dict = {}
    for key, val in arguments.items():
        if key in _REDACTED_KEYS:
            result[key] = "<redacted>"
        elif isinstance(val, str) and len(val) > _STRING_CAP:
            result[key] = f"<truncated, {len(val)} chars>"
        else:
            result[key] = val
    return result


TOOL_GROUPS = [
    articles_tools,
    assets_tools,
    cart_rules_tools,
    categories_tools,
    clone_tools,
    comments_tools,
    content_partials_tools,
    discounts_tools,
    ecommerce_settings_tools,
    elements_tools,
    layouts_tools,
    layouts_sync_tools,
    me_tools,
    media_sets_tools,
    multilingual_tools,
    orders_tools,
    pages_tools,
    pages_mutate_tools,
    products_tools,
    products_images_tools,
    raw_tools,
    redirects_tools,
    search_tools,
    shipping_tools,
    site_tools,
    snapshot_tools,
    tags_tools,
    texts_tools,
    webhooks_tools,
]

RESOURCE_GROUPS = [
    articles_resources,
    layouts_resources,
    pages_resources,
    products_resources,
    redirects_resources,
]


class ClientFactory:
    """Constructs and caches VoogClient instances per site."""

    def __init__(
        self,
        global_cfg: GlobalConfig,
        env: dict[str, str],
        *,
        config_path: Path | None = None,
    ):
        self._global_cfg = global_cfg
        self._env = env
        self._config_path = config_path
        self._cache: dict[str, VoogClient] = {}
        # Per-site request counts, kept across reloads so dropping a
        # cached client cannot reset the budget rail.
        self._spent: dict[str, int] = {}

    def reload(self) -> dict:
        """Re-read voog.json + .env and drop cached clients (issue #140 item 1).

        The server used to close over the config it read at startup, so a site
        registered mid-session stayed invisible until the MCP host restarted —
        which is why a whole site-duplication job ran on the CLI instead.

        In-flight tool calls are unaffected: they already hold their client
        object and finish against it. Only subsequent lookups see the new
        config. Returns the site-name delta so the caller can report it.

        A malformed config raises ConfigError and leaves the current one in
        place — a reload must never be able to break a working session.

        The per-site request count SURVIVES the reload. ``_request_count``
        lives on the client, so dropping cached clients would hand the next
        caller a counter at zero — and since the ``RequestBudgetExceeded``
        message suggests raising the cap while this tool is advertised as a
        recovery step, a model that hit the cap would plausibly reload and
        sail past it without any adversarial intent. The cap is documented
        as the last-line safety against a runaway loop, so it is carried
        across instead.
        """
        before = set(self._global_cfg.sites)
        new_cfg = load_global_config(self._config_path)
        # A missing config file loads as an EMPTY config rather than raising
        # — right at startup (first run, nothing configured yet), wrong on a
        # reload: a deleted or temporarily unreadable file would silently
        # unregister every site and leave the session unable to reach
        # anything, with only a "removed" list to explain it. Refuse instead;
        # the caller keeps the config it has.
        if before and not new_cfg.sites:
            raise ConfigError(
                f"reload would leave zero sites configured (was {sorted(before)}) — "
                f"{self._config_path or default_global_config_path()} is missing or empty. "
                "Keeping the current config."
            )
        env_path = find_env_file(new_cfg, Path.cwd())
        new_env = load_env_file(env_path) if env_path else {}
        self._global_cfg = new_cfg
        self._env = new_env
        for name, client in self._cache.items():
            self._spent[name] = client._request_count
        self._cache.clear()
        after = set(new_cfg.sites)
        delta = {
            "sites": sorted(after),
            "added": sorted(after - before),
            "removed": sorted(before - after),
        }
        # Audit trail: a config re-read mid-session changes which host the
        # operator's token is sent to, so make it visible in the log rather
        # than only in the tool response.
        logger.warning(
            "config reloaded from %s — added=%s removed=%s",
            self._config_path or default_global_config_path(),
            delta["added"],
            delta["removed"],
        )
        return delta

    def for_site(self, site_name: str) -> VoogClient:
        if site_name in self._cache:
            return self._cache[site_name]
        if site_name not in self._global_cfg.sites:
            raise ConfigError(
                f"unknown site '{site_name}'. Available: {sorted(self._global_cfg.sites)}"
            )
        site = self._global_cfg.sites[site_name]
        token = resolve_site_token(site, self._env)
        client = VoogClient(
            host=site.host,
            api_token=token,
            site_name=site.name,
            daily_request_quota=site.daily_request_quota,
        )
        # Restore what this site already spent, so a reload cannot be used
        # (deliberately or accidentally) to reset the runaway-loop rail.
        client._request_count = self._spent.get(site_name, 0)
        self._cache[site_name] = client
        return client

    def tokens_in_use(self, client: VoogClient) -> set[str]:
        """Every API token a call may have touched.

        *client* is passed in because a reload during the call drops it from
        the cache; the cache adds the second site of a cross-site tool.
        """
        clients = [client, *self._cache.values()]
        return {c.api_token for c in clients if isinstance(c.api_token, str)}

    def list_sites(self) -> list[dict[str, str]]:
        return [{"name": s.name, "host": s.host} for s in self._global_cfg.sites.values()]


def _validate_resource_uri_patterns(groups) -> None:
    """Fail-fast on duplicate or overlapping resource URI patterns."""
    claims: list[tuple[str, str]] = []
    for group in groups:
        group_name = getattr(group, "__name__", repr(group))
        for pattern in group.get_uri_patterns():
            for existing_pattern, existing_group in claims:
                if pattern == existing_pattern:
                    raise RuntimeError(
                        f"Resource URI collision: pattern '{pattern}' claimed "
                        f"by both {existing_group} and {group_name}"
                    )
                if pattern.startswith(existing_pattern + "/") or existing_pattern.startswith(
                    pattern + "/"
                ):
                    raise RuntimeError(
                        f"Resource URI prefix overlap: '{pattern}' "
                        f"(from {group_name}) overlaps with '{existing_pattern}' "
                        f"(from {existing_group})"
                    )
            claims.append((pattern, group_name))


async def run_server(
    global_cfg: GlobalConfig,
    env: dict[str, str],
    *,
    config_path: Path | None = None,
):
    factory = ClientFactory(global_cfg, env, config_path=config_path)
    server = Server(name="voog-mcp", version="1.3")

    tool_dispatch: dict = {}
    for group in TOOL_GROUPS:
        for tool in group.get_tools():
            if tool.name in tool_dispatch:
                raise RuntimeError(
                    f"Tool name collision: '{tool.name}' defined in multiple tool groups"
                )
            tool_dispatch[tool.name] = group

    # Built-in discovery tool
    from mcp.types import Tool

    list_sites_tool = Tool(
        name="voog_list_sites",
        description="List all sites configured in the global voog.json. Returns "
        "[{name, host}, ...]. Call this first to see what sites are "
        "available before invoking any other voog_* tool. If a site you "
        "just registered is missing, call voog_reload_config.",
        inputSchema={"type": "object", "properties": {}, "required": []},
    )

    reload_config_tool = Tool(
        name="voog_reload_config",
        description=(
            "Re-read the global voog.json (and its .env) and drop cached "
            "clients, so sites registered AFTER this server started become "
            "usable without restarting the MCP host. Returns the current "
            "site list plus what was added/removed.\n\n"
            "Use when 'unknown site' comes back for a site you just added, "
            "or after rotating a token in .env. Running tool calls are "
            "unaffected — they finish against the client they already hold. "
            "A malformed config leaves the current one in place."
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    )

    _validate_resource_uri_patterns(RESOURCE_GROUPS)

    @server.list_tools()
    async def handle_list_tools():
        tools = [list_sites_tool, reload_config_tool]
        for group in TOOL_GROUPS:
            tools.extend(group.get_tools())
        return tools

    @server.call_tool()
    async def handle_call_tool(name: str, arguments: dict | None):
        arguments = arguments or {}
        logger.debug("call_tool %s args=%s", name, _redact_arguments(arguments))
        if contains_placeholder(arguments):
            # The caller read an object, got a credential field redacted, and
            # is now sending it back. Forwarding that would store the
            # placeholder over the real secret on the live site.
            return error_response(
                f"tool '{name}': arguments contain '{PLACEHOLDER}', which stands in for a "
                "credential hidden from an earlier response. Nothing was sent. Do not just "
                "drop the field from a PUT: Voog may replace the whole object and delete the "
                "credential. Change only the other keys, with PATCH or a per-key tool "
                "(site_set_data, page_set_data, article_set_data), or ask the operator to "
                "edit this object in the Voog admin UI."
            )
        if name == "voog_list_sites":
            sites = factory.list_sites()
            return [{"type": "text", "text": str(sites)}]
        if name == "voog_reload_config":
            try:
                delta = await asyncio.to_thread(factory.reload)
            except Exception as exc:
                # Broad on purpose: a malformed voog.json raises ConfigError,
                # but a bad .env or an unreadable path raises OSError /
                # ValueError, and the promise is that a failed reload leaves
                # the session working — not that it takes the server down.
                # Keep serving the config we have — a typo in voog.json must
                # not take the running session down with it.
                return error_response(f"voog_reload_config: config unchanged, reload failed: {exc}")
            return [{"type": "text", "text": str(delta)}]
        group = tool_dispatch.get(name)
        if group is None:
            return error_response(f"Unknown tool: {name}")
        if name in _BUILTIN_NO_SITE_TOOLS:
            # voog_list_my_sites builds its own client from token+host.
            # Pass None as the client; the tool handler ignores it.
            try:
                return await asyncio.to_thread(group.call_tool, name, arguments, None)
            except Exception:
                logger.exception("tool %r raised an unhandled exception", name)
                raise
        site_name = arguments.get("site")
        if not site_name:
            return error_response(
                f"tool '{name}' requires a 'site' argument. "
                f"Available: {[s['name'] for s in factory.list_sites()]}"
            )
        try:
            client = factory.for_site(site_name)
        except ConfigError as exc:
            return error_response(str(exc))
        try:
            if getattr(group, "NEEDS_CLIENT_FACTORY", False):
                # A tool that spans two sites (site_clone) resolves the
                # second one itself. It gets the factory rather than
                # building a client from raw config so the target shares
                # the per-site request budget and daily quota — the rails
                # that stop a runaway loop, on the tool that issues the
                # most requests by far.
                result = await asyncio.to_thread(group.call_tool, name, arguments, client, factory)
            else:
                result = await asyncio.to_thread(group.call_tool, name, arguments, client)
            return scrub_contents(result, factory.tokens_in_use(client))
        except Exception as exc:
            safe = scrub_exception(exc, factory.tokens_in_use(client))
            if safe is exc:
                logger.exception("tool %r raised an unhandled exception", name)
                raise
            # No traceback: it would print the original message to the log.
            logger.error("tool %r raised an unhandled exception: %s", name, safe)
            raise safe from None

    @server.list_resources()
    async def handle_list_resources():
        return [r for group in RESOURCE_GROUPS for r in group.get_resources()]

    @server.read_resource()
    async def handle_read_resource(uri):
        uri_str = str(uri)
        for group in RESOURCE_GROUPS:
            if group.matches(uri_str):
                site_name = _extract_site_from_uri(uri_str)
                client = factory.for_site(site_name)
                try:
                    contents = await asyncio.to_thread(group.read_resource, uri_str, client)
                except Exception as exc:
                    safe = scrub_exception(exc, factory.tokens_in_use(client))
                    if safe is exc:
                        raise
                    raise safe from None
                return scrub_contents(contents, factory.tokens_in_use(client))
        raise ValueError(f"Unknown resource URI: {uri_str}")

    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def _extract_site_from_uri(uri: str) -> str:
    """Parse the site name from voog://<site>/... format."""
    if not uri.startswith("voog://"):
        raise ValueError(f"resource URI must start with voog://: {uri}")
    rest = uri[len("voog://") :]
    site, _, _ = rest.partition("/")
    if not site:
        raise ValueError(f"no site in URI: {uri}")
    return site


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    # Even though we configure INFO here, an operator who flips the root
    # logger to DEBUG (parent process, `-c "logging.basicConfig(...)"`,
    # PYTHONLOG, etc.) would otherwise see httpcore + hpack dump raw
    # HTTP/2 frames including the bearer token. See SECURITY.md → Logging.
    silence_transport_loggers()
    parser = argparse.ArgumentParser(prog="voog-mcp", description="Voog MCP server")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"Path to global config (default: {default_global_config_path()} or $VOOG_CONFIG)",
    )
    args = parser.parse_args()

    config_path = args.config or (
        Path(os.environ["VOOG_CONFIG"]) if os.environ.get("VOOG_CONFIG") else None
    )
    try:
        global_cfg = load_global_config(config_path)
    except ConfigError as exc:
        sys.stderr.write(f"❌ {exc}\n")
        sys.exit(1)

    env_path = find_env_file(global_cfg, Path.cwd())
    env = load_env_file(env_path) if env_path else {}

    asyncio.run(run_server(global_cfg, env, config_path=config_path))


if __name__ == "__main__":
    main()

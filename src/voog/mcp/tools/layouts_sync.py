"""MCP tools for syncing Voog layouts between API and local filesystem.

Two filesystem-touching tools:

  - ``layouts_pull(target_dir)``  — fetch every layout (and component) via
                                      ``/layouts`` + ``/layouts/{id}``, write
                                      per-layout ``.tpl`` files into ``layouts/``
                                      and ``components/`` subdirs, build
                                      ``manifest.json`` mapping local paths → ids.
                                      Refuses to overwrite an existing tree
                                      that already contains ``.tpl`` files.
  - ``layouts_push(target_dir, files)`` — read ``manifest.json`` + tracked
                                      files from ``target_dir`` and PUT each to
                                      the endpoint its manifest type maps to
                                      (``/layouts/{id}`` for layouts,
                                      ``/layout_assets/{id}`` for assets).
                                      Optional ``files`` filter pushes only the
                                      named relative paths. Returns per-file
                                      success/failure breakdown — partial
                                      failure does not abort the rest of the
                                      push.

Because push reads content from disk in this process, it is the byte-exact
way to deploy a ``.js``/``.css`` asset from an MCP host: tool arguments cross
a JSON boundary, so content handed to ``layout_asset_update`` as a string can
arrive with literal ``\\uXXXX`` escapes already decoded (issue #138).

Manifest format (matches ``voog.py`` CLI shape so MCP-pulled and CLI-pulled
trees are interchangeable):
    {
      "<rel_path>": {"id": <int>, "type": "layout", "updated_at": "<iso>"},
      ...
    }
``type`` is ``layout`` for templates, ``asset`` for layout_assets (legacy
voog.py manifests spell it ``layout_asset``) — see ``voog._manifest_push``.

Annotations: ``readOnlyHint=False`` (writes disk and/or API),
``destructiveHint=False`` (additive — pull writes to a fresh dir; push
updates existing layouts but Voog retains version history),
``idempotentHint=True`` (same input → same end state).
"""

import json
from pathlib import Path

from mcp.types import CallToolResult, TextContent, Tool

from voog._concurrency import parallel_map
from voog._manifest_push import ENDPOINT_BY_TYPE, verify_persisted
from voog._secrets import PLACEHOLDER, contains_placeholder
from voog.client import VoogClient
from voog.errors import error_response, success_response
from voog.mcp.tools._helpers import strip_site, validate_output_dir, write_json
from voog.projections import LAYOUTS_INCLUDE_BODY

# Same folder layout `voog pull` writes, so a tree is interchangeable
# between the CLI and MCP surfaces.
_ASSET_TYPE_TO_FOLDER = {
    "stylesheet": "stylesheets",
    "javascript": "javascripts",
    "image": "images",
    "font": "assets",
    "unknown": "assets",
}


def get_tools() -> list[Tool]:
    return [
        Tool(
            name="layouts_pull",
            description=(
                "Fetch every layout + component from /layouts, plus the editable "
                "layout_assets (CSS/JS), and write them under target_dir: .tpl "
                "files to layouts/ and components/, assets to stylesheets/ "
                "javascripts/ assets/. Binary assets are skipped (no text to "
                "round-trip — use layout_asset_upload for those). "
                "Builds manifest.json mapping each local path to {id, type, "
                "updated_at}. REFUSES to overwrite an existing tree that already "
                "contains .tpl files — pick a fresh location or clear it first. "
                "Empty/non-tpl content in target_dir is fine (e.g. README.md, "
                ".gitignore are preserved)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "site": {"type": "string", "description": "Site name from voog_list_sites"},
                    "target_dir": {
                        "type": "string",
                        "description": "Absolute path where layouts/, components/, manifest.json are written",
                    },
                },
                "required": ["site", "target_dir"],
            },
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
            },
        ),
        Tool(
            name="layouts_push",
            description=(
                "Read manifest.json + tracked files from target_dir and PUT "
                "each to the endpoint its manifest type maps to: type=layout "
                "→ /layouts/{id} {body}, type=asset (legacy: layout_asset) → "
                "/layout_assets/{id} {data}. Optional "
                'files=["javascripts/app.js", ...] filter pushes only the '
                "named relative paths; files=null (or omitted) pushes every "
                "manifest entry. THE BYTE-EXACT WAY to deploy a .js/.css "
                "asset: content is read from disk here, whereas a string "
                "passed to layout_asset_update crosses a JSON boundary that "
                "decodes literal \\uXXXX escapes in the source (issue #138). "
                "A PUT that returns 200 without persisting is reported as a "
                "failure, not a ✓. Returns per-file success/failure "
                "breakdown; missing files and PUT errors are captured "
                "per-entry and do not abort the remaining pushes. Recommended "
                "pre-flight: site_snapshot for full backup before a mass push."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "site": {"type": "string", "description": "Site name from voog_list_sites"},
                    "target_dir": {
                        "type": "string",
                        "description": "Absolute path of a previously-pulled tree (must contain manifest.json)",
                    },
                    "files": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional list of relative paths to push (e.g. 'layouts/default.tpl'). Null/omitted = push all manifest entries.",
                    },
                },
                "required": ["site", "target_dir"],
            },
            annotations={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
            },
        ),
    ]


_KNOWN_TOOLS = frozenset({"layouts_pull", "layouts_push"})


def call_tool(
    name: str, arguments: dict | None, client: VoogClient
) -> list[TextContent] | CallToolResult:
    arguments = strip_site(arguments or {})

    if name not in _KNOWN_TOOLS:
        return error_response(f"Unknown tool: {name}")

    # S9: tag every HTTP request inside this handler with X-MCP-Tool +
    # shared X-Request-Id. See VoogClient.with_tool docstring.
    with client.with_tool(name):
        if name == "layouts_pull":
            return _layouts_pull(arguments, client)
        if name == "layouts_push":
            return _layouts_push(arguments, client)

    return error_response(f"Unknown tool: {name}")


def _layouts_pull(arguments: dict, client: VoogClient) -> list[TextContent] | CallToolResult:
    target_dir = arguments.get("target_dir") or ""
    err = validate_output_dir(target_dir, tool_name="layouts_pull", param_name="target_dir")
    if err:
        return error_response(err)

    target = Path(target_dir)
    # Refuse if target_dir already has .tpl files anywhere — caller must
    # explicitly clear stale templates rather than risk a half-merged tree
    # where deleted-on-Voog layouts linger locally.
    if target.exists():
        existing_tpl = list(target.rglob("*.tpl"))
        if existing_tpl:
            return error_response(
                f"layouts_pull: target_dir {target_dir!r} already contains "
                f"{len(existing_tpl)} .tpl file(s). Pick a fresh location or "
                "clear existing templates first."
            )

    try:
        target.mkdir(parents=True, exist_ok=True)
        # S1 (v1.4): include_body=true gives us the layout body inline on the
        # list response, avoiding a per-id detail GET fan-out. Older Voog
        # deploys may not honor this param — we fall back to per-id fetches
        # selectively below for any layout that arrives without a body.
        layouts = client.get_all("/layouts", params=LAYOUTS_INCLUDE_BODY)
    except Exception as e:
        return error_response(f"layouts_pull failed: {e}")

    layouts_written = 0
    components_written = 0
    per_layout_errors: list = []
    manifest: dict = {}

    layouts_dir = target / "layouts"
    components_dir = target / "components"

    # Phase A — validate layouts list, then fetch /layouts/{id} detail bodies
    # for layouts whose list response arrived without a body. max_workers=8
    # per spec § 4.3 (read-only fetches).
    valid_layouts: list = []
    for layout in layouts:
        lid = layout.get("id")
        title = layout.get("title")
        if not lid or not title:
            per_layout_errors.append({"layout_id": lid, "error": "missing id or title"})
            continue
        valid_layouts.append(layout)

    # S1 (v1.4): partition into "already has body" (no fetch needed) and
    # "body missing/empty" (per-id fallback). Layouts whose list response
    # already carried a body via include_body=true take the fast path.
    layouts_with_body: list = []
    layouts_needing_fetch: list = []
    for layout in valid_layouts:
        body = layout.get("body")
        if body:  # non-empty string
            layouts_with_body.append(layout)
        else:
            layouts_needing_fetch.append(layout)

    detail_urls = [f"/layouts/{layout['id']}" for layout in layouts_needing_fetch]
    # parallel_map returns [] on empty input — no short-circuit needed.
    fetch_results = parallel_map(client.get, detail_urls, max_workers=8)

    # Compose a unified iterator: each layout paired with its (detail, exc).
    # Layouts with list-supplied bodies get (layout-as-detail, None).
    detail_by_id: dict = {}
    for layout, (_url, detail, exc) in zip(layouts_needing_fetch, fetch_results, strict=True):
        detail_by_id[layout["id"]] = (detail, exc)
    for layout in layouts_with_body:
        detail_by_id[layout["id"]] = (layout, None)

    # Phase B — sequential write loop. Sync filesystem I/O is fast; serial
    # writes keep manifest assembly atomic and avoid mkdir/write races with
    # no measurable speedup if parallelized.
    for layout in valid_layouts:
        detail, exc = detail_by_id[layout["id"]]
        lid = layout["id"]
        title = layout["title"]
        if exc is not None:
            per_layout_errors.append({"layout_id": lid, "error": str(exc)})
            continue

        # Voog admins can put anything in a layout title — guard against path
        # separators, parent-dir tokens, null bytes (filesystem rejects these
        # with cryptic OSError), and whitespace-only titles (would produce
        # ".tpl" or " .tpl" — legal but nonsensical filenames).
        if "/" in title or "\\" in title or ".." in title or "\x00" in title or not title.strip():
            per_layout_errors.append(
                {
                    "layout_id": lid,
                    "error": f"title contains path-unsafe characters: {title!r}",
                }
            )
            continue

        body = (detail or {}).get("body", "") or ""
        is_component = bool(layout.get("component"))
        folder = components_dir if is_component else layouts_dir
        folder.mkdir(exist_ok=True)
        rel_path = f"{'components' if is_component else 'layouts'}/{title}.tpl"
        (target / rel_path).write_text(body, encoding="utf-8")

        manifest[rel_path] = {
            "id": lid,
            "type": "layout",
            "updated_at": layout.get("updated_at", ""),
        }
        if is_component:
            components_written += 1
        else:
            layouts_written += 1

    # Layout assets (CSS / JS), mirroring `voog pull`. Without these the
    # tree has no `type=asset` entries, so layouts_push — advertised as the
    # byte-exact way to deploy a .js/.css file — would have nothing to push
    # on an MCP-only host, and the promise would only hold for CLI-pulled
    # trees. Binaries are skipped: they carry no `data` to round-trip
    # (use layout_asset_upload for those).
    assets_written = 0
    try:
        assets = client.get_all("/layout_assets")
    except Exception as e:
        per_layout_errors.append({"layout_id": None, "error": f"/layout_assets failed: {e}"})
        assets = []
    for asset in assets:
        if not isinstance(asset, dict) or not asset.get("filename"):
            continue
        filename = asset["filename"]
        if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
            per_layout_errors.append(
                {"layout_id": asset.get("id"), "error": f"unsafe asset filename: {filename!r}"}
            )
            continue
        # The list endpoint stopped returning `data` (observed 2026-06, see
        # v1.4.1) — only the detail GET carries it, and only for editable
        # (text) assets.
        kind = asset.get("asset_type") or asset.get("kind") or "unknown"
        data = asset.get("data")
        if data is None and asset.get("editable"):
            try:
                data = (client.get(f"/layout_assets/{asset['id']}") or {}).get("data")
            except Exception as e:
                per_layout_errors.append({"layout_id": asset.get("id"), "error": str(e)})
                continue
        if data is None:
            continue
        folder_name = _ASSET_TYPE_TO_FOLDER.get(kind, "assets")
        (target / folder_name).mkdir(exist_ok=True)
        rel_path = f"{folder_name}/{filename}"
        (target / rel_path).write_text(data, encoding="utf-8")
        manifest[rel_path] = {
            "id": asset["id"],
            "type": "asset",
            "kind": kind,
            "updated_at": asset.get("updated_at", ""),
        }
        assets_written += 1

    manifest_path = target / "manifest.json"
    write_json(manifest_path, manifest)

    summary = (
        f"📥 layouts_pull: {layouts_written} layouts + {components_written} components "
        f"+ {assets_written} assets → {target_dir}"
    )
    if per_layout_errors:
        summary += f" ({len(per_layout_errors)} per-layout errors)"

    return success_response(
        {
            "target_dir": target_dir,
            "layouts_written": layouts_written,
            "assets_written": assets_written,
            "components_written": components_written,
            "manifest_path": str(manifest_path),
            "per_layout_errors": per_layout_errors,
        },
        summary=summary,
    )


def _layouts_push(arguments: dict, client: VoogClient) -> list[TextContent] | CallToolResult:
    target_dir = arguments.get("target_dir") or ""
    err = validate_output_dir(target_dir, tool_name="layouts_push", param_name="target_dir")
    if err:
        return error_response(err)

    target = Path(target_dir)
    manifest_path = target / "manifest.json"
    if not manifest_path.exists():
        return error_response(
            f"layouts_push: manifest.json missing in {target_dir!r}. "
            "Run layouts_pull first to materialize a tree."
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        return error_response(f"layouts_push: manifest.json unreadable: {e}")

    files_arg = arguments.get("files")
    if files_arg is None:
        targets = list(manifest.keys())
    else:
        targets = list(files_arg)

    # Two-pass: per-file pre-PUT validation runs sequentially (dict lookups +
    # tiny disk reads — fast, cheap, deterministic), THEN PUTs fan out via
    # parallel_map. Pre-PUT failures (not-in-manifest, wrong type, file missing,
    # read error) get appended to a results-by-rel-path map; PUT-eligible
    # entries are collected as (rel_path, layout_id, content) tuples and PUT'd
    # in parallel. Final ``results`` list is rebuilt in input order to preserve
    # the existing per-file shape exactly.
    results_by_path: dict = {}
    manifest_dirty = False
    put_items: list = []  # list of (rel_path, layout_id, content)

    for rel_path in targets:
        info = manifest.get(rel_path)
        if info is None:
            results_by_path[rel_path] = {
                "file": rel_path,
                "ok": False,
                "error": "not in manifest",
            }
            continue

        # Pulled trees mix type=layout with type=asset (current `voog pull`)
        # and type=layout_asset (legacy voog.py manifests). Each type carries
        # its own endpoint + payload field — sending an asset id to
        # PUT /layouts/{id} either 404s or, worst case if the id-spaces
        # collide, overwrites a real layout's body with a CSS/JS payload.
        # ENDPOINT_BY_TYPE is the single dispatch shared with `voog push`;
        # anything not in it stays a per-file failure.
        entry_type = info.get("type")
        endpoint = ENDPOINT_BY_TYPE.get(entry_type)
        if endpoint is None:
            results_by_path[rel_path] = {
                "file": rel_path,
                "ok": False,
                "id": info.get("id"),
                "error": (
                    f"unsupported manifest type {entry_type!r}; layouts_push "
                    f"handles {sorted(ENDPOINT_BY_TYPE)}"
                ),
            }
            continue

        full = target / rel_path
        # Defense-in-depth: even with the pull-side title sanitizer in place, a
        # hand-edited or corrupted manifest could still smuggle a "../" entry.
        # Refuse to read or PUT anything that resolves outside target_dir.
        # resolve() follows symlinks — a symlink inside target_dir pointing
        # outside is blocked too (symlink attacks are a classic exfil vector).
        resolved = full.resolve()
        target_resolved = target.resolve()
        if not resolved.is_relative_to(target_resolved):
            results_by_path[rel_path] = {
                "file": rel_path,
                "ok": False,
                "error": "rel_path escapes target directory (path traversal blocked)",
            }
            continue

        if not full.exists():
            results_by_path[rel_path] = {
                "file": rel_path,
                "ok": False,
                "error": "file missing on disk",
            }
            continue

        try:
            content = full.read_text(encoding="utf-8")
        except Exception as e:
            results_by_path[rel_path] = {
                "file": rel_path,
                "ok": False,
                "error": f"read failed: {e}",
            }
            continue

        if contains_placeholder(content):
            results_by_path[rel_path] = {
                "file": rel_path,
                "ok": False,
                "id": info.get("id"),
                "error": (
                    f"file contains '{PLACEHOLDER}', which stands in for a credential hidden "
                    "from an earlier response; put the real value back before pushing"
                ),
            }
            continue

        put_items.append((rel_path, info.get("id"), content, entry_type, info))

    # Writes are more sensitive than reads — max_workers=4 (spec § 4.3).
    def _put_one(item):
        _rel_path, entry_id, content, entry_type, _info = item
        path_prefix, content_field = ENDPOINT_BY_TYPE[entry_type]
        return client.put(f"{path_prefix}/{entry_id}", {content_field: content})

    parallel_results = parallel_map(_put_one, put_items, max_workers=4)
    for (rel_path, entry_id, content, entry_type, info), result, exc in parallel_results:
        if exc is not None:
            results_by_path[rel_path] = {
                "file": rel_path,
                "ok": False,
                "id": entry_id,
                "error": str(exc),
            }
            continue
        # A 200 is not proof of a write: Voog answers some no-op PUTs with a
        # clean success (issue #96). Same size/updated_at signals the CLI
        # checks, same helper, so the two cannot drift.
        persist_err = verify_persisted(entry_type, content, info, result)
        if persist_err:
            results_by_path[rel_path] = {
                "file": rel_path,
                "ok": False,
                "id": entry_id,
                "error": persist_err,
            }
            continue
        results_by_path[rel_path] = {
            "file": rel_path,
            "ok": True,
            "id": entry_id,
        }
        # Advance the manifest's anchor, exactly as `voog push` does. The
        # layout check compares the response's updated_at against the
        # manifest's; leaving it pinned at pull time makes the check pass
        # forever after the first successful push, so the no-op detection
        # this tool advertises would only ever work once per pull.
        if isinstance(result, dict) and result.get("updated_at"):
            info["updated_at"] = result["updated_at"]
            manifest_dirty = True

    if manifest_dirty:
        try:
            manifest_path.write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError as e:
            # The pushes landed; a manifest we could not rewrite only costs
            # the freshness of the next no-op check, so report and continue.
            results_by_path.setdefault(
                "manifest.json",
                {"file": "manifest.json", "ok": False, "error": f"manifest write failed: {e}"},
            )

    # Rebuild in original input order so per-file shape is byte-for-byte
    # identical to the pre-parallelization output.
    results: list = [results_by_path[rel_path] for rel_path in targets]

    succeeded = sum(1 for r in results if r["ok"])
    failed = len(results) - succeeded
    summary = f"📤 layouts_push: {succeeded}/{len(results)} files pushed"
    if failed:
        summary += f" ({failed} failed)"

    return success_response(
        {
            "target_dir": target_dir,
            "total": len(results),
            "succeeded": succeeded,
            "failed": failed,
            "results": results,
        },
        summary=summary,
    )

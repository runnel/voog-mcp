"""Tests for voog.mcp.tools.layouts_sync — layouts_pull + layouts_push."""

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests._test_helpers import _ann_get
from voog._secrets import PLACEHOLDER
from voog.mcp.tools import layouts_sync as layouts_sync_tools


def _normalize_type(t):
    """Allow either string 'array' or list ['array', 'null'] in JSON Schema."""
    if isinstance(t, list):
        return set(t)
    return {t}


def _make_client():
    client = MagicMock()
    client.host = "test.example.com"
    client.ecommerce_url = "https://test.example.com/admin/api/ecommerce/v1"
    return client


class TestGetTools(unittest.TestCase):
    def test_get_tools_returns_two(self):
        tools = layouts_sync_tools.get_tools()
        names = [t.name for t in tools]
        self.assertEqual(names, ["layouts_pull", "layouts_push"])

    def test_layouts_pull_schema(self):
        tools = {t.name: t for t in layouts_sync_tools.get_tools()}
        schema = tools["layouts_pull"].inputSchema
        self.assertEqual(schema["properties"]["target_dir"]["type"], "string")
        self.assertIn("target_dir", schema["required"])

    def test_layouts_push_schema(self):
        tools = {t.name: t for t in layouts_sync_tools.get_tools()}
        schema = tools["layouts_push"].inputSchema
        self.assertEqual(schema["properties"]["target_dir"]["type"], "string")
        self.assertIn("target_dir", schema["required"])
        # files is optional, defaults to null/all
        self.assertNotIn("files", schema["required"])
        files_prop = schema["properties"]["files"]
        # array of strings, nullable
        self.assertIn("array", _normalize_type(files_prop["type"]))

    def test_both_tools_have_full_explicit_annotations(self):
        # Same as snapshot tools — disk-write but additive (push mutates Voog API
        # but produces the same end state for the same input → idempotent).
        tools = layouts_sync_tools.get_tools()
        for tool in tools:
            ann = tool.annotations
            self.assertIs(
                _ann_get(ann, "readOnlyHint", "read_only_hint"),
                False,
                f"{tool.name} writes to disk and/or API → readOnlyHint=False",
            )
            self.assertIs(
                _ann_get(ann, "destructiveHint", "destructive_hint"),
                False,
                f"{tool.name} is non-destructive (no data loss)",
            )
            self.assertIs(
                _ann_get(ann, "idempotentHint", "idempotent_hint"),
                True,
                f"{tool.name} is idempotent (same input → same end state)",
            )


class TestLayoutsPull(unittest.TestCase):
    def test_writes_layouts_components_and_manifest(self):
        client = _make_client()
        # /layouts list
        client.get_all.return_value = [
            {
                "id": 100,
                "title": "default",
                "component": False,
                "updated_at": "2026-01-01T00:00:00Z",
            },
            {"id": 200, "title": "header", "component": True, "updated_at": "2026-01-02T00:00:00Z"},
        ]
        # per-id detail with body — keyed by URL because parallel_map fetches
        # may complete in any order (threads consume side_effect by call order,
        # not submission order).
        details = {
            "/layouts/100": {"id": 100, "title": "default", "body": "<html>{{ content }}</html>"},
            "/layouts/200": {"id": 200, "title": "header", "body": "<nav>...</nav>"},
        }
        client.get.side_effect = lambda url: details[url]
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            result = layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            # Layout file in layouts/
            self.assertTrue((target / "layouts" / "default.tpl").exists())
            self.assertEqual(
                (target / "layouts" / "default.tpl").read_text(encoding="utf-8"),
                "<html>{{ content }}</html>",
            )
            # Component file in components/
            self.assertTrue((target / "components" / "header.tpl").exists())
            self.assertEqual(
                (target / "components" / "header.tpl").read_text(encoding="utf-8"),
                "<nav>...</nav>",
            )
            # Manifest
            manifest_path = target / "manifest.json"
            self.assertTrue(manifest_path.exists())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            # Match voog.py shape: {<rel_path>: {id, type, updated_at}}
            self.assertEqual(
                manifest["layouts/default.tpl"],
                {"id": 100, "type": "layout", "updated_at": "2026-01-01T00:00:00Z"},
            )
            self.assertEqual(
                manifest["components/header.tpl"],
                {"id": 200, "type": "layout", "updated_at": "2026-01-02T00:00:00Z"},
            )

        # Result has summary + breakdown
        self.assertEqual(len(result), 2)
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["layouts_written"], 1)
        self.assertEqual(breakdown["components_written"], 1)
        self.assertTrue(breakdown["manifest_path"].endswith("manifest.json"))

    def test_refuses_existing_dir_with_tpl_files(self):
        client = _make_client()
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "existing"
            (target / "layouts").mkdir(parents=True)
            (target / "layouts" / "stale.tpl").write_text("OLD", encoding="utf-8")
            result = layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            client.get_all.assert_not_called()
            client.get.assert_not_called()
            self.assertTrue(result.isError)
            payload = json.loads(result.content[0].text)
            self.assertIn("error", payload)
            # Stale file untouched
            self.assertEqual(
                (target / "layouts" / "stale.tpl").read_text(encoding="utf-8"),
                "OLD",
            )

    def test_allows_existing_empty_dir(self):
        # Existing dir without .tpl files is fine — caller may want to refresh
        # into a known-empty location (e.g. clean checkout).
        client = _make_client()
        client.get_all.return_value = [
            {"id": 1, "title": "x", "component": False, "updated_at": ""},
        ]
        client.get.return_value = {"id": 1, "body": "x-body"}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "fresh"
            target.mkdir(parents=True)  # exists but empty — OK
            result = layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            self.assertTrue((target / "layouts" / "x.tpl").exists())
            payload = json.loads(result[1].text)
            self.assertEqual(payload["layouts_written"], 1)

    def test_allows_existing_dir_with_non_tpl_files(self):
        # Dir with .gitignore, README.md, etc. is fine — only .tpl files block
        client = _make_client()
        client.get_all.return_value = [
            {"id": 1, "title": "x", "component": False, "updated_at": ""},
        ]
        client.get.return_value = {"id": 1, "body": "x-body"}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "with_other"
            target.mkdir(parents=True)
            (target / "README.md").write_text("docs", encoding="utf-8")
            layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            self.assertTrue((target / "layouts" / "x.tpl").exists())
            self.assertTrue((target / "README.md").exists())  # not clobbered

    def test_creates_parent_dirs(self):
        client = _make_client()
        client.get_all.return_value = []
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "deep" / "nested" / "tree"
            layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            self.assertTrue((target / "manifest.json").exists())

    def test_api_failure_returns_error(self):
        client = _make_client()
        client.get_all.side_effect = urllib.error.URLError("network down")
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            result = layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            self.assertTrue(result.isError)
            payload = json.loads(result.content[0].text)
            self.assertIn("error", payload)
            self.assertIn("layouts_pull", payload["error"])

    def test_per_layout_detail_failure_continues(self):
        # Single layout 404 → per-layout error, others still written.
        # Detail fetches now run in parallel (parallel_map), so map URL → response
        # explicitly rather than relying on positional side_effect ordering —
        # threads consume side_effect in completion order, not submission order.
        client = _make_client()
        client.get_all.return_value = [
            {"id": 1, "title": "ok", "component": False, "updated_at": ""},
            {"id": 2, "title": "bad", "component": False, "updated_at": ""},
            {"id": 3, "title": "ok2", "component": False, "updated_at": ""},
        ]
        responses = {
            "/layouts/1": {"id": 1, "body": "ok-body"},
            "/layouts/2": urllib.error.HTTPError("u", 404, "Not Found", {}, None),
            "/layouts/3": {"id": 3, "body": "ok2-body"},
        }

        def get_side_effect(url):
            resp = responses[url]
            if isinstance(resp, Exception):
                raise resp
            return resp

        client.get.side_effect = get_side_effect
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            result = layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            self.assertTrue((target / "layouts" / "ok.tpl").exists())
            self.assertFalse((target / "layouts" / "bad.tpl").exists())
            self.assertTrue((target / "layouts" / "ok2.tpl").exists())
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["layouts_written"], 2)
        self.assertEqual(len(breakdown["per_layout_errors"]), 1)
        self.assertEqual(breakdown["per_layout_errors"][0]["layout_id"], 2)

    def test_empty_target_dir_rejected(self):
        client = _make_client()
        result = layouts_sync_tools.call_tool(
            "layouts_pull",
            {"target_dir": ""},
            client,
        )
        client.get_all.assert_not_called()
        self.assertTrue(result.isError)
        payload = json.loads(result.content[0].text)
        self.assertIn("error", payload)

    def test_relative_path_rejected(self):
        client = _make_client()
        result = layouts_sync_tools.call_tool(
            "layouts_pull",
            {"target_dir": "tree/foo"},
            client,
        )
        client.get_all.assert_not_called()
        self.assertTrue(result.isError)
        payload = json.loads(result.content[0].text)
        self.assertIn("error", payload)
        self.assertIn("absolute path", payload["error"])

    def test_dot_relative_path_rejected(self):
        client = _make_client()
        result = layouts_sync_tools.call_tool(
            "layouts_pull",
            {"target_dir": "./tree"},
            client,
        )
        client.get_all.assert_not_called()
        self.assertTrue(result.isError)
        payload = json.loads(result.content[0].text)
        self.assertIn("absolute path", payload["error"])

    def test_uses_parallel_map_with_max_workers_eight(self):
        # Per spec § 4.3: read-only fetches use max_workers=8. Verify the
        # call site wires through to parallel_map with the right URL list
        # and worker cap. (Mock the helper at the import site, not the
        # underlying ThreadPoolExecutor.)
        from unittest.mock import patch

        client = _make_client()
        client.get_all.return_value = [
            {"id": 11, "title": "a", "component": False, "updated_at": ""},
            {"id": 22, "title": "b", "component": True, "updated_at": ""},
            {"id": 33, "title": "c", "component": False, "updated_at": ""},
        ]
        # parallel_map normally returns [(item, result, exc), ...] in input
        # order — keep the contract honest in the fake.
        fake_results = [
            ("/layouts/11", {"body": "a-body"}, None),
            ("/layouts/22", {"body": "b-body"}, None),
            ("/layouts/33", {"body": "c-body"}, None),
        ]
        with patch.object(
            layouts_sync_tools,
            "parallel_map",
            return_value=fake_results,
        ) as mock_pmap:
            with tempfile.TemporaryDirectory() as tmpdir:
                target = Path(tmpdir) / "tree"
                layouts_sync_tools.call_tool(
                    "layouts_pull",
                    {"target_dir": str(target)},
                    client,
                )

        # parallel_map called exactly once with the right args
        self.assertEqual(mock_pmap.call_count, 1)
        call = mock_pmap.call_args
        # Positional: fn, items
        self.assertIs(call.args[0], client.get)
        self.assertEqual(
            list(call.args[1]),
            ["/layouts/11", "/layouts/22", "/layouts/33"],
        )
        # max_workers must be 8 (read-only fetches)
        self.assertEqual(call.kwargs.get("max_workers"), 8)

    def test_layouts_pull_rejects_title_with_dotdot(self):
        # A malicious or buggy Voog admin sets a layout title to "../../etc/passwd".
        # _layouts_pull naively joins title into the file path, which would write
        # OUTSIDE target_dir. Defense: skip the layout, capture per-layout error,
        # and never touch the filesystem at the escaped path.
        client = _make_client()
        client.get_all.return_value = [
            {"id": 1, "title": "ok", "component": False, "updated_at": ""},
            {
                "id": 2,
                "title": "../../etc/passwd",
                "component": False,
                "updated_at": "",
            },
            {"id": 3, "title": "also/bad", "component": False, "updated_at": ""},
            {"id": 4, "title": r"win\style", "component": False, "updated_at": ""},
        ]
        client.get.side_effect = lambda url: {"id": int(url.rsplit("/", 1)[1]), "body": "x"}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            result = layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            self.assertTrue((target / "layouts" / "ok.tpl").exists())
            outside = Path(tmpdir) / "etc" / "passwd"
            self.assertFalse(outside.exists())
            for path in Path(tmpdir).rglob("*"):
                if path.is_file():
                    self.assertTrue(
                        str(path).startswith(str(target)),
                        f"file written outside target_dir: {path}",
                    )

        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["layouts_written"], 1)
        errors = breakdown["per_layout_errors"]
        self.assertEqual(len(errors), 3)
        rejected_ids = {e["layout_id"] for e in errors}
        self.assertEqual(rejected_ids, {2, 3, 4})
        for entry in errors:
            self.assertIn("path-unsafe", entry["error"])

    def test_one_detail_fetch_fails_others_written(self):
        # Phase A produces a mixed-result list: one exception, two successes.
        # Phase B (sequential write loop) must surface the failure in
        # per_layout_errors AND write .tpl files for the other two layouts.
        from unittest.mock import patch

        client = _make_client()
        client.get_all.return_value = [
            {"id": 1, "title": "ok-a", "component": False, "updated_at": ""},
            {"id": 2, "title": "broken", "component": False, "updated_at": ""},
            {"id": 3, "title": "ok-b", "component": True, "updated_at": ""},
        ]
        boom = urllib.error.HTTPError("u", 500, "Server Error", {}, None)
        fake_results = [
            ("/layouts/1", {"body": "a-body"}, None),
            ("/layouts/2", None, boom),
            ("/layouts/3", {"body": "b-body"}, None),
        ]
        with patch.object(
            layouts_sync_tools,
            "parallel_map",
            return_value=fake_results,
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                target = Path(tmpdir) / "tree"
                result = layouts_sync_tools.call_tool(
                    "layouts_pull",
                    {"target_dir": str(target)},
                    client,
                )

                # Two .tpl files written, the broken one absent
                self.assertTrue((target / "layouts" / "ok-a.tpl").exists())
                self.assertFalse((target / "layouts" / "broken.tpl").exists())
                self.assertTrue((target / "components" / "ok-b.tpl").exists())

        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["layouts_written"], 1)
        self.assertEqual(breakdown["components_written"], 1)
        # Exactly one entry in per_layout_errors, shape preserved (spec § 4.5)
        self.assertEqual(len(breakdown["per_layout_errors"]), 1)
        self.assertEqual(breakdown["per_layout_errors"][0]["layout_id"], 2)
        self.assertIn("error", breakdown["per_layout_errors"][0])

    def test_layouts_pull_uses_include_body(self):
        # S1 — list call must request include_body=true.
        client = _make_client()
        client.get_all.return_value = [
            {
                "id": 1,
                "title": "x",
                "component": False,
                "updated_at": "",
                "body": "list-body-content",
            },
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
        # Verify the params kwarg carried include_body=true. The pull also
        # lists /layout_assets now, so assert on the /layouts call rather
        # than on it being the only one.
        layouts_calls = [c for c in client.get_all.call_args_list if c.args[0] == "/layouts"]
        self.assertEqual(len(layouts_calls), 1)
        self.assertEqual(layouts_calls[0].kwargs.get("params"), {"include_body": "true"})

    def test_layouts_pull_skips_detail_when_body_present_on_list(self):
        # S1 — when list response carries `body`, no per-id detail fetch.
        client = _make_client()
        client.get_all.return_value = [
            {
                "id": 1,
                "title": "x",
                "component": False,
                "updated_at": "",
                "body": "<html>list-body</html>",
            },
            {
                "id": 2,
                "title": "header",
                "component": True,
                "updated_at": "",
                "body": "<nav>list-component</nav>",
            },
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            # Files written from list-supplied bodies.
            self.assertEqual(
                (target / "layouts" / "x.tpl").read_text(encoding="utf-8"),
                "<html>list-body</html>",
            )
            self.assertEqual(
                (target / "components" / "header.tpl").read_text(encoding="utf-8"),
                "<nav>list-component</nav>",
            )
        # No per-id detail fetches should have happened.
        client.get.assert_not_called()

    def test_layouts_pull_falls_back_to_detail_when_body_missing(self):
        # S1 — older Voog deploys may not honor include_body; verify fallback.
        client = _make_client()
        client.get_all.return_value = [
            {"id": 1, "title": "no-body", "component": False, "updated_at": ""},
            {
                "id": 2,
                "title": "has-body",
                "component": False,
                "updated_at": "",
                "body": "<html>list-body</html>",
            },
            {"id": 3, "title": "empty-body", "component": False, "updated_at": "", "body": ""},
        ]
        details = {
            "/layouts/1": {"id": 1, "body": "<html>detail-1</html>"},
            "/layouts/3": {"id": 3, "body": "<html>detail-3</html>"},
        }
        client.get.side_effect = lambda url: details[url]
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            layouts_sync_tools.call_tool(
                "layouts_pull",
                {"target_dir": str(target)},
                client,
            )
            # Layouts 1 and 3 took fallback detail path; layout 2 used list body.
            self.assertEqual(
                (target / "layouts" / "no-body.tpl").read_text(encoding="utf-8"),
                "<html>detail-1</html>",
            )
            self.assertEqual(
                (target / "layouts" / "has-body.tpl").read_text(encoding="utf-8"),
                "<html>list-body</html>",
            )
            self.assertEqual(
                (target / "layouts" / "empty-body.tpl").read_text(encoding="utf-8"),
                "<html>detail-3</html>",
            )
        # Exactly 2 detail fetches — for layouts 1 and 3, not 2.
        self.assertEqual(client.get.call_count, 2)
        called_urls = sorted(c.args[0] for c in client.get.call_args_list)
        self.assertEqual(called_urls, ["/layouts/1", "/layouts/3"])


def _make_pulled_tree(target: Path, manifest: dict, contents: dict):
    """Materialize a fake pulled tree: manifest.json + per-rel-path files.

    contents is {rel_path: text}; manifest is {rel_path: {id, type, updated_at}}.
    """
    target.mkdir(parents=True, exist_ok=True)
    for rel_path, text in contents.items():
        full = target / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
    (target / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


class TestLayoutsPush(unittest.TestCase):
    def test_pushes_all_when_files_null(self):
        client = _make_client()
        client.put.return_value = {}  # PUT body irrelevant
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/default.tpl": {"id": 100, "type": "layout", "updated_at": ""},
                    "components/header.tpl": {"id": 200, "type": "layout", "updated_at": ""},
                },
                contents={
                    "layouts/default.tpl": "<html>v2</html>",
                    "components/header.tpl": "<nav>v2</nav>",
                },
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target), "files": None},
                client,
            )
        # 2 PUT calls
        self.assertEqual(client.put.call_count, 2)
        calls = sorted(
            [
                (c.args[0], c.args[1]["body"])
                if len(c.args) > 1
                else (c.args[0], c.kwargs["data"]["body"])
                for c in client.put.call_args_list
            ]
        )
        self.assertEqual(
            calls,
            [
                ("/layouts/100", "<html>v2</html>"),
                ("/layouts/200", "<nav>v2</nav>"),
            ],
        )
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["total"], 2)
        self.assertEqual(breakdown["succeeded"], 2)
        self.assertEqual(breakdown["failed"], 0)

    def test_file_holding_the_redaction_placeholder_is_not_pushed(self):
        client = _make_client()
        client.put.return_value = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/a.tpl": {"id": 1, "type": "layout", "updated_at": ""},
                    "layouts/b.tpl": {"id": 2, "type": "layout", "updated_at": ""},
                },
                contents={"layouts/a.tpl": f"key = '{PLACEHOLDER}'", "layouts/b.tpl": "B"},
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push", {"target_dir": str(target), "files": None}, client
            )
        self.assertEqual([c.args[0] for c in client.put.call_args_list], ["/layouts/2"])
        breakdown = json.loads(result[1].text)
        self.assertEqual((breakdown["succeeded"], breakdown["failed"]), (1, 1))

    def test_pushes_only_specified_files(self):
        client = _make_client()
        client.put.return_value = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/a.tpl": {"id": 1, "type": "layout", "updated_at": ""},
                    "layouts/b.tpl": {"id": 2, "type": "layout", "updated_at": ""},
                },
                contents={
                    "layouts/a.tpl": "A",
                    "layouts/b.tpl": "B",
                },
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target), "files": ["layouts/a.tpl"]},
                client,
            )
        # Only /layouts/1 pushed
        self.assertEqual(client.put.call_count, 1)
        args = client.put.call_args
        self.assertEqual(args.args[0], "/layouts/1")
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["total"], 1)
        self.assertEqual(breakdown["succeeded"], 1)

    def test_missing_manifest_returns_error(self):
        client = _make_client()
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            target.mkdir(parents=True)
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
            client.put.assert_not_called()
            self.assertTrue(result.isError)
            payload = json.loads(result.content[0].text)
            self.assertIn("error", payload)
            self.assertIn("manifest", payload["error"])

    def test_missing_file_in_manifest_captured_per_file(self):
        # Manifest references a file that doesn't exist on disk — captured
        # in per-file breakdown, doesn't abort the rest of the push.
        client = _make_client()
        client.put.return_value = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/exists.tpl": {"id": 1, "type": "layout", "updated_at": ""},
                    "layouts/missing.tpl": {"id": 2, "type": "layout", "updated_at": ""},
                },
                contents={
                    "layouts/exists.tpl": "exists-body",
                    # missing.tpl intentionally NOT created
                },
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
        # Only one PUT (the existing file)
        self.assertEqual(client.put.call_count, 1)
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["total"], 2)
        self.assertEqual(breakdown["succeeded"], 1)
        self.assertEqual(breakdown["failed"], 1)
        # Per-file failure entry mentions the missing path
        failed_entries = [r for r in breakdown["results"] if not r["ok"]]
        self.assertEqual(len(failed_entries), 1)
        self.assertEqual(failed_entries[0]["file"], "layouts/missing.tpl")

    def test_per_file_put_failure_captured(self):
        client = _make_client()

        # /layouts/1 (a.tpl) succeeds, /layouts/2 (b.tpl) fails. Keyed by
        # path so the success/failure binding stays invariant under
        # ThreadPoolExecutor's non-deterministic call order.
        def put_dispatch(path, body, **kwargs):
            if path == "/layouts/1":
                return {}
            if path == "/layouts/2":
                raise urllib.error.HTTPError("u", 422, "Unprocessable", {}, None)
            raise AssertionError(f"unexpected path: {path}")

        client.put.side_effect = put_dispatch
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/a.tpl": {"id": 1, "type": "layout", "updated_at": ""},
                    "layouts/b.tpl": {"id": 2, "type": "layout", "updated_at": ""},
                },
                contents={
                    "layouts/a.tpl": "A",
                    "layouts/b.tpl": "B",
                },
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["total"], 2)
        self.assertEqual(breakdown["succeeded"], 1)
        self.assertEqual(breakdown["failed"], 1)

    def test_asset_entry_routes_to_layout_assets_endpoint(self):
        # Issue #138: pulled trees mix layouts with assets, and pushing an
        # asset from disk is the only byte-exact deploy path an MCP host has.
        # Each type must reach its OWN endpoint and payload field — an asset
        # id sent to PUT /layouts/{id} would either 404 or, where the
        # id-spaces collide, overwrite a real layout's body with CSS/JS.
        client = _make_client()
        css = "body { color: red; }"
        client.put.side_effect = lambda path, payload: (
            {"id": 50, "size": len(css)}
            if path.startswith("/layout_assets/")
            else {"id": 100, "updated_at": "2026-08-12T10:00:00.000Z"}
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/page.tpl": {"id": 100, "type": "layout", "updated_at": ""},
                    "stylesheets/main.css": {
                        "id": 50,
                        "type": "layout_asset",
                        "asset_type": "stylesheet",
                        "updated_at": "",
                    },
                },
                contents={
                    "layouts/page.tpl": "page-body",
                    "stylesheets/main.css": css,
                },
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
        calls = {c.args[0]: c.args[1] for c in client.put.call_args_list}
        self.assertEqual(client.put.call_count, 2)
        # Layout keeps {body}; asset gets {data} at /layout_assets/{id}.
        self.assertEqual(calls["/layouts/100"], {"body": "page-body"})
        self.assertEqual(calls["/layout_assets/50"], {"data": css})
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["total"], 2)
        self.assertEqual(breakdown["succeeded"], 2)
        self.assertEqual(breakdown["failed"], 0)

    def test_asset_entry_current_type_spelling_also_routes(self):
        # `voog pull` writes type="asset"; legacy voog.py wrote
        # "layout_asset". Both must reach /layout_assets/{id}.
        client = _make_client()
        js = "console.log('hi');"
        client.put.return_value = {"id": 51, "size": len(js)}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "javascripts/app.js": {
                        "id": 51,
                        "type": "asset",
                        "asset_type": "javascript",
                        "updated_at": "",
                    },
                },
                contents={"javascripts/app.js": js},
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
        self.assertEqual(client.put.call_args.args[0], "/layout_assets/51")
        self.assertEqual(client.put.call_args.args[1], {"data": js})
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["succeeded"], 1)

    def test_asset_size_mismatch_reported_as_failure(self):
        # Issue #96: Voog answers some no-op asset PUTs with a clean 200.
        # The size signal (characters, not bytes) is what catches it — a ✓
        # on an unwritten file is the failure mode this whole path exists
        # to avoid.
        client = _make_client()
        client.put.return_value = {"id": 52, "size": 0}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "javascripts/app.js": {"id": 52, "type": "asset", "updated_at": ""},
                },
                contents={"javascripts/app.js": "console.log('hi');"},
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["failed"], 1)
        failed = [r for r in breakdown["results"] if not r["ok"]][0]
        self.assertEqual(failed["file"], "javascripts/app.js")
        self.assertIn("NOT updated", failed["error"])

    def test_unknown_manifest_type_still_captured_as_failure(self):
        # Anything outside the shared dispatch table stays a per-file
        # failure rather than being guessed at.
        client = _make_client()
        client.put.return_value = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "images/logo.png": {"id": 70, "type": "binary_asset", "updated_at": ""},
                },
                contents={"images/logo.png": "not-really-binary"},
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
        self.assertEqual(client.put.call_count, 0)
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["failed"], 1)
        failed = [r for r in breakdown["results"] if not r["ok"]][0]
        self.assertIn("binary_asset", failed["error"])

    def test_missing_file_in_explicit_files_arg_still_captured(self):
        # User passes `files=["typo.tpl"]` that's not in manifest — captured
        # as failure rather than silent skip.
        client = _make_client()
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/a.tpl": {"id": 1, "type": "layout", "updated_at": ""},
                },
                contents={"layouts/a.tpl": "A"},
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target), "files": ["layouts/typo.tpl"]},
                client,
            )
        client.put.assert_not_called()
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["total"], 1)
        self.assertEqual(breakdown["failed"], 1)

    def test_relative_path_rejected(self):
        client = _make_client()
        result = layouts_sync_tools.call_tool(
            "layouts_push",
            {"target_dir": "tree/foo"},
            client,
        )
        client.put.assert_not_called()
        self.assertTrue(result.isError)
        payload = json.loads(result.content[0].text)
        self.assertIn("absolute path", payload["error"])

    def test_empty_target_dir_rejected(self):
        client = _make_client()
        result = layouts_sync_tools.call_tool(
            "layouts_push",
            {"target_dir": ""},
            client,
        )
        client.put.assert_not_called()
        self.assertTrue(result.isError)
        payload = json.loads(result.content[0].text)
        self.assertIn("error", payload)

    def test_uses_parallel_map_with_max_workers_four(self):
        # Spec § 4.3: writes use max_workers=4 (more conservative than reads).
        client = _make_client()
        client.put.return_value = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/a.tpl": {"id": 1, "type": "layout", "updated_at": ""},
                    "layouts/b.tpl": {"id": 2, "type": "layout", "updated_at": ""},
                },
                contents={
                    "layouts/a.tpl": "A",
                    "layouts/b.tpl": "B",
                },
            )
            with patch(
                "voog.mcp.tools.layouts_sync.parallel_map",
                wraps=layouts_sync_tools.parallel_map,
            ) as wrapped:
                layouts_sync_tools.call_tool(
                    "layouts_push",
                    {"target_dir": str(target)},
                    client,
                )
        wrapped.assert_called_once()
        _args, kwargs = wrapped.call_args
        self.assertEqual(kwargs.get("max_workers"), 4)

    def test_layouts_push_blocks_manifest_path_traversal(self):
        # Manifest entry with rel_path that escapes target_dir via "../".
        # Defense-in-depth: even if a hand-edited or corrupted manifest contains
        # "../escape.tpl", the push must NOT read/PUT it. Reported as per-file
        # failure with "path traversal blocked".
        client = _make_client()
        client.put.return_value = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            outside = Path(tmpdir) / "escape.tpl"
            outside.write_text("SECRET", encoding="utf-8")
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/ok.tpl": {"id": 1, "type": "layout", "updated_at": ""},
                    "../escape.tpl": {"id": 999, "type": "layout", "updated_at": ""},
                },
                contents={"layouts/ok.tpl": "ok-body"},
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
        self.assertEqual(client.put.call_count, 1)
        self.assertEqual(client.put.call_args.args[0], "/layouts/1")
        # Belt-and-braces: no PUT body anywhere contains the planted secret.
        for call in client.put.call_args_list:
            body = call.args[1].get("body", "") if len(call.args) > 1 else ""
            self.assertNotIn("SECRET", body)
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["total"], 2)
        self.assertEqual(breakdown["succeeded"], 1)
        self.assertEqual(breakdown["failed"], 1)
        failed = [r for r in breakdown["results"] if not r["ok"]][0]
        self.assertEqual(failed["file"], "../escape.tpl")
        self.assertIn("path traversal blocked", failed["error"])

    def test_one_of_n_put_failure_isolated(self):
        # 1-of-N PUT failure: that file reports ok=False with error; others ok=True.
        client = _make_client()

        def put_side_effect(path, body):
            if path == "/layouts/2":
                raise urllib.error.HTTPError("u", 500, "boom", {}, None)
            return {}

        client.put.side_effect = put_side_effect
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/a.tpl": {"id": 1, "type": "layout", "updated_at": ""},
                    "layouts/b.tpl": {"id": 2, "type": "layout", "updated_at": ""},
                    "layouts/c.tpl": {"id": 3, "type": "layout", "updated_at": ""},
                    "layouts/d.tpl": {"id": 4, "type": "layout", "updated_at": ""},
                },
                contents={
                    "layouts/a.tpl": "A",
                    "layouts/b.tpl": "B",
                    "layouts/c.tpl": "C",
                    "layouts/d.tpl": "D",
                },
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target)},
                client,
            )
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["total"], 4)
        self.assertEqual(breakdown["succeeded"], 3)
        self.assertEqual(breakdown["failed"], 1)
        results_by_file = {r["file"]: r for r in breakdown["results"]}
        self.assertTrue(results_by_file["layouts/a.tpl"]["ok"])
        self.assertFalse(results_by_file["layouts/b.tpl"]["ok"])
        self.assertEqual(results_by_file["layouts/b.tpl"]["id"], 2)
        self.assertIn("error", results_by_file["layouts/b.tpl"])
        self.assertTrue(results_by_file["layouts/c.tpl"]["ok"])
        self.assertTrue(results_by_file["layouts/d.tpl"]["ok"])


class TestUnknownTool(unittest.TestCase):
    def test_unknown_name_returns_error(self):
        client = _make_client()
        result = layouts_sync_tools.call_tool(
            "nonexistent",
            {},
            client,
        )
        self.assertTrue(result.isError)
        payload = json.loads(result.content[0].text)
        self.assertIn("error", payload)


class TestServerToolRegistry(unittest.TestCase):
    def test_layouts_sync_in_tool_groups(self):
        from voog.mcp import server

        self.assertIn(layouts_sync_tools, server.TOOL_GROUPS)

    def test_no_tool_name_collisions(self):
        from voog.mcp import server

        all_names = [tool.name for group in server.TOOL_GROUPS for tool in group.get_tools()]
        self.assertEqual(len(all_names), len(set(all_names)), f"Duplicate tool names: {all_names}")


class TestAllToolsRequireSite(unittest.TestCase):
    def test_all_tools_require_site(self):
        from voog.mcp.tools import layouts_sync as mod

        for tool in mod.get_tools():
            self.assertIn(
                "site",
                tool.inputSchema.get("required", []),
                f"tool {tool.name} must require 'site'",
            )


class TestLayoutsPushManifestAnchor(unittest.TestCase):
    """The no-op check needs a manifest anchor that moves.

    `verify_persisted` compares the response's updated_at against the
    manifest's. `voog push` writes the new value back after each success
    ("so a second push without an intervening pull still has a fresh
    anchor"); without that, the MCP tool's advertised "a PUT that returns
    200 without persisting is reported as a failure" holds only until the
    first successful push.
    """

    def test_successful_push_advances_the_manifest_timestamp(self):
        client = _make_client()
        client.put.return_value = {"id": 100, "updated_at": "2026-08-13T10:00:00.000Z"}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/page.tpl": {
                        "id": 100,
                        "type": "layout",
                        "updated_at": "2026-08-01T00:00:00.000Z",
                    }
                },
                contents={"layouts/page.tpl": "body"},
            )
            layouts_sync_tools.call_tool("layouts_push", {"target_dir": str(target)}, client)
            written = json.loads((target / "manifest.json").read_text())
        self.assertEqual(written["layouts/page.tpl"]["updated_at"], "2026-08-13T10:00:00.000Z")

    def test_second_push_that_no_ops_is_caught(self):
        # The regression this exists for: push, then push again against a
        # server that quietly does nothing and echoes the same timestamp.
        client = _make_client()
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/page.tpl": {
                        "id": 100,
                        "type": "layout",
                        "updated_at": "2026-08-01T00:00:00.000Z",
                    }
                },
                contents={"layouts/page.tpl": "body"},
            )
            client.put.return_value = {"id": 100, "updated_at": "2026-08-13T10:00:00.000Z"}
            first = layouts_sync_tools.call_tool(
                "layouts_push", {"target_dir": str(target)}, client
            )
            self.assertEqual(json.loads(first[1].text)["succeeded"], 1)

            # Server no-ops: same updated_at as the write we just recorded.
            second = layouts_sync_tools.call_tool(
                "layouts_push", {"target_dir": str(target)}, client
            )
        breakdown = json.loads(second[1].text)
        self.assertEqual(breakdown["failed"], 1)
        self.assertIn("did not advance", breakdown["results"][0]["error"])

    def test_naive_manifest_timestamp_does_not_crash_the_push(self):
        # A hand-written manifest can carry a tz-naive timestamp; comparing
        # it with Voog's "…Z" raises TypeError, which used to escape the
        # results loop AFTER the PUTs had landed, losing every per-file result.
        client = _make_client()
        client.put.return_value = {"id": 100, "updated_at": "2026-08-13T10:00:00.000Z"}
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            _make_pulled_tree(
                target,
                manifest={
                    "layouts/page.tpl": {
                        "id": 100,
                        "type": "layout",
                        "updated_at": "2026-01-01T00:00:00",
                    }
                },
                contents={"layouts/page.tpl": "body"},
            )
            result = layouts_sync_tools.call_tool(
                "layouts_push", {"target_dir": str(target)}, client
            )
        breakdown = json.loads(result[1].text)
        self.assertEqual(breakdown["succeeded"], 1)


class TestLayoutsPullAssets(unittest.TestCase):
    """layouts_pull must emit type=asset entries (issue #140 / review).

    layouts_push advertises itself as THE byte-exact way to deploy a
    .js/.css file, but that needs asset entries in the manifest. Before
    this, only the CLI's `voog pull` wrote them — so on an MCP-only host
    the advertised path had nothing to push and the promise was empty.
    """

    def _client(self, assets, detail=None):
        client = _make_client()

        def _get_all(path, **kwargs):
            if path == "/layouts":
                return [{"id": 1, "title": "x", "component": False, "updated_at": "", "body": "b"}]
            if path == "/layout_assets":
                return assets
            return []

        client.get_all.side_effect = _get_all
        client.get.side_effect = lambda url: (detail or {}).get(url, {})
        return client

    def test_editable_asset_lands_in_manifest_and_on_disk(self):
        client = self._client(
            [
                {
                    "id": 50,
                    "filename": "main.css",
                    "asset_type": "stylesheet",
                    "editable": True,
                    "updated_at": "2026-08-01T00:00:00.000Z",
                }
            ],
            detail={"/layout_assets/50": {"id": 50, "data": "body{color:red}"}},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            result = layouts_sync_tools.call_tool(
                "layouts_pull", {"target_dir": str(target)}, client
            )
            manifest = json.loads((target / "manifest.json").read_text())
            self.assertEqual(
                (target / "stylesheets" / "main.css").read_text(encoding="utf-8"),
                "body{color:red}",
            )
        self.assertEqual(
            manifest["stylesheets/main.css"],
            {
                "id": 50,
                "type": "asset",
                "kind": "stylesheet",
                "updated_at": "2026-08-01T00:00:00.000Z",
            },
        )
        self.assertEqual(json.loads(result[1].text)["assets_written"], 1)

    def test_pulled_asset_is_pushable_round_trip(self):
        # The actual promise: pull with MCP, then push with MCP.
        client = self._client(
            [{"id": 51, "filename": "app.js", "asset_type": "javascript", "editable": True}],
            detail={"/layout_assets/51": {"id": 51, "data": "console.log(1)"}},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            layouts_sync_tools.call_tool("layouts_pull", {"target_dir": str(target)}, client)
            push_client = _make_client()
            push_client.put.return_value = {"id": 51, "size": len("console.log(1)")}
            result = layouts_sync_tools.call_tool(
                "layouts_push",
                {"target_dir": str(target), "files": ["javascripts/app.js"]},
                push_client,
            )
        self.assertEqual(push_client.put.call_args.args[0], "/layout_assets/51")
        self.assertEqual(json.loads(result[1].text)["succeeded"], 1)

    def test_binary_asset_skipped(self):
        # No `data` to round-trip; layout_asset_upload is the tool for those.
        client = self._client(
            [{"id": 52, "filename": "favicon.png", "asset_type": "image", "editable": False}]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            result = layouts_sync_tools.call_tool(
                "layouts_pull", {"target_dir": str(target)}, client
            )
            manifest = json.loads((target / "manifest.json").read_text())
        self.assertNotIn("images/favicon.png", manifest)
        self.assertEqual(json.loads(result[1].text)["assets_written"], 0)

    def test_unsafe_asset_filename_refused(self):
        client = self._client(
            [{"id": 53, "filename": "../escape.css", "asset_type": "stylesheet", "editable": True}],
            detail={"/layout_assets/53": {"id": 53, "data": "x"}},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            layouts_sync_tools.call_tool("layouts_pull", {"target_dir": str(target)}, client)
            self.assertFalse((Path(tmpdir) / "escape.css").exists())
            manifest = json.loads((target / "manifest.json").read_text())
        self.assertNotIn("stylesheets/../escape.css", manifest)

    def test_layout_assets_failure_does_not_lose_the_layouts(self):
        client = _make_client()

        def _get_all(path, **kwargs):
            if path == "/layouts":
                return [{"id": 1, "title": "x", "component": False, "updated_at": "", "body": "b"}]
            raise RuntimeError("boom")

        client.get_all.side_effect = _get_all
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tree"
            result = layouts_sync_tools.call_tool(
                "layouts_pull", {"target_dir": str(target)}, client
            )
            manifest = json.loads((target / "manifest.json").read_text())
        self.assertIn("layouts/x.tpl", manifest)
        self.assertEqual(json.loads(result[1].text)["layouts_written"], 1)


if __name__ == "__main__":
    unittest.main()

"""Credentials in Voog responses must not reach the MCP client.

Payload shapes copy live responses (field names and nesting) with made-up
values: ``GET /people`` and ``GET /ecommerce/v1/delivery_provider_configs``.
"""

import asyncio
import json
import unittest
from unittest.mock import MagicMock, patch

from tests.test_server_async_dispatch import _capture_handlers
from voog._secrets import (
    PLACEHOLDER,
    contains_placeholder,
    is_secret_name,
    redact_secrets,
    scrub_text,
)
from voog.client import VoogClient
from voog.errors import error_response, success_response
from voog.mcp.resources._helpers import json_response
from voog.mcp.tools import clone as clone_tools
from voog.mcp.tools import raw as raw_tools

# Same length as a real Voog token. ``_capture_handlers`` configures a short
# dummy one, so TestServerDispatch swaps this in when the client is built.
SITE_TOKEN = "0123456789abcdef0123456789abcdef"

PEOPLE = [
    {
        "id": 1,
        "email": "owner@example.com",
        "owner": True,
        "status": "active",
        "api_token": SITE_TOKEN,
    },
    {"id": 2, "email": "editor@example.com", "owner": False, "status": "active"},
]
PROVIDER_CONFIGS = [
    {
        "id": 7,
        "config": {
            "partner_code": "P-1",
            "password": "hunter2-hunter2",
            "phone": "+372000",
            "sandbox": False,
        },
    }
]


class TestIsSecretName(unittest.TestCase):
    def test_credential_names(self):
        for name in (
            "api_token",
            "apiToken",
            "API-Key",
            "password",
            "omniva_password",
            "client_secret",
            "stripe_secret_key",
            "access_token",
            "token",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_secret_name(name))

    def test_ordinary_names(self):
        for name in (
            "id",
            "code",
            "page_token",
            "public_key",
            "key",
            "password_protected",
            "secretary",
            "url",
            7,
            None,
        ):
            with self.subTest(name=name):
                self.assertFalse(is_secret_name(name))


class TestRedactSecrets(unittest.TestCase):
    def test_people_response(self):
        out = redact_secrets(PEOPLE)
        self.assertEqual(out[0]["api_token"], PLACEHOLDER)
        self.assertEqual(out[0]["email"], "owner@example.com")
        self.assertEqual(out[1], PEOPLE[1])

    def test_nested_provider_config(self):
        out = redact_secrets(PROVIDER_CONFIGS)
        self.assertEqual(
            out[0]["config"],
            {
                "partner_code": "P-1",
                "password": PLACEHOLDER,
                "phone": "+372000",
                "sandbox": False,
            },
        )

    def test_input_is_not_mutated(self):
        before = json.dumps(PEOPLE)
        redact_secrets(PEOPLE)
        self.assertEqual(json.dumps(PEOPLE), before)

    def test_unset_and_boolean_values_stay_visible(self):
        data = {"password": None, "api_token": "", "client_secret": False, "api_key": True}
        self.assertEqual(redact_secrets(data), data)

    def test_container_and_number_under_secret_name(self):
        out = redact_secrets({"secret": {"value": "x"}, "password": 1234, "api_key": []})
        self.assertEqual(out, {"secret": PLACEHOLDER, "password": PLACEHOLDER, "api_key": []})


class TestScrubText(unittest.TestCase):
    def test_every_occurrence(self):
        text = f"a {SITE_TOKEN} b {SITE_TOKEN}"
        self.assertEqual(scrub_text(text, {SITE_TOKEN}), f"a {PLACEHOLDER} b {PLACEHOLDER}")

    def test_untrimmed_secret_matches_its_escaped_form(self):
        text = f"Illegal header value {(SITE_TOKEN + chr(10)).encode()!r}"
        self.assertNotIn(SITE_TOKEN, scrub_text(text, {SITE_TOKEN + "\n"}))

    def test_short_value_is_ignored(self):
        self.assertEqual(scrub_text("dummy text", {"dummy", ""}), "dummy text")


class TestContainsPlaceholder(unittest.TestCase):
    def test_deep(self):
        self.assertTrue(contains_placeholder({"body": {"config": [{"password": PLACEHOLDER}]}}))
        self.assertTrue(contains_placeholder({"body": f"x {PLACEHOLDER} y"}))

    def test_absent(self):
        self.assertFalse(contains_placeholder({"body": {"a": [1, None, "redacted"]}}))


class TestResponseHelpers(unittest.TestCase):
    def test_success_response(self):
        for blocks in (success_response(PEOPLE), success_response(PEOPLE, summary="ok")):
            self.assertNotIn(SITE_TOKEN, blocks[-1].text)
            self.assertEqual(json.loads(blocks[-1].text)[0]["api_token"], PLACEHOLDER)

    def test_error_response_details_and_extra(self):
        result = error_response("x", details={"password": "p"}, extra={"rows": PEOPLE})
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload["details"]["password"], PLACEHOLDER)
        self.assertEqual(payload["rows"][0]["api_token"], PLACEHOLDER)
        self.assertTrue(result.isError)

    def test_resource_json_response(self):
        self.assertNotIn(SITE_TOKEN, json_response(PEOPLE)[0].content)


class TestServerDispatch(unittest.TestCase):
    """Through the real handlers, with only the HTTP call replaced."""

    def setUp(self):
        self.handlers, _ = _capture_handlers()

        def init_with_real_length_token(client, *args, **kwargs):
            kwargs["api_token"] = SITE_TOKEN
            original_init(client, *args, **kwargs)

        original_init = VoogClient.__init__
        patcher = patch.object(VoogClient, "__init__", init_with_real_length_token)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _call(self, name, **arguments):
        return asyncio.run(self.handlers["call_tool"](name, {"site": "test", **arguments}))

    def test_people_read_hides_the_token(self):
        with patch.object(VoogClient, "get", return_value=PEOPLE):
            result = self._call("voog_admin_api_read", path="/people")
        text = "".join(block.text for block in result)
        self.assertNotIn(SITE_TOKEN, text)
        self.assertIn("owner@example.com", text)

    def test_token_under_an_ordinary_field_name(self):
        with patch.object(VoogClient, "get", return_value={"note": f"key={SITE_TOKEN}"}):
            result = self._call("voog_admin_api_read", path="/site")
        self.assertEqual(json.loads(result[-1].text), {"note": f"key={PLACEHOLDER}"})

    def test_token_in_an_error_message(self):
        with patch.object(VoogClient, "get", side_effect=RuntimeError(f"bad {SITE_TOKEN}")):
            result = self._call("voog_admin_api_read", path="/people")
        self.assertTrue(result.isError)
        self.assertNotIn(SITE_TOKEN, result.content[0].text)
        self.assertIn(PLACEHOLDER, result.content[0].text)

    def test_exception_raised_by_a_tool(self):
        with (
            patch.object(raw_tools, "call_tool", side_effect=ValueError(f"bad {SITE_TOKEN}")),
            self.assertLogs("voog", level="ERROR") as logs,
            self.assertRaises(RuntimeError) as caught,
        ):
            self._call("voog_admin_api_read", path="/people")
        self.assertEqual(str(caught.exception), f"ValueError: bad {PLACEHOLDER}")
        self.assertNotIn(SITE_TOKEN, "".join(logs.output))

    def test_harmless_exception_is_passed_on_unchanged(self):
        with (
            patch.object(raw_tools, "call_tool", side_effect=ValueError("bad path")),
            self.assertLogs("voog", level="ERROR"),
            self.assertRaisesRegex(ValueError, "bad path"),
        ):
            self._call("voog_admin_api_read", path="/people")

    def test_exception_raised_by_a_resource(self):
        for text, expected in ((f"bad {SITE_TOKEN}", RuntimeError), ("bad", OSError)):
            with (
                self.subTest(text=text),
                patch.object(VoogClient, "get", side_effect=OSError(text)),
                self.assertRaises(expected) as caught,
            ):
                asyncio.run(self.handlers["read_resource"]("voog://test/articles/5"))
            self.assertNotIn(SITE_TOKEN, str(caught.exception))

    def test_ad_hoc_token_of_list_my_sites(self):
        other = "f" * 32
        with (
            patch.dict("os.environ", {"OTHER_TOKEN": other + "\n"}),
            patch.object(VoogClient, "get", side_effect=RuntimeError(f"bad {other}")),
        ):
            result = asyncio.run(
                self.handlers["call_tool"]("voog_list_my_sites", {"token_env": "OTHER_TOKEN"})
            )
        self.assertTrue(result.isError)
        self.assertNotIn(other, result.content[0].text)

    def test_second_site_of_a_cross_site_tool(self):
        other = "e" * 32

        def clone(name, arguments, client, factory):
            factory._cache["target"] = MagicMock(api_token=other)
            return success_response({"note": f"{SITE_TOKEN} {other}"})

        with patch.object(clone_tools, "call_tool", side_effect=clone):
            result = self._call("site_clone", target_site="target", state_dir="/tmp/x")
        self.assertEqual(json.loads(result[0].text), {"note": f"{PLACEHOLDER} {PLACEHOLDER}"})

    def test_text_resource(self):
        with patch.object(VoogClient, "get", return_value={"id": 5, "body": f"<p>{SITE_TOKEN}"}):
            result = asyncio.run(self.handlers["read_resource"]("voog://test/articles/5"))
        self.assertEqual(result[0].content, f"<p>{PLACEHOLDER}")

    def test_writing_a_redacted_object_back_is_refused(self):
        body = redact_secrets(PROVIDER_CONFIGS)[0]
        with patch.object(VoogClient, "put") as put:
            result = self._call(
                "voog_ecommerce_api_call",
                method="PUT",
                path="/delivery_provider_configs/7",
                body=body,
            )
        put.assert_not_called()
        self.assertTrue(result.isError)
        message = json.loads(result.content[0].text)["error"]
        self.assertIn("Nothing was sent", message)
        # Dropping the field from a whole-object PUT would delete the secret.
        self.assertIn("Do not just drop the field", message)

    def test_write_with_a_real_secret_still_goes_through(self):
        with patch.object(VoogClient, "put", return_value=PROVIDER_CONFIGS[0]) as put:
            result = self._call(
                "voog_ecommerce_api_call",
                method="PUT",
                path="/delivery_provider_configs/7",
                body=PROVIDER_CONFIGS[0],
            )
        self.assertEqual(put.call_args.args[1], PROVIDER_CONFIGS[0])
        self.assertNotIn("hunter2-hunter2", result[-1].text)


if __name__ == "__main__":
    unittest.main()

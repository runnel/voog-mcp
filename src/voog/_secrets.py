"""Keep credentials out of what the MCP server hands to the model.

Voog returns some credentials in plain read responses: ``GET /people``
carries the token owner's own ``api_token``, and
``GET /ecommerce/v1/delivery_provider_configs`` carries the shipping
provider's ``config.password``. A tool result lands in the LLM context and
in the MCP host's transcript, so passing those bodies through verbatim turns
an ordinary read into a leak of a full-admin token.

Two layers, both applied at the output boundary rather than in
``VoogClient`` so internal GET-then-PUT flows keep working on real values:

  - :func:`redact_secrets` — by FIELD NAME, on structured data, inside
    ``success_response`` / ``error_response`` / ``json_response``.
  - :func:`scrub_text` — by VALUE, on the finished text, in the server
    dispatch (:func:`scrub_contents`, :func:`scrub_exception`). Catches the
    token in use wherever it turns up (an error string, an unexpected field,
    a page body).

Redaction creates a write hazard of its own: a caller that reads an object
and PUTs it back whole would store the placeholder over the real secret.
:func:`contains_placeholder` lets the dispatcher refuse such a call.
"""

from collections.abc import Iterable
from typing import Any

PLACEHOLDER = "[redacted by voog-mcp]"

# Compared against the field name lowercased with separators removed, as a
# suffix — so ``api_token``, ``apiToken`` and ``omniva_password`` all match.
# ``token`` counts only as the whole name, so ``page_token`` stays readable.
# Over-redaction is the safe direction; the operator can still read the value
# in the Voog admin UI.
_SECRET_NAME_SUFFIXES = (
    "apitoken",
    "accesstoken",
    "refreshtoken",
    "authtoken",
    "apikey",
    "secretkey",
    "privatekey",
    "secret",
    "password",
)

# A shorter "token" is a placeholder or a test value; replacing it by value
# would mangle ordinary text.
_MIN_SCRUB_LENGTH = 12


def is_secret_name(name: object) -> bool:
    """True when a field called *name* holds a credential."""
    if not isinstance(name, str):
        return False
    normalised = "".join(ch for ch in name.lower() if ch.isalnum())
    return normalised == "token" or normalised.endswith(_SECRET_NAME_SUFFIXES)


def redact_secrets(value: Any) -> Any:
    """Return a copy of *value* with credential fields replaced.

    Empty values and booleans stay as they are: "no password set" is useful
    and reveals nothing. The input is never mutated.
    """
    if isinstance(value, dict):
        return {
            k: PLACEHOLDER
            if is_secret_name(k) and v and not isinstance(v, bool)
            else redact_secrets(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_secrets(v) for v in value]
    return value


def scrub_text(text: str, secrets: Iterable[str]) -> str:
    """Replace every occurrence of each known secret in *text*."""
    for secret in secrets:
        # An untrimmed token shows up escaped in an error's repr, so only the
        # part between the whitespace can be matched.
        secret = secret.strip()
        if len(secret) >= _MIN_SCRUB_LENGTH:
            text = text.replace(secret, PLACEHOLDER)
    return text


def scrub_contents(result: Any, secrets: Iterable[str]) -> Any:
    """Apply :func:`scrub_text` in place to a tool result or resource contents.

    Accepts a ``CallToolResult`` or a list of content blocks. Blocks without
    text pass through untouched.
    """
    secrets = list(secrets)
    for block in getattr(result, "content", result):
        for attr in ("text", "content"):
            text = getattr(block, attr, None)
            if isinstance(text, str):
                setattr(block, attr, scrub_text(text, secrets))
    return result


def scrub_exception(exc: Exception, secrets: Iterable[str]) -> Exception:
    """Return *exc*, or a stand-in when its message holds a secret.

    The MCP SDK sends ``str(exc)`` to the client, and httpx quotes the whole
    header value when it rejects one ("Illegal header value b'...'").
    """
    text = str(exc)
    clean = scrub_text(text, secrets)
    return exc if clean == text else RuntimeError(f"{type(exc).__name__}: {clean}")


def contains_placeholder(value: Any) -> bool:
    """True when the redaction placeholder appears anywhere inside *value*."""
    if isinstance(value, str):
        return PLACEHOLDER in value
    if isinstance(value, dict):
        return any(contains_placeholder(k) or contains_placeholder(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_placeholder(v) for v in value)
    return False

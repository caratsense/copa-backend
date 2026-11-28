"""
The WhatsApp bot must not die again because a model was retired.

WHAT HAPPENED
-------------
The parser called "llama-3.1-8b-instant" as a literal in the source. Groq
retired it. From that moment every call returned an error, _groq_parse raised,
and the bot fell back to exact-keyword matching — so "order" worked and "mujhe
cake order karna hai" did not. Nothing said anything was wrong, because a
failed parse looks exactly like a message the parser did not understand.

It stayed broken for months, and could not be fixed without a deploy.

WHAT THESE PIN
--------------
The model names come from settings, so the next retirement is an environment
variable. A test cannot ask whether a model still exists — that needs Groq,
and a unit test that calls Groq fails when the office wifi does — but it can
refuse the hardcoded literal that made the question unanswerable.

And the reply is requested as JSON rather than hoped to be JSON. The content
goes straight into json.loads, so a model that reasons out loud first breaks
the bot exactly as a retired one does.
"""

import inspect
import re

import pytest

from app.config import get_settings
from app.services import gemini_parser


SOURCE = inspect.getsource(gemini_parser)

# Any provider's model id, roughly: a vendor prefix or a family name with a
# version. Loose on purpose — this is looking for a literal that should have
# been a setting, not validating anybody's naming scheme.
LOOKS_LIKE_A_MODEL = re.compile(
    r'"(?:(?:openai|meta|google|mistral|qwen|deepseek|anthropic)/[\w.\-]+'
    r'|(?:llama|gemma|mixtral|whisper|gpt|claude|gemini)[\w.\-]*[\d][\w.\-]*)"',
    re.IGNORECASE,
)


def test_no_model_name_is_hardcoded_in_the_parser():
    """
    The one that would have caught this.

    A model id written into the source is a thing that cannot be changed when
    the provider retires it, and providers retire models on their own
    schedule without warning anybody.
    """
    found = sorted(set(LOOKS_LIKE_A_MODEL.findall(SOURCE)))
    assert not found, (
        f"model id(s) hardcoded in gemini_parser.py: {found}. "
        "Put them in settings so a retirement is an env var, not a deploy."
    )


def test_the_models_come_from_settings():
    s = get_settings()
    assert s.GROQ_CHAT_MODEL, "a chat model must be configured"
    assert s.GROQ_TRANSCRIBE_MODEL, "a transcription model must be configured"
    assert "settings.GROQ_CHAT_MODEL" in SOURCE
    assert "settings.GROQ_TRANSCRIBE_MODEL" in SOURCE


def test_the_retired_model_is_not_the_default():
    """
    Groq removed llama-3.1-8b-instant. Confirmed gone from the live account's
    model list on 2026-11-28; whisper-large-v3 was still there.
    """
    assert get_settings().GROQ_CHAT_MODEL != "llama-3.1-8b-instant"


def test_json_is_asked_for_rather_than_hoped_for():
    """
    The reply goes straight into json.loads. gpt-oss models will happily
    explain their reasoning before the object if not told otherwise, and that
    breaks the bot exactly as a retired model does — silently, and only for
    the phrasings that needed the parser in the first place.
    """
    assert '"response_format"' in SOURCE and '"json_object"' in SOURCE


def test_a_fenced_reply_still_parses(monkeypatch):
    """
    Belt and braces: JSON mode is requested, and a fenced reply is still
    handled, because the two defences fail in different situations.
    """
    class Reply:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {
                "content": '```json\n{"action":"START_ORDER"}\n```'}}]}

    monkeypatch.setattr(gemini_parser.httpx, "post", lambda *a, **kw: Reply())
    monkeypatch.setattr(gemini_parser.settings, "GROQ_API_KEY", "test-key")

    assert gemini_parser._groq_parse("i want a cake", "customer", {}) == {
        "action": "START_ORDER"
    }


def test_a_plain_reply_parses(monkeypatch):
    class Reply:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {
                "content": '{"action":"CONVERSATIONAL","reply":"Hello!"}'}}]}

    monkeypatch.setattr(gemini_parser.httpx, "post", lambda *a, **kw: Reply())
    monkeypatch.setattr(gemini_parser.settings, "GROQ_API_KEY", "test-key")

    out = gemini_parser._groq_parse("hi", "customer", {})
    assert out["action"] == "CONVERSATIONAL"
    assert out["reply"] == "Hello!"

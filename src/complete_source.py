"""Wire the complete source through Decisions; recognize explicit size rejections."""
import json
import re

COMPLETE_SOURCE = "complete-source-v1"
SOURCE_LIMIT = "來源文字超過 JEV 輸入上限"


_PDF_LAYOUT_MARKER = re.compile(r"(?m)^[ \t]*<!-- block_\d+(?: page:\d+)?(?: flow:[01])? -->[ \t]*\n?")


def complete_text(markdown):
    """Remove converter annotations while preserving all article text."""
    return _PDF_LAYOUT_MARKER.sub("", markdown)


def reference_number(ref_id):
    numbered = re.fullmatch(r"(?:ref_(?:n_)?)?(\d+)", ref_id)
    return int(numbered[1]) if numbered else ref_id


KEY_LIMIT = "OpenRouter 金鑰的額度已用完"


def key_limit_reached(status, payload):
    """OpenRouter answers 403, not 402, when the key's own spending limit is used up.

    Other 403s (moderation, region, model access) concern one request and must not stop the batch.
    """
    error = payload.get("error") if status == 403 and isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return isinstance(message, str) and "key limit exceeded" in message.casefold()


def input_too_long(status, payload):
    if status == 413:
        return True
    if status not in (200, 400, 422):
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return False
    if error.get("code") in {"context_length_exceeded", "max_tokens_exceeded", "input_too_long", "request_too_large", "payload_too_large"}:
        return True
    # Provider-specific text stays out of exported error messages.
    message = json.dumps(error, ensure_ascii=False).casefold()
    return bool(re.search(
        r"\bmax_tokens_exceeded\b|context (?:window|length)|too many (?:input )?tokens|"
        r"(?:input|prompt|payload|request body|state).{0,45}(?:too (?:long|large)|"
        r"exceeds? .{0,30}(?:limit|max)|maximum (?:length|size|tokens))|"
        r"(?:reduce|shorten) .{0,30}(?:input|prompt|tokens)", message))

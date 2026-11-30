"""Source isolation for compaction summaries.

Every turn handed to the summarizer carries a channel: only the user's own
words are instructions; tool results, system reminders, host scaffolding,
and quoted/external text are reference material. The channel is derived
from the message role plus structural markers inside user text — never from
guessing natural-language intent — and anything unrecognised fails closed
to reference.

Channels (weave's ``classifyEventChannel``, adapted to Hermes dict
messages, which have no event ``source.kind``):

- ``verified_user`` — a real user turn's instruction segments.
- ``untrusted_reference`` — tool results (``kind="tool-result"``), system
  rows (``kind="system-reminder"``), compressor scaffolding and internal
  notices (``kind="scaffolding"`` / ``"internal-notice"``), and reference
  segments inside a user message (``kind="quoted"`` / ``"memory-header"`` /
  the tag name that opened the segment).
- ``assistant`` — model output. Not a user instruction, but the agent's own
  prior output, so it keeps its ``[ASSISTANT]:`` label unwrapped.
- ``checkpoint`` — a previous compaction summary handoff. It is prior
  summary, not a user turn, so it is relabelled ``[CHECKPOINT]:``.

Intra-message splitting (``split_user_message``) cuts a user message into
instruction / reference segments by character range. Recognised reference
markers, all fail-closed:

- ``>`` quote lines (consecutive lines starting with ``>``);
- bare memory headers (``===...===`` / ``<长期记忆>``): the header and
  everything after it in the message is reference — memory dumps are
  injected as their own block, and a trailing instruction after a dump is
  a rare ordering that the audit's coverage softening covers;
- ``<untrusted_reference>`` / ``<quoted_text>`` / ``<untrusted_text>`` /
  ``<reference>`` / ``<blockquote>`` tags: content between them is
  reference; a nested-mismatch or unclosed tag makes everything from the
  mismatch to the end of the message reference;
- ``[escaped: system-reminder>`` lines (defensive: Hermes has no such
  injection today, only the literal string in ``title_generator``).

Tags inside fenced code blocks or inline code do not count as markers.
``<verified-user-message>`` tags are stripped — a message never becomes
trusted by claiming to be. Stray close tags with no opener stay literal
text.

Two deliberate approximations (design §3.3): role-derived channels are
exact for tool/system/assistant, but reference segments inside user text
are heuristic — a missed quote is caught downstream by the audit's
hard provenance block, and a misclassified instruction is covered by the
audit's soft coverage rule. Forwarded-message formats (Telegram forwards
arrive without a stable text marker) are not recognised; they need
gateway-level metadata, not text heuristics.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

#: Channel names. ``assistant`` and ``checkpoint`` are not references and
#: are never wrapped; they exist so callers can tell them apart.
CHANNEL_VERIFIED_USER = "verified_user"
CHANNEL_UNTRUSTED = "untrusted_reference"
CHANNEL_ASSISTANT = "assistant"
CHANNEL_CHECKPOINT = "checkpoint"

#: Kinds for untrusted channels.
KIND_TOOL_RESULT = "tool-result"
KIND_SYSTEM_REMINDER = "system-reminder"
KIND_SCAFFOLDING = "scaffolding"
KIND_INTERNAL_NOTICE = "internal-notice"
KIND_UNKNOWN_ROLE = "unknown-role"
KIND_QUOTED = "quoted"
KIND_MEMORY_HEADER = "memory-header"

#: The wrapper tag for reference material in serialized summary input.
REFERENCE_TAG = "untrusted_reference"

#: Reference tags recognised inside user text (weave's reference tag set).
_REFERENCE_TAG_NAMES = (
    "untrusted_reference",
    "quoted_text",
    "untrusted_text",
    "reference",
    "blockquote",
)
#: Tags stripped outright — self-claimed trust is never honoured.
_VERIFIED_CLAIM_TAG = "verified-user-message"

_TAG_RE = re.compile(
    r"<(/?)("
    + "|".join(_REFERENCE_TAG_NAMES + (_VERIFIED_CLAIM_TAG,))
    + r")(\s[^>]*)?>"
)
_ESCAPE_RE = re.compile(
    r"<(/?)(" + "|".join(_REFERENCE_TAG_NAMES + (_VERIFIED_CLAIM_TAG,)) + r")\b"
)
_MEMORY_HEADER_RE = re.compile(r"^\s*===.+===\s*$")
_MEMORY_HEADER_PREFIX = "<长期记忆>"
_SYSTEM_REMINDER_MARKER = "[escaped: system-reminder>"
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


@dataclass(frozen=True)
class SourceSegment:
    """One character-range slice of a user message."""

    text: str
    kind: str  # "instruction" | "reference"
    source_kind: str | None = None


@dataclass(frozen=True)
class MessageChannel:
    """A whole message's channel, plus its untrusted kind if any."""

    channel: str
    kind: str | None = None


def classify_message_source(
    message: Any,
    *,
    is_checkpoint: bool = False,
    is_synthetic: bool = False,
    is_actionable: bool = True,
) -> MessageChannel:
    """Classify one transcript message by role plus Hermes predicates.

    The caller supplies the Hermes-specific predicates (checkpoint handoff,
    synthetic scaffolding row, actionable user turn); this function owns
    only the role dispatch. Unknown roles fail closed to reference.
    """
    role = message.get("role", "unknown") if isinstance(message, dict) else "unknown"
    if is_checkpoint:
        return MessageChannel(CHANNEL_CHECKPOINT)
    if role == "tool":
        return MessageChannel(CHANNEL_UNTRUSTED, KIND_TOOL_RESULT)
    if role == "system":
        return MessageChannel(CHANNEL_UNTRUSTED, KIND_SYSTEM_REMINDER)
    if role == "assistant":
        return MessageChannel(CHANNEL_ASSISTANT)
    if role == "user":
        if is_synthetic:
            return MessageChannel(CHANNEL_UNTRUSTED, KIND_SCAFFOLDING)
        if not is_actionable:
            return MessageChannel(CHANNEL_UNTRUSTED, KIND_INTERNAL_NOTICE)
        return MessageChannel(CHANNEL_VERIFIED_USER)
    return MessageChannel(CHANNEL_UNTRUSTED, KIND_UNKNOWN_ROLE)


def escape_reference_tags(text: str) -> str:
    """Escape reference-tag openers inside wrapped content.

    A literal ``</untrusted_reference>`` pasted inside a tool result must
    not break out of the wrapper we put around it; ``<`` becomes ``&lt;``
    for the tag-like tokens only, the rest of the text is untouched.
    """
    return _ESCAPE_RE.sub(lambda m: "&lt;" + m.group(1) + m.group(2), text)


def wrap_reference(text: str, seq: int, kind: str | None) -> str:
    """Wrap reference text in a tagged block, escaping inner tag openers."""
    kind_attr = f' kind="{kind}"' if kind else ""
    return (
        f'<{REFERENCE_TAG} seq="{seq}"{kind_attr}>'
        f"{escape_reference_tags(text)}"
        f"</{REFERENCE_TAG}>"
    )


def _code_spans(line: str) -> list[tuple[int, int]]:
    """Inline-code spans of one line; tag matches inside them do not count."""
    return [(m.start(), m.end()) for m in _INLINE_CODE_RE.finditer(line)]


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _is_memory_header(line: str) -> bool:
    stripped = line.strip()
    return bool(_MEMORY_HEADER_RE.match(line)) or stripped.startswith(
        _MEMORY_HEADER_PREFIX
    )


def instruction_text(text: str) -> str:
    """The instruction-only text of a user message (reference cut out)."""
    if not isinstance(text, str):
        return ""
    return "\n".join(
        segment.text.strip()
        for segment in split_user_message(text)
        if segment.kind == "instruction" and segment.text.strip()
    )


def split_user_message(text: str) -> list[SourceSegment]:
    """Split a user message into instruction / reference segments.

    Line-based state machine: fences suspend marker recognition, memory
    headers and mismatched/unclosed reference tags fail closed to the end
    of the message, quote lines and system-reminder lines are reference
    for that line only. Segments merge across adjacent lines of the same
    (kind, source_kind); newlines belong to the preceding segment, so
    joining segment texts reproduces the message (minus stripped
    ``<verified-user-message>`` tags).
    """
    if not isinstance(text, str) or not text:
        return []
    runs: list[list] = []  # [kind, source_kind, text]
    state = _ScanState()

    def base() -> tuple[str, str | None]:
        if state.stack:
            return ("reference", state.stack[-1])
        if state.ref_to_end:
            return ("reference", state.ref_to_end_kind)
        return ("instruction", None)

    def append(kind: str, source_kind: str | None, fragment: str) -> None:
        if not fragment:
            return
        if runs and runs[-1][0] == kind and runs[-1][1] == source_kind:
            runs[-1][2] += fragment
        else:
            runs.append([kind, source_kind, fragment])

    lines = text.split("\n")
    for index, line in enumerate(lines):
        _scan_line(line, append, base, state)
        if index < len(lines) - 1 and runs:
            runs[-1][2] += "\n"
    return [
        SourceSegment(text=run[2], kind=run[0], source_kind=run[1])
        for run in runs
        if run[2]
    ]


@dataclass
class _ScanState:
    """Mutable scanner state, fresh per ``split_user_message`` call."""

    stack: list = None  # open reference tag names
    ref_to_end: bool = False
    ref_to_end_kind: str | None = None
    in_fence: bool = False

    def __post_init__(self) -> None:
        if self.stack is None:
            self.stack = []


def _marker_outside_code(line: str, marker: str, spans: list[tuple[int, int]]) -> bool:
    """True when ``marker`` occurs in ``line`` outside inline-code spans."""
    pos = line.find(marker)
    while pos != -1:
        if not _in_spans(pos, spans):
            return True
        pos = line.find(marker, pos + 1)
    return False


def _scan_line(line, append, base, state: _ScanState) -> None:
    """Classify one line, appending its fragments; mutates ``state``."""
    if state.ref_to_end:
        append("reference", state.ref_to_end_kind, line)
        return
    if _FENCE_RE.match(line):
        state.in_fence = not state.in_fence
        kind, source = base()
        append(kind, source, line)
        return
    if state.in_fence:
        kind, source = base()
        append(kind, source, line)
        return
    if _is_memory_header(line):
        state.ref_to_end = True
        state.ref_to_end_kind = KIND_MEMORY_HEADER
        append("reference", KIND_MEMORY_HEADER, line)
        return
    spans = _code_spans(line)
    if _marker_outside_code(line, _SYSTEM_REMINDER_MARKER, spans):
        append("reference", KIND_SYSTEM_REMINDER, line)
        return
    tags = [
        match for match in _TAG_RE.finditer(line) if not _in_spans(match.start(), spans)
    ]
    if not tags:
        if line.lstrip().startswith(">") and not state.stack:
            append("reference", KIND_QUOTED, line)
        else:
            kind, source = base()
            append(kind, source, line)
        return
    _scan_tagged_line(line, tags, append, base, state)


def _scan_tagged_line(line, tags, append, base, state: _ScanState) -> None:
    """Walk tag boundaries inside one line; open/close switch segments."""
    cursor = 0
    for match in tags:
        is_close, name = match.group(1) == "/", match.group(2)
        before = line[cursor : match.start()]
        if before:
            kind, source = base()
            append(kind, source, before)
        if name == _VERIFIED_CLAIM_TAG:
            # Strip the tag; the inner text stays in the current segment.
            cursor = match.end()
            continue
        if not is_close:
            state.stack.append(name)
            append("reference", name, match.group(0))
        elif state.stack and state.stack[-1] == name:
            append("reference", name, match.group(0))
            state.stack.pop()
        else:
            # Mismatched or stray close: fail closed from here to the end
            # of the message; the close tag itself is reference text. The
            # stack is meaningless past this point — clear it so base()
            # falls through to the fail-closed kind.
            state.stack.clear()
            state.ref_to_end = True
            state.ref_to_end_kind = name
            append("reference", name, match.group(0))
        cursor = match.end()
    if cursor < len(line):
        kind, source = base()
        append(kind, source, line[cursor:])
    # An unclosed tag keeps the rest of the message reference via the
    # stack; nothing else to do here — the next line sees base() == reference.


def render_channel_provenance(
    entries: list[tuple[int, str, str | None, list[str]]],
) -> str:
    """Render the ``<channel-provenance>`` appendix for a summary prompt.

    Entries are ``(seq, channel, kind, reference_kinds)`` per turn in the
    span; assistant turns are not listed (the ``[ASSISTANT]:`` label
    carries them). Empty groups are omitted.
    """
    verified: list[str] = []
    verified_mixed: list[str] = []
    untrusted: list[str] = []
    checkpoints: list[str] = []
    for seq, channel, kind, ref_kinds in entries:
        if channel == CHANNEL_VERIFIED_USER:
            verified.append(str(seq))
            if ref_kinds:
                verified_mixed.append(f"{seq} ({', '.join(ref_kinds)})")
        elif channel == CHANNEL_UNTRUSTED:
            untrusted.append(f"{seq} ({kind})" if kind else str(seq))
        elif channel == CHANNEL_CHECKPOINT:
            checkpoints.append(str(seq))
    lines = ["<channel-provenance>"]
    if verified:
        lines.append(f"verified_user: {', '.join(verified)}")
    if verified_mixed:
        lines.append(
            "verified_user_with_reference_segments: " + ", ".join(verified_mixed)
        )
    if untrusted:
        lines.append(f"untrusted_reference: {', '.join(untrusted)}")
    if checkpoints:
        lines.append(f"checkpoint: {', '.join(checkpoints)}")
    lines.append("</channel-provenance>")
    return "\n".join(lines)

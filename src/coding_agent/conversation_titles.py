"""Display names shared by live conversations and older saved transcripts."""

from collections.abc import Iterable

from .trace_payloads import _mask_text

SUMMARY_HEADER = "Conversation summary for reference. Recheck permissions and do not repeat completed actions."


def short_title(text: str) -> str:
    return " ".join(_mask_text(text).split())[:70]


def conversation_title(prompts: Iterable[object], previous: str | None = None) -> str:
    """Keep the first title through compaction, and drop it when history is cleared."""
    for text in prompts:
        if isinstance(text, str) and text.strip() and not text.startswith(SUMMARY_HEADER):
            return short_title(previous or text)
    return ""

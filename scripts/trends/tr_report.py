"""The one Telegram message a Trends pipeline run sends (HTML parse mode)."""
from dataclasses import dataclass, field

from notify import escape

LIMIT = 4096
NO_STORY = "No new qualifying story this run."


@dataclass
class Report:
    dry: bool
    published: list[tuple[str, str, list[tuple[str, str]]]] = field(default_factory=list)  # title, url, sources
    skipped: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    providers_failed: list[str] = field(default_factory=list)
    fatal: str = ""

    def publish(self, title: str, url: str, sources: list[tuple[str, str]]) -> None:
        self.published.append((title, url, sources))

    def skip(self, what: str, reason: str) -> None:
        self.skipped.append((what, reason))

    def fail(self, what: str, reason: str) -> None:
        self.failed.append((what, reason))

    def render(self) -> str:
        head = ("<b>DRY RUN</b> " if self.dry else "") + "<b>Trends pipeline</b>"
        lines = [head]
        if self.fatal:
            lines.append(f"<b>Run failed:</b> {escape(self.fatal)}")
        verb = "Would publish" if self.dry else "Published"
        for title, url, sources in self.published:
            lines.append(f"{verb}: <b>{escape(title)}</b>")
            lines.append(escape(url))  # plain text: Telegram links it, and no quote can break an href
            for outlet, src in sources:
                lines.append(f"  {escape(outlet)}: {escape(src)}")
        for what, reason in self.skipped:
            lines.append(f"Skipped: {escape(what)} ({escape(reason)})")
        for what, reason in self.failed:
            lines.append(f"<b>Failed:</b> {escape(what)} ({escape(reason)})")
        if self.providers_failed:
            lines.append("News providers failed: " + escape(", ".join(self.providers_failed)))
        if not self.published and not self.fatal:
            lines.append(NO_STORY)
        return _cap(lines)


def _cap(lines: list[str]) -> str:
    """Join whole lines up to Telegram's limit, so no tag is ever cut in half."""
    more = "… (truncated)"
    out, size = [], 0
    for i, line in enumerate(lines):
        add = len(line) + (1 if out else 0)
        if size + add > LIMIT - len(more) - 1 and i < len(lines) - 1 or size + add > LIMIT:
            out.append(more)
            break
        out.append(line)
        size += add
    return "\n".join(out)

"""
Error reports for resources that fail validation.

A report shows what failed and where: a header (resource type, id, row), the
numbered issues with plain-language messages and hints, then the whole
resource as pretty-printed JSON with the lines each issue points at marked
(`▶`, a highlight, and `◀ 1` labels). Markers and numbers carry the meaning,
so the report still reads without colour (CI logs, `| less`).

Use `FailureReporter` to report every failure of a run: the first few per
resource type in full, the rest one line each, then a summary.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from typing import Any

from rich.console import Console, Group
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from .exceptions import FhirValidationError, PayloadDecodeError
from .issues import Issue, Path, fhirpath, short_json

SEVERITY_STYLE = {
    "fatal": "bold red",
    "error": "bold red",
    "warning": "bold yellow",
    "information": "bold blue",
}
LINE_HIGHLIGHT = {
    "fatal": "on #4b1010",
    "error": "on #4b1010",
    "warning": "on #3d3510",
    "information": "on #102a4b",
}
# Containers longer than this get only their first line highlighted.
MAX_HIGHLIGHT_LINES = 12


def json_lines(
    value: Any, indent: int = 2
) -> tuple[list[str], dict[Path, tuple[int, int]]]:
    """Pretty-print JSON (same layout as json.dumps(indent=2)) and record the
    (first, last) line of every value, keyed by its path."""
    lines: list[str] = []
    spans: dict[Path, tuple[int, int]] = {}

    def emit(v, path: Path, prefix: str, depth: int, trailing: str):
        pad = " " * (indent * depth)
        start = len(lines)
        if isinstance(v, dict) and v:
            lines.append(f"{pad}{prefix}{{")
            items = list(v.items())
            for i, (k, child) in enumerate(items):
                key = json.dumps(k, ensure_ascii=False) + ": "
                emit(
                    child,
                    path + (k,),
                    key,
                    depth + 1,
                    "," if i < len(items) - 1 else "",
                )
            lines.append(f"{pad}}}{trailing}")
        elif isinstance(v, list) and v:
            lines.append(f"{pad}{prefix}[")
            for i, child in enumerate(v):
                emit(child, path + (i,), "", depth + 1, "," if i < len(v) - 1 else "")
            lines.append(f"{pad}]{trailing}")
        else:
            lines.append(
                f"{pad}{prefix}{json.dumps(v, ensure_ascii=False, default=str)}{trailing}"
            )
        spans[path] = (start, len(lines) - 1)

    emit(value, (), "", 0, "")
    return lines, spans


def locate(
    path: Path, spans: dict[Path, tuple[int, int]]
) -> tuple[Path, tuple[int, int]]:
    """The deepest part of `path` present in the JSON, and its lines."""
    for n in range(len(path), -1, -1):
        prefix = tuple(path[:n])
        if prefix in spans:
            return prefix, spans[prefix]
    return (), spans[()]


def _issue_lines(issue: Issue, spans) -> tuple[int, list[int]]:
    """(line to label, lines to highlight) for one issue."""
    found, (first, last) = locate(issue.path, spans)
    if found != tuple(issue.path) or not issue.exact:
        return first, [first]  # not in the resource: point at its parent
    if found == ():
        return first, [first]  # the resource as a whole
    if last - first + 1 > MAX_HIGHLIGHT_LINES:
        return first, [first]
    return first, list(range(first, last + 1))


def render_resource(payload: Any, issues: list[Issue]) -> Text:
    lines, spans = json_lines(payload)
    highlighted = Syntax("", "json", theme="ansi_dark").highlight("\n".join(lines))
    code_lines = highlighted.split("\n", allow_blank=True)[: len(lines)]

    labels: dict[int, list[int]] = defaultdict(list)
    marked: dict[int, str] = {}
    rank = {"information": 0, "warning": 1, "error": 2, "fatal": 3}
    for n, issue in enumerate(issues, 1):
        label_line, hl_lines = _issue_lines(issue, spans)
        labels[label_line].append(n)
        for ln in hl_lines:
            prev = marked.get(ln)
            if prev is None or rank.get(issue.severity, 2) > rank.get(prev, 2):
                marked[ln] = issue.severity

    width = len(str(len(lines)))
    out = Text()
    for i, code in enumerate(code_lines):
        sev = marked.get(i)
        style = SEVERITY_STYLE.get(sev, "bold red") if sev else "dim"
        row = Text()
        row.append("▶ " if sev else "  ", style=style)
        row.append(f"{i + 1:>{width}} │ ", style=style)
        if sev:
            code = code.copy()
            code.stylize(LINE_HIGHLIGHT.get(sev, LINE_HIGHLIGHT["error"]))
        row.append_text(code)
        if i in labels:
            row.append("  ◀ " + ", ".join(str(n) for n in labels[i]), style=style)
        out.append_text(row)
        out.append("\n")
    out.rstrip()
    return out


def render_issues(
    resource_type: str, issues: list[Issue], show_values: bool = False
) -> Table:
    """Numbered issues; a grid so wrapped lines keep their indent."""
    grid = Table.grid(padding=(0, 1))
    grid.add_column(justify="right", no_wrap=True)
    grid.add_column()
    for n, issue in enumerate(issues, 1):
        style = SEVERITY_STYLE.get(issue.severity, "bold red")
        head = Text(fhirpath(resource_type, issue.path), style="bold")
        if issue.expected:
            head.append(f"  {issue.expected}", style="cyan")
        if issue.severity not in ("error", "fatal"):
            head.append(f"  ({issue.severity})", style=style)
        body = Text(issue.message)
        if show_values and issue.has_value:
            body.append("\nvalue: ", style="dim")
            body.append(short_json(issue.value), style="magenta")
        if issue.hint:
            body.append("\nhint: ", style="green")
            body.append(issue.hint)
        grid.add_row(Text(str(n), style=style), head)
        grid.add_row("", body)
    return grid


def _title(err: FhirValidationError) -> Text:
    title = Text()
    title.append(err.resource_type or "Resource", style="bold")
    rid = err.resource_id
    if rid:
        title.append(f" {rid}", style="bold cyan")
    n = len(err.issues)
    if n:
        title.append(f" · {n} issue{'s' if n != 1 else ''}")
    if err.source:
        title.append(f" · {err.source}", style="dim")
    return title


def render_failure(err: FhirValidationError) -> Group:
    """The full report for one failed resource.

    No box around it: a border would crop long lines (URLs, hints); this way
    they wrap, or stay whole when the output is piped to a file.
    """
    title = _title(err)
    if err.row_id not in (None, err.resource_id):
        title.append(f" · row {err.row_id}", style="dim")
    parts: list[Any] = [Rule(title, align="left", style="red")]
    if err.issues:
        parts.append(render_issues(err.resource_type, err.issues))
    else:
        parts.append(Text(str(err)))
    if err.dropped_keys:
        parts.append(
            Text(
                "note: empty strings were dropped before validation: "
                + ", ".join(err.dropped_keys),
                style="yellow",
            )
        )
    if err.resource is not None:
        parts.append(Text(""))
        parts.append(render_resource(err.resource, err.issues))
    parts.append(Text(""))
    return Group(*parts)


def render_compact(err: FhirValidationError) -> Text:
    """One failure in a line or two: for when the full report was already shown."""
    out = Text("✗ ", style="bold red")
    out.append_text(_title(err))
    for issue in err.issues:
        out.append("\n    ")
        out.append(fhirpath(err.resource_type, issue.path), style="bold")
        out.append(f": {issue.message}")
        if issue.has_value and issue.path:
            out.append(f" (value {short_json(issue.value, 60)})", style="dim")
    if not err.issues:
        out.append(f"\n    {err}")
    return out


def render_decode_error(err: PayloadDecodeError) -> Group:
    return Group(
        Rule(
            Text(f"Row {err.row_id} of {err.table} is not valid JSON", style="bold"),
            align="left",
            style="red",
        ),
        Text(str(err.cause), style="bold"),
        Text(str(err.raw)[:2000]),
        Text(""),
    )


def default_console() -> Console:
    # stderr, like the log; soft_wrap keeps long JSON lines intact when piped
    return Console(stderr=True, soft_wrap=True)


class FailureReporter:
    """Collects a run's validation failures and prints them as they come.

    The first `full_reports` failures of each resource type get the full
    report (issues plus the whole resource); later ones a compact line, since
    they usually repeat the same mistake. `full_reports=None` shows all in full.
    """

    def __init__(self, console: Console | None = None, full_reports: int | None = 5):
        self.console = console or default_console()
        self.full_reports = full_reports
        self.failures: Counter[str] = Counter()
        self.issue_counts: Counter[tuple[str, str]] = Counter()
        self.compact: Counter[str] = Counter()

    def __call__(self, err: FhirValidationError) -> None:
        rt = err.resource_type or "Unknown"
        self.failures[rt] += 1
        for issue in err.issues or [Issue(path=(), message=str(err))]:
            # group the same mistake across resources: purpose[2] -> purpose[*]
            where = fhirpath(rt, issue.path)
            where = re.sub(r"\[\d+\]", "[*]", where)
            self.issue_counts[(rt, f"{where}: {issue.message}")] += 1
        if self.full_reports is None or self.failures[rt] <= self.full_reports:
            self.console.print(render_failure(err))
        else:
            self.compact[rt] += 1
            self.console.print(render_compact(err))

    @property
    def total(self) -> int:
        return sum(self.failures.values())

    def print_summary(self) -> None:
        if not self.total:
            return
        table = Table(
            title=f"{self.total} invalid resource(s)",
            title_style="bold red",
            show_lines=False,
        )
        table.add_column("Resource")
        table.add_column("Issue")
        table.add_column("Count", justify="right")
        for (rt, what), count in sorted(
            self.issue_counts.items(), key=lambda kv: (kv[0][0], -kv[1], kv[0][1])
        ):
            table.add_row(rt, what, str(count))
        self.console.print(table)
        if any(self.compact.values()):
            self.console.print(
                (
                    f"Only the first {self.full_reports} failure(s) per resource type "
                    "are shown in full"
                    if self.full_reports
                    else "Failures are shown one line each"
                )
                + "; see one in full with --id <id>, or all with --full-reports all.",
                style="dim",
            )

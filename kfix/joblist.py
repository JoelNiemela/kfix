"""The job list: a light replacement for DataTable.

DataTable keys every render cache on a global update counter, so changing a single cell re-renders
every row through Rich (~10 ms a row). With dozens of jobs whose spinner, clock and status change
every second, that froze the UI for half a second at a time. Here each row's line is cached on its
own content, and only rows whose content changed are repainted.
"""
from __future__ import annotations

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.geometry import Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip

Cells = tuple  # (problem, issue, stage, time): each a str or a rich Text


def _text(value) -> Text:
    return value.copy() if isinstance(value, Text) else Text(str(value))


def _styled_runs(t: Text):
    """(text, style) runs of a Text, with its spans resolved (no Console needed)."""
    plain = t.plain
    if not t.spans:
        yield plain, _style(t.style)
        return
    cuts = sorted({0, len(plain), *(s.start for s in t.spans), *(s.end for s in t.spans)})
    for a, b in zip(cuts, cuts[1:]):
        if a >= b or a >= len(plain):
            continue
        style = _style(t.style)
        for span in t.spans:
            if span.start <= a and b <= span.end:
                style = style + _style(span.style)
        yield plain[a:b], style


def _style(style) -> Style:
    if isinstance(style, Style):
        return style
    return Style.parse(style) if style else Style()


def _sig(cells: Cells) -> tuple:
    return tuple((c.plain, str(c.style), tuple(map(str, c.spans))) if isinstance(c, Text) else (str(c),)
                 for c in cells)


class JobList(ScrollView, can_focus=True):
    """Rows of (problem, issue, stage, time) with a row cursor and a sticky header."""

    HEADER = ('problem', '#', 'stage', 'time')
    TIME_WIDTH = 5

    BINDINGS = [
        Binding('up', 'cursor(-1)', show=False),
        Binding('down', 'cursor(1)', show=False),
        Binding('pageup', 'page(-1)', show=False),
        Binding('pagedown', 'page(1)', show=False),
        Binding('home', 'jump(0)', show=False),
        Binding('end', 'jump(-1)', show=False),
    ]
    COMPONENT_CLASSES = {'joblist--header', 'joblist--cursor', 'joblist--odd'}
    DEFAULT_CSS = """
    JobList { background: $surface; overflow-x: hidden; }
    JobList > .joblist--header { text-style: bold; background: $panel; }
    JobList > .joblist--odd { background: $surface-lighten-1; }
    JobList > .joblist--cursor { background: $block-cursor-blurred-background; }
    JobList:focus > .joblist--cursor { background: $block-cursor-background; color: $block-cursor-foreground; }
    """

    class Highlighted(Message):
        def __init__(self, job_list: JobList, key: str):
            super().__init__()
            self.job_list = job_list
            self.key = key

        @property
        def control(self) -> JobList:
            return self.job_list

    def __init__(self, *, id: str | None = None):
        super().__init__(id=id)
        self._keys: list[str] = []
        self._cells: dict[str, Cells] = {}
        self._sigs: dict[str, tuple] = {}
        self._widths: tuple[int, int] = (0, 0)  # problem, issue
        self._strips: dict[tuple, Strip] = {}
        self.cursor = 0

    # ---- data ------------------------------------------------------------
    @property
    def keys(self) -> list[str]:
        return list(self._keys)

    @property
    def cursor_key(self) -> str | None:
        return self._keys[self.cursor] if 0 <= self.cursor < len(self._keys) else None

    def set_rows(self, rows: list[tuple[str, Cells]]) -> None:
        """Show these rows, in this order. Only rows whose content changed are repainted."""
        keys = [k for k, _ in rows]
        old_key = self.cursor_key
        widths = (max([len(self.HEADER[0])] + [len(_text(c[0]).plain) for _, c in rows]),
                  max([len(self.HEADER[1])] + [len(_text(c[1]).plain) for _, c in rows]))
        full = keys != self._keys or widths != self._widths
        changed = []
        for i, (key, cells) in enumerate(rows):
            sig = _sig(cells)
            if self._sigs.get(key) != sig:
                self._sigs[key] = sig
                self._cells[key] = cells
                changed.append(i)
        if full:
            self._keys = keys
            self._widths = widths
            for gone in set(self._cells) - set(keys):
                self._cells.pop(gone, None)
                self._sigs.pop(gone, None)
            self._strips.clear()
            self.virtual_size = Size(self.size.width, len(keys) + 1)
            # keep the cursor on the same job if it is still there
            self.cursor = keys.index(old_key) if old_key in keys else min(self.cursor, max(len(keys) - 1, 0))
            self.refresh()
            if self.cursor_key != old_key and self.cursor_key is not None:
                self.post_message(self.Highlighted(self, self.cursor_key))
        else:
            if len(self._strips) > 4 * len(keys) + 64:
                self._strips.clear()
            for i in changed:
                self.refresh_line(i + 1)

    def move_to(self, key: str) -> None:
        if key in self._keys:
            self._set_cursor(self._keys.index(key))

    # ---- cursor ----------------------------------------------------------
    def _set_cursor(self, index: int) -> None:
        if not self._keys:
            return
        index = max(0, min(index, len(self._keys) - 1))
        old = self.cursor
        self.cursor = index
        if old != index:
            self.refresh_line(old + 1)
            self.refresh_line(index + 1)
        self._scroll_to_cursor()
        if old != index:
            self.post_message(self.Highlighted(self, self._keys[index]))

    def _scroll_to_cursor(self) -> None:
        visible = max(self.size.height - 1, 1)  # minus the header
        top = int(self.scroll_offset.y)
        if self.cursor < top:
            self.scroll_to(y=self.cursor, animate=False)
        elif self.cursor >= top + visible:
            self.scroll_to(y=self.cursor - visible + 1, animate=False)

    def action_cursor(self, delta: int) -> None:
        self._set_cursor(self.cursor + delta)

    def action_page(self, direction: int) -> None:
        self._set_cursor(self.cursor + direction * max(self.size.height - 2, 1))

    def action_jump(self, where: int) -> None:
        self._set_cursor(0 if where == 0 else len(self._keys) - 1)

    def _on_click(self, event: events.Click) -> None:
        if event.y >= 1:
            self._set_cursor(int(self.scroll_offset.y) + event.y - 1)

    def on_resize(self, event: events.Resize) -> None:
        self._strips.clear()
        self.virtual_size = Size(event.size.width, len(self._keys) + 1)

    def on_focus(self) -> None:
        self._strips.clear()
        self.refresh()

    def on_blur(self) -> None:
        self._strips.clear()
        self.refresh()

    # ---- rendering -------------------------------------------------------
    @staticmethod
    def _fit(value, width: int, right: bool = False, ellipsis: bool = True) -> list[Segment]:
        """A cell as segments exactly `width` cells wide (cropped with … or padded)."""
        t = _text(value)
        if t.cell_len > width:
            t.truncate(width, overflow='ellipsis' if ellipsis else 'crop')
        pad = Segment(' ' * (width - t.cell_len))
        segs = [Segment(span_text, style) for span_text, style in _styled_runs(t)]
        return ([pad] + segs) if right else (segs + [pad])

    def _strip(self, cells: Cells, base: Style, width: int) -> Strip:
        # Built from segments directly: going through Rich's console renderer cost ~1.5 ms a row.
        wp, wi = self._widths
        tw = self.TIME_WIDTH
        ws = max(width - wp - wi - tw - 4, 1)  # one space of padding left, and between columns
        sp = Segment(' ')
        segs = [sp, *self._fit(cells[0], wp), sp, *self._fit(cells[1], wi, right=True), sp,
                *self._fit(cells[2], ws), sp, *self._fit(cells[3], tw, right=True, ellipsis=False)]
        return Strip(segs).apply_style(base).extend_cell_length(width, base).crop(0, width)

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        if y == 0:
            key = ('#header', width, self.has_focus)
            if key not in self._strips:
                self._strips[key] = self._strip(self.HEADER, self.get_component_rich_style('joblist--header'), width)
            return self._strips[key]
        index = int(self.scroll_offset.y) + y - 1
        if not 0 <= index < len(self._keys):
            return Strip.blank(width, self.rich_style)
        row_key = self._keys[index]
        is_cursor = index == self.cursor
        key = (row_key, self._sigs.get(row_key), is_cursor, index % 2, width, self.has_focus)
        strip = self._strips.get(key)
        if strip is None:
            if is_cursor:
                base = self.get_component_rich_style('joblist--cursor')
            elif index % 2:
                base = self.get_component_rich_style('joblist--odd')
            else:
                base = self.rich_style
            strip = self._strips[key] = self._strip(self._cells[row_key], base, width)
        return strip

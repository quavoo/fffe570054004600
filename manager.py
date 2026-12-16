"""Terminal manager for the recorder's config.json."""

import curses
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STORAGE_DIR = os.path.join(BASE_DIR, "storage-rec")

REFRESH_MS = 1000  # live redraw interval
REC_WINDOW = 20  # a .ts written within this many seconds counts as recording
USERNAME_RE = re.compile(r"[a-z0-9_-]{1,40}")

GREEN, RED, YELLOW, CYAN = 1, 2, 3, 4


# ─── Data ─────────────────────────────────────────────────────────────────────


class Config:
    """config.json, re-read only when it changes on disk."""

    def __init__(self) -> None:
        self.users: list[dict] = []
        self.error = ""
        self._mtime = None

    def reload(self) -> None:
        try:
            mtime = os.stat(CONFIG_PATH).st_mtime_ns
            if mtime == self._mtime:
                return
            with open(CONFIG_PATH, encoding="utf-8") as f:
                self.users = json.load(f)
            self._mtime, self.error = mtime, ""
        except FileNotFoundError:
            self.users, self._mtime, self.error = [], None, ""
        except (OSError, ValueError) as exc:
            self.error = f"config.json unreadable: {exc}"

    def save(self) -> bool:
        # Write then swap, so the recorder never reads a half-written file.
        tmp = CONFIG_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.users, f, indent=2)
            for attempt in range(5):
                try:
                    os.replace(tmp, CONFIG_PATH)
                    break
                except PermissionError:  # Windows: a reader has it open
                    if attempt == 4:
                        raise
                    time.sleep(0.05)
        except OSError as exc:
            self.error = f"Save failed: {exc}"
            self._mtime = None  # drop unsaved changes on next reload
            return False
        self._mtime, self.error = os.stat(CONFIG_PATH).st_mtime_ns, ""
        return True


@dataclass
class Stats:
    count: int = 0
    size: int = 0
    last: float = 0.0
    dir_mtime: int = -1
    newest: str = ""
    older_size: int = 0
    older_last: float = 0.0

    @property
    def recording(self) -> bool:
        return self.count > 0 and time.time() - self.last < REC_WINDOW


@dataclass
class StatsCache:
    """Lists a folder only when it changes; otherwise stats just the newest file."""

    items: dict[str, Stats] = field(default_factory=dict)

    def get(self, un: str) -> Stats:
        s = self.items.setdefault(un, Stats())
        folder = os.path.join(STORAGE_DIR, un)
        try:
            dir_mtime = os.stat(folder).st_mtime_ns
            if dir_mtime != s.dir_mtime:
                self._scan(s, folder)
                s.dir_mtime = dir_mtime
            if s.newest:
                st = os.stat(s.newest)
                s.size = s.older_size + st.st_size
                s.last = max(s.older_last, st.st_mtime)
        except OSError:
            s = self.items[un] = Stats()
        return s

    @staticmethod
    def _scan(s: Stats, folder: str) -> None:
        # Names end in a timestamp, so the last one sorted is the newest.
        paths = sorted(
            os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".ts")
        )
        older = [os.stat(p) for p in paths[:-1]]
        s.count = len(paths)
        s.newest = paths[-1] if paths else ""
        s.older_size = sum(st.st_size for st in older)
        s.older_last = max((st.st_mtime for st in older), default=0.0)
        s.size, s.last = 0, 0.0


# ─── Formatting ───────────────────────────────────────────────────────────────


def human_size(n: float) -> str:
    if not n:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def ago(ts: float) -> str:
    if not ts:
        return "-"
    secs = max(0, int(time.time() - ts))
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    if secs < 86400 * 30:
        return f"{secs // 86400}d ago"
    return f"{datetime.fromtimestamp(ts):%Y-%m-%d}"


# ─── UI ───────────────────────────────────────────────────────────────────────


class App:
    def __init__(self, scr) -> None:
        self.scr = scr
        self.config = Config()
        self.stats = StatsCache()
        self.selected = 0
        self.top = 0
        self.mode = "list"  # list | add | filter | confirm
        self.buffer = ""
        self.filter = ""
        self.pending = ""  # username awaiting delete confirmation
        self.message = ""

    # ── drawing ──

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and 0 <= x < w - 1:
            try:
                self.scr.addstr(y, x, text[: w - 1 - x], attr)
            except curses.error:
                pass

    def visible(self) -> list[dict]:
        return [u for u in self.config.users if self.filter in u["un"].lower()]

    def draw(self, rows: list[dict]) -> None:
        self.scr.erase()  # erase, not clear: no flicker
        h, w = self.scr.getmaxyx()
        if h < 10 or w < 40:
            self.put(0, 0, "Window too small")
            self.scr.refresh()
            return

        stats = {u["un"]: self.stats.get(u["un"]) for u in self.config.users}
        enabled = sum(bool(u.get("start")) for u in self.config.users)
        live = sum(s.recording for s in stats.values())
        total = sum(s.size for s in stats.values())
        try:
            path = STORAGE_DIR if os.path.isdir(STORAGE_DIR) else BASE_DIR
            free = human_size(shutil.disk_usage(path).free)
        except OSError:
            free = "?"

        cyan = curses.color_pair(CYAN) | curses.A_BOLD
        self.put(0, 0, " CB ".ljust(w), cyan | curses.A_REVERSE)
        self.put(
            1,
            1,
            f"{len(self.config.users)} users · {enabled} on · {live} recording"
            f" · {human_size(total)} used · {free} free",
        )

        name_w = max(12, min(30, w - 46))
        cols = (2, 2 + name_w, 14 + name_w, 22 + name_w, 34 + name_w)
        for x, title in zip(cols, ("USERNAME", "STATUS", "FILES", "SIZE", "LAST")):
            self.put(3, x, title, curses.A_DIM | curses.A_BOLD)
        self.put(4, 0, "─" * w, curses.A_DIM)

        page = h - 9
        self.selected = max(0, min(self.selected, len(rows) - 1))
        self.top = min(self.top, self.selected, max(0, len(rows) - page))
        self.top = max(self.top, self.selected - page + 1)

        for y, i in enumerate(range(self.top, min(self.top + page, len(rows))), 5):
            entry = rows[i]
            s = stats[entry["un"]]
            sel = curses.A_REVERSE if i == self.selected else 0

            if s.recording:
                status, color = "● REC", RED
            elif entry.get("start"):
                status, color = "● on", GREEN
            else:
                status, color = "○ off", YELLOW

            if sel:
                self.put(y, 0, " " * w, sel)
            self.put(y, cols[0], entry["un"][: name_w - 1], sel | curses.A_BOLD)
            self.put(y, cols[1], status, sel | curses.color_pair(color))
            self.put(y, cols[2], f"{s.count:>5}", sel)
            self.put(y, cols[3], f"{human_size(s.size):>9}", sel)
            self.put(y, cols[4], ago(s.last), sel)

        if not rows:
            hint = "No match" if self.filter else "No users yet. Press a to add one."
            self.put(6, 2, hint, curses.A_DIM)

        self.put(h - 4, 0, "─" * w, curses.A_DIM)
        yellow = curses.color_pair(YELLOW) | curses.A_BOLD
        if self.mode == "add":
            self.put(h - 3, 1, f"Add username: {self.buffer}_", yellow)
        elif self.mode == "filter":
            self.put(h - 3, 1, f"Filter: {self.buffer}_", yellow)
        elif self.mode == "confirm":
            self.put(h - 3, 1, f"Delete {self.pending}? [y/N]", yellow)
        elif self.config.error:
            self.put(h - 3, 1, self.config.error, curses.color_pair(RED))
        elif self.filter:
            self.put(h - 3, 1, f"Filter: {self.filter}  (Esc clears)", yellow)
        else:
            self.put(h - 3, 1, self.message, curses.color_pair(GREEN))

        self.put(h - 2, 1, "↑↓/jk move   space toggle   a add", curses.A_DIM)
        self.put(h - 1, 1, "d delete   / filter   q quit", curses.A_DIM)
        self.scr.refresh()

    # ── input ──

    def add_user(self, name: str) -> None:
        name = name.strip().lower()
        if not name:
            return
        if not USERNAME_RE.fullmatch(name):
            self.message = "Invalid name (a-z, 0-9, _ and - only)"
            return
        if any(u["un"].lower() == name for u in self.config.users):
            self.message = f"{name} already exists"
            return
        self.config.users.append({"un": name, "start": True})
        if self.config.save():
            self.filter = ""
            self.selected = len(self.config.users) - 1
            self.message = f"{name} added"

    def handle_text(self, key: int) -> None:
        if key in (10, 13, curses.KEY_ENTER):
            if self.mode == "add":
                self.add_user(self.buffer)
            self.mode = "list"
        elif key == 27:
            if self.mode == "filter":
                self.filter = ""
            self.mode = "list"
        else:
            if key in (8, 127, curses.KEY_BACKSPACE):
                self.buffer = self.buffer[:-1]
            elif 32 <= key <= 126:
                self.buffer += chr(key)
            if self.mode == "filter":
                self.filter = self.buffer.lower()
                self.selected = 0

    def handle(self, key: int, rows: list[dict]) -> bool:
        """Return False to quit."""
        if key == curses.KEY_RESIZE:
            if hasattr(curses, "resize_term") and os.name == "nt":
                curses.resize_term(0, 0)
            return True
        if key == -1:  # refresh tick
            return True

        if self.mode in ("add", "filter"):
            self.handle_text(key)
            return True

        if self.mode == "confirm":
            if key in (ord("y"), ord("Y")):
                self.config.users = [
                    u for u in self.config.users if u["un"] != self.pending
                ]
                if self.config.save():
                    self.message = f"{self.pending} removed (recordings kept)"
            self.mode = "list"
            return True

        current = rows[self.selected] if rows else None
        page = max(1, self.scr.getmaxyx()[0] - 9)
        moves = {
            curses.KEY_UP: -1,
            ord("k"): -1,
            curses.KEY_DOWN: 1,
            ord("j"): 1,
            curses.KEY_PPAGE: -page,
            curses.KEY_NPAGE: page,
            curses.KEY_HOME: -len(rows),
            curses.KEY_END: len(rows),
        }

        if key == ord("q"):
            return False
        if key in moves:
            self.selected = max(0, min(self.selected + moves[key], len(rows) - 1))
        elif key == ord("a"):
            self.mode, self.buffer, self.message = "add", "", ""
        elif key == ord("/"):
            self.mode, self.buffer = "filter", self.filter
        elif key == 27:
            self.filter = ""
        elif key in (ord(" "), ord("t")) and current:
            current["start"] = not current.get("start", False)
            if self.config.save():
                state = "on" if current["start"] else "off"
                self.message = f"{current['un']} turned {state}"
        elif key in (ord("d"), curses.KEY_DC) and current:
            self.mode, self.pending = "confirm", current["un"]
        return True

    def run(self) -> None:
        running = True
        while running:
            self.config.reload()
            rows = self.visible()
            self.draw(rows)
            running = self.handle(self.scr.getch(), rows)


def app_ui(stdscr) -> None:
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    if hasattr(curses, "set_escdelay"):
        curses.set_escdelay(25)

    curses.start_color()
    try:
        curses.use_default_colors()
        background = -1
    except curses.error:
        background = curses.COLOR_BLACK
    for pair, color in (
        (GREEN, curses.COLOR_GREEN),
        (RED, curses.COLOR_RED),
        (YELLOW, curses.COLOR_YELLOW),
        (CYAN, curses.COLOR_CYAN),
    ):
        curses.init_pair(pair, color, background)

    stdscr.timeout(REFRESH_MS)
    App(stdscr).run()


def main() -> None:
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(app_ui)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

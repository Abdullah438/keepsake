#!/usr/bin/env python3
"""keepsake ui: browse and manage snapshots. Standard library only.

Everything shown comes from `keepsake list --porcelain` and the snapshot
folders; every action runs the keepsake command itself.
"""
import collections
import curses
import datetime
import locale
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time

KEEPSAKE = os.environ.get("KEEPSAKE_BIN") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "keepsake")
UNIT = "keepsake-backup"
REMOTE_EVERY = 60  # seconds between refreshes; each one lists the bucket once
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
CLEAN = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")
PERCENT = re.compile(r"Transferred:\s+[\d.]+ \S+ / [\d.]+ \S+, (\d+)%")
CLOUD = {"pushed": "✔ uploaded, verified", "unverified": "… upload not verified",
         "held": "! on hold, u to upload", "local": "— only on this machine",
         "cloud": "only in the cloud", "unknown": "? cloud not reachable", "none": ""}
VERB = {"upload": "uploading", "verify": "verifying", "delete": "deleting"}

HELP = """\
↑ ↓  or  j k     move
Enter  or  →     see what takes up space in a backup, and what changed
                 since the one before it

b                back up now
u                upload, or approve one that is on hold
v                verify every file against its checksum
r                restore (you choose what, and can preview first)
d                delete from this machine, the cloud, or both

o                output of the actions you ran
R                refresh now
q                quit; uploads keep going

On hold: the backup grew suddenly, so it was not uploaded.
Open it with Enter to see why, then press u or d.

Press any key to close."""


def clean(text):
    return CLEAN.sub("", text.replace("\t", "    "))


def human(n, sign=False):
    mark = ("+" if n > 0 else "-" if n < 0 else "") if sign else ""
    n = abs(n)
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{mark}{n:.0f}{unit}" if unit in "BKM" or n >= 100 else f"{mark}{n:.1f}{unit}"
        n /= 1024


def ago(when):
    try:
        t = datetime.datetime.fromisoformat(when)
    except ValueError:
        return ""
    s = (datetime.datetime.now(t.tzinfo) - t).total_seconds()
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if s >= size:
            n = int(s // size)
            return f"{n} {name}{'s' if n > 1 else ''} ago"
    return "just now"


def measure(root):
    """{relative path: bytes} for every file and folder; "" is the total."""
    sizes = collections.defaultdict(int)
    for base, _, files in os.walk(root):
        rel = os.path.relpath(base, root)
        parts = [] if rel == "." else rel.split(os.sep)
        for name in files:
            try:
                size = os.lstat(os.path.join(base, name)).st_size
            except OSError:
                continue
            sizes["/".join(parts + [name])] += size
            for n in range(len(parts) + 1):
                sizes["/".join(parts[:n])] += size
    return dict(sizes)


class Snap:
    def __init__(self, name, when, state, path):
        self.name, self.when, self.state = name, when, state
        self.path = "" if path == "-" else path
        self.sizes, self.prev = {}, None

    @property
    def size(self):
        return self.sizes.get("", 0)

    def held_reason(self):
        try:
            with open(os.path.join(os.path.dirname(self.path), ".state", self.name + ".held")) as f:
                return f.readline().strip()
        except OSError:
            return ""


def systemctl(*args):
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True,
                              timeout=10, stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.snaps, self.loaded, self.error = [], False, ""
        self.busy = {}      # name -> [action, output file]
        self.measured = {}  # path -> (mtime, sizes)
        self.output = collections.deque(maxlen=3000)
        self.message, self.message_bad, self.message_at = "", False, 0
        self.wake = threading.Event()
        self.running, self.next_run, self.has_unit = False, "", False

    def say(self, text, bad=False):
        self.message, self.message_bad, self.message_at = text, bad, time.time()

    def watch_unit(self):
        self.has_unit = systemctl("show", UNIT + ".service", "-p", "LoadState", "--value") == "loaded"
        while self.has_unit:
            now = systemctl("is-active", UNIT + ".service") in ("activating", "active")
            if self.running and not now:
                failed = systemctl("is-failed", UNIT + ".service") == "failed"
                self.say("Backup failed. See: journalctl --user -u " + UNIT if failed
                         else "Backup finished.", failed)
                self.wake.set()
            self.running = now
            raw = systemctl("list-timers", UNIT + ".timer", "--no-legend", "--no-pager").split()
            self.next_run = " ".join(raw[:1] + raw[2:3])[:9] if len(raw) > 3 and raw[0] != "-" else ""
            time.sleep(4)

    def poll_forever(self):
        while True:
            self.wake.clear()
            self.refresh()
            self.wake.wait(REMOTE_EVERY)

    def refresh(self):
        try:
            p = subprocess.run([KEEPSAKE, "list", "--porcelain"], capture_output=True, text=True,
                               errors="replace", timeout=60, stdin=subprocess.DEVNULL)
            if p.returncode:
                raise RuntimeError(p.stderr.strip() or "keepsake list failed")
            snaps = [Snap(*line.split("\t")) for line in p.stdout.splitlines() if line.count("\t") == 3]
            later = None
            for s in snaps:
                if not s.path:
                    continue
                stamp = os.stat(s.path).st_mtime, os.path.exists(os.path.join(s.path, "SHA256SUMS"))
                if self.measured.get(s.path, (None,))[0] != stamp:
                    self.measured[s.path] = (stamp, measure(s.path))
                s.sizes = self.measured[s.path][1]
                if later:
                    later.prev = s
                later = s
            with self.lock:
                self.snaps, self.loaded, self.error = snaps, True, ""
        except Exception as e:  # keep the last good list on screen
            with self.lock:
                self.error = (clean(str(e)).splitlines() or [type(e).__name__])[0]

    def run(self, action, snap, args):
        with self.lock:
            if snap.name in self.busy:
                self.say(f"{snap.name} is still busy.")
                return
            # A file, not a pipe, and its own session: quitting the UI must
            # not break an upload that is halfway through.
            out = tempfile.TemporaryFile()
            self.busy[snap.name] = [action, out]
        threading.Thread(target=self._work, args=(action, snap, args, out), daemon=True).start()

    def _work(self, action, snap, args, out):
        try:
            code = subprocess.call([KEEPSAKE, *args], stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=out, start_new_session=True)
        except OSError as e:
            code = 1
            out.write(str(e).encode())
        size = os.fstat(out.fileno()).st_size
        text = os.pread(out.fileno(), 200_000, max(0, size - 200_000)).decode(errors="replace")
        lines = [clean(l) for l in re.split(r"[\r\n]", text)]
        # rclone redraws its progress block constantly; keep only the outcome.
        noise = re.compile(r"^\s*(\*|Transferr|Checks:|Elapsed|Checking:|Errors:)")
        with self.lock:
            self.output.append(f"── {time.strftime('%H:%M:%S')}  {action} {snap.name}: "
                               + ("ok" if code == 0 else f"failed (exit {code})"))
            self.output.extend("  " + l for l in lines if l.strip() and not noise.match(l))
            self.output.append("")
        self.refresh()
        with self.lock:
            self.busy.pop(snap.name, None)
        out.close()
        if code:
            self.say(f"Could not {action} {snap.name}. Press o for details.", True)
        else:
            self.say({"verify": f"{snap.name}: every file is intact.",
                      "upload": f"{snap.name}: uploaded and verified.",
                      "delete": f"{snap.name}: deleted."}[action])

    def progress(self, name):
        with self.lock:
            entry = self.busy.get(name)
            if not entry:
                return ""
            action, out = entry
            try:
                size = os.fstat(out.fileno()).st_size
                tail = os.pread(out.fileno(), 8192, max(0, size - 8192)).decode(errors="replace")
            except (OSError, ValueError):
                tail = ""
        found = PERCENT.findall(tail)
        if action == "upload" and "verifying upload" in tail.rsplit("Transferred:", 1)[-1]:
            return "checking upload…"
        return VERB[action] + (f" {found[-1]}%" if found and action == "upload" else "…")


class UI:
    def __init__(self, scr, state):
        self.scr, self.st = scr, state
        self.cur, self.cur_name, self.top = 0, None, 0
        curses.curs_set(0)
        curses.use_default_colors()
        for i, c in enumerate((curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED,
                               curses.COLOR_CYAN), 1):
            curses.init_pair(i, c, -1)
        self.green, self.yellow, self.red, self.cyan = (curses.color_pair(i) for i in range(1, 5))
        scr.keypad(True)
        scr.timeout(200)

    def put(self, y, x, text, attr=0, width=None):
        h, w = self.scr.getmaxyx()
        room = w - x if width is None else min(width, w - x)
        if not 0 <= y < h or room <= 0:
            return
        if len(text) > room:
            text = text[:max(room - 1, 0)] + "…"
        try:
            self.scr.addstr(y, x, text, attr)
        except curses.error:
            pass  # writing the bottom-right cell always raises

    def key(self):
        try:
            return self.scr.get_wch()
        except curses.error:
            return None

    def footer(self, keys):
        h, w = self.scr.getmaxyx()
        st = self.st
        if st.error:
            self.put(h - 1, 1, "Refresh failed: " + st.error, self.red, w - 2)
        elif st.message and time.time() - st.message_at < 8:
            self.put(h - 1, 1, st.message, self.red if st.message_bad else self.green, w - 2)
        else:
            self.put(h - 1, 1, keys, curses.A_DIM, w - 2)

    # -- main list -----------------------------------------------------------
    def draw(self, snaps):
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        if h < 9 or w < 50:
            self.put(0, 0, "Window too small")
            self.scr.refresh()
            return
        self.put(0, 1, "keepsake", curses.A_BOLD | self.cyan)
        total = sum(s.size for s in snaps)
        if self.st.running:
            right = SPIN[int(time.time() * 8) % len(SPIN)] + " backing up now"
        else:
            right = f"next backup {self.st.next_run}" if self.st.next_run else ""
        here = sum(1 for s in snaps if s.path)
        info = f"{here} backup{'' if here == 1 else 's'} on this machine, {human(total)}"
        self.put(0, 11, info, curses.A_DIM)
        self.put(0, max(12 + len(info), w - len(right) - 1), right,
                 self.yellow if self.st.running else curses.A_DIM)
        longest = max([len(s.name) for s in snaps] + [10])
        name_w = max(12, min(longest, w - 52))
        cols = (3 + name_w + 2, 3 + name_w + 10, 3 + name_w + 19, 3 + name_w + 35)
        for x, label in zip((3, *cols), ("BACKUP", "SIZE", "CHANGE", "TAKEN", "CLOUD")):
            self.put(2, x, label, curses.A_DIM)
        body = h - 7
        self.top = max(min(self.top, self.cur), self.cur - body + 1, 0)
        for row, s in enumerate(snaps[self.top:self.top + body]):
            y, sel = 3 + row, self.top + row == self.cur
            base = curses.A_REVERSE if sel else 0
            if sel:
                self.put(y, 0, " " * w, base)
            self.put(y, 3, s.name, base, name_w)
            doing = self.st.progress(s.name)
            if s.path:
                self.put(y, cols[0], human(s.size), base, 7)
                if s.prev:
                    d = s.size - s.prev.size
                    grew = s.state == "held"
                    self.put(y, cols[1], human(d, True) if abs(d) >= 1 << 20 else "same",
                             base | (self.red if grew else curses.A_DIM), 8)
                self.put(y, cols[2], ago(s.when), base, 15)
            color = {"pushed": self.green, "held": self.red, "unverified": self.yellow}.get(s.state, curses.A_DIM)
            self.put(y, cols[3], doing or CLOUD.get(s.state, s.state),
                     base | (self.yellow if doing else color), w - cols[3] - 1)
        if not snaps:
            self.put(3, 3, "Loading…" if not self.st.loaded and not self.st.error else
                     "No backups yet. Press b to make one." if self.st.loaded else "", curses.A_DIM)
        self.put(h - 3, 0, "─" * w, curses.A_DIM)
        if snaps:
            s = snaps[self.cur]
            if s.state == "held":
                self.put(h - 2, 1, f"Not uploaded: {s.held_reason()}. Enter shows what grew.", self.red, w - 2)
            else:
                self.put(h - 2, 1, s.path or "Not on this machine. r downloads and restores it.", 0, w - 2)
        self.footer("Enter contents  b back up  u upload  v verify  r restore  d delete  ? help  q quit")
        self.scr.refresh()

    # -- questions -------------------------------------------------------------
    def dialog(self, title, lines, prompt):
        """Full-screen question. Returns the key pressed."""
        while True:
            h, w = self.scr.getmaxyx()
            text = [t for l in lines for t in (textwrap.wrap(l, max(w - 5, 10),
                    subsequent_indent=" " * (len(l) - len(l.lstrip()))) or [""])]
            self.scr.erase()
            self.put(1, 2, title, curses.A_BOLD | self.cyan)
            for n, line in enumerate(text[:max(h - 5, 1)]):
                self.put(3 + n, 2, line)
            self.put(h - 1, 2, prompt, self.yellow | curses.A_BOLD)
            self.scr.refresh()
            c = self.key()
            if c is not None and c != curses.KEY_RESIZE:
                return c

    def confirm(self, title, lines):
        if self.dialog(title, lines, "y yes    any other key cancel") in ("y", "Y"):
            return True
        self.st.say("Cancelled.")
        return False

    # -- actions ---------------------------------------------------------------
    def backup(self):
        if self.st.running:
            self.st.say("A backup is already running.")
            return
        lines = ["Containers whose data is being copied are paused for a moment."]
        if self.st.has_unit:
            lines += ["", f"Runs {UNIT}.service, exactly as the timer does, including any upload."]
        else:
            lines += ["", "Saves to this machine only. Press u afterwards to upload it."]
        if not self.confirm("Back up now?", lines):
            return
        if self.st.has_unit:
            systemctl("start", "--no-block", UNIT + ".service")
            self.st.running = True
            self.st.say("Backup started. It keeps going if you quit.")
        else:
            self.terminal(["backup"])

    def upload(self, s):
        if not s.path:
            self.st.say("That backup is already in the cloud.")
        elif s.state == "none":
            self.st.say("No cloud storage is set up. See: keepsake s3 configure")
        elif s.state == "held":
            if self.confirm("Upload this backup?", [f"{s.name} {s.held_reason()}.", "",
                            "It becomes the new normal: later backups are compared with this one."]):
                self.st.run("upload", s, ["approve", s.name])
        else:
            self.st.run("upload", s, ["s3", "push", s.name])

    def restore(self, s):
        c = self.dialog(f"Restore from {s.name}", [
            "1  Preview: show what would be restored, change nothing",
            "2  Restore", "",
            "You choose which parts next. Files that already exist are kept as *.pre-hop copies."]
            + ([] if s.path else ["", "It is downloaded from the cloud first."]),
            "1-2 choose    any other key cancel")
        if c not in ("1", "2"):
            self.st.say("Cancelled.")
            return
        self.terminal(["restore", s.name] + ([] if s.path else ["--pull"]) + (["--dry-run"] if c == "1" else []))

    def delete(self, s, snaps):
        in_cloud = s.state in ("pushed", "unverified", "cloud")
        options = {}
        if s.path:
            options["1"] = ("this machine", ["--local-only"])
        if in_cloud:
            options["2"] = ("the cloud", ["--s3-only"])
        if s.path and in_cloud:
            options["3"] = ("both", [])
        lines = [f"{k}  From {where}" for k, (where, _) in options.items()]
        if len(options) == 1:
            lines += ["", "This is the only copy known to exist."]
        if s.state == "unknown":
            lines += ["", "The cloud can't be reached right now, so any copy there stays."]
        if sum(1 for x in snaps if x.path) == 1 and s.path:
            lines += ["", "This is the only backup on this machine."]
        c = self.dialog(f"Delete {s.name}?", lines, f"{', '.join(options)} choose    any other key cancel")
        if c not in options:
            self.st.say("Cancelled.")
            return
        where, args = options[c]
        if self.confirm("Are you sure?", [f"Delete {s.name} from {where}. This can't be undone."]):
            self.st.run("delete", s, ["delete", s.name, *args])

    def terminal(self, args):
        """Run keepsake in the real terminal, for its own prompts and output."""
        curses.def_prog_mode()
        curses.endwin()
        try:
            print("\n$ keepsake " + " ".join(args) + "\n", flush=True)
            try:
                subprocess.call([KEEPSAKE, *args])
                input("\nPress Enter to go back.")
            except (KeyboardInterrupt, EOFError):
                pass
        finally:
            curses.reset_prog_mode()
            self.scr.clear()
            curses.flushinp()
            self.st.wake.set()

    # -- other screens ---------------------------------------------------------
    def contents(self, s):
        """Walk the backup by size, with the change since the previous one."""
        if not s.path:
            self.st.say("Only in the cloud, so its contents can't be shown here.")
            return
        old = s.prev.sizes if s.prev else {}
        where, spots = "", {}
        kids = collections.defaultdict(list)
        for p in s.sizes:
            if p:
                kids[p.rpartition("/")[0]].append(p)
        for v in kids.values():
            v.sort(key=lambda p: (-s.sizes[p], p))
        while True:
            rows = kids.get(where, [])
            cur = min(spots.get(where, 0), max(len(rows) - 1, 0))
            h, w = self.scr.getmaxyx()
            body = max(h - 5, 1)
            top = max(0, min(cur - body // 2, len(rows) - body))
            self.scr.erase()
            self.put(0, 1, f"{s.name}{'/' + where if where else ''}   {human(s.sizes.get(where, 0))}",
                     curses.A_BOLD | self.cyan, w - 2)
            self.put(2, 3, "SIZE", curses.A_DIM)
            self.put(2, 12, "CHANGE" if old else "", curses.A_DIM)
            for n, p in enumerate(rows[top:top + body]):
                base = curses.A_REVERSE if top + n == cur else 0
                if base:
                    self.put(3 + n, 0, " " * w, base)
                size, folder = s.sizes[p], p in kids
                self.put(3 + n, 3, human(size), base, 8)
                if old:
                    d = size - old.get(p, 0)
                    text = "new" if p not in old else human(d, True) if d else ""
                    self.put(3 + n, 12, text, base | (self.yellow if abs(d) > 50 << 20 else curses.A_DIM), 9)
                self.put(3 + n, 22, p.rpartition("/")[2] + ("/" if folder else ""), base, w - 23)
            self.footer("Enter open folder   ← back   q close")
            self.scr.refresh()
            c = self.key()
            if c in ("q", "\x1b"):
                return
            if c in (curses.KEY_DOWN, "j"):
                spots[where] = min(cur + 1, max(len(rows) - 1, 0))
            elif c in (curses.KEY_UP, "k"):
                spots[where] = max(cur - 1, 0)
            elif c == curses.KEY_NPAGE:
                spots[where] = min(cur + body, max(len(rows) - 1, 0))
            elif c == curses.KEY_PPAGE:
                spots[where] = max(cur - body, 0)
            elif c in ("\n", "\r", curses.KEY_ENTER, curses.KEY_RIGHT) and rows and rows[cur] in kids:
                where = rows[cur]
            elif c in (curses.KEY_LEFT, curses.KEY_BACKSPACE, "\x7f", "h"):
                if not where:
                    return
                where = where.rpartition("/")[0]

    def pager(self, title, lines):
        top = max(0, len(lines) - max(self.scr.getmaxyx()[0] - 2, 1))
        while True:
            h, w = self.scr.getmaxyx()
            body = max(h - 2, 1)
            top = max(0, min(top, len(lines) - body))
            self.scr.erase()
            self.put(0, 1, title, curses.A_BOLD | self.cyan)
            for n, line in enumerate(lines[top:top + body]):
                self.put(1 + n, 1, line, 0, w - 2)
            self.put(h - 1, 1, "↑↓ PgUp PgDn scroll   q back", curses.A_DIM)
            self.scr.refresh()
            c = self.key()
            if c in ("q", "\x1b", "o", curses.KEY_LEFT):
                return
            top += {curses.KEY_UP: -1, "k": -1, curses.KEY_DOWN: 1, "j": 1,
                    curses.KEY_PPAGE: -body, curses.KEY_NPAGE: body}.get(c, 0)

    def loop(self):
        while True:
            with self.st.lock:
                snaps = list(self.st.snaps)
            # Follow the same backup when the list changes under the cursor.
            names = [s.name for s in snaps]
            if self.cur_name in names:
                self.cur = names.index(self.cur_name)
            self.cur = max(0, min(self.cur, len(snaps) - 1))
            self.draw(snaps)
            s = snaps[self.cur] if snaps else None
            self.cur_name = s.name if s else None
            c = self.key()
            step = {curses.KEY_UP: -1, "k": -1, curses.KEY_DOWN: 1, "j": 1, "g": -10**6,
                    curses.KEY_HOME: -10**6, "G": 10**6, curses.KEY_END: 10**6}.get(c)
            if step and snaps:
                self.cur = max(0, min(self.cur + step, len(snaps) - 1))
                self.cur_name = names[self.cur]
            elif c in ("q", "Q"):
                return
            elif c == "b":
                self.backup()
            elif c == "R":
                self.st.say("Refreshing…")
                self.st.wake.set()
            elif c == "o":
                self.pager("Output", list(self.st.output) or ["Nothing has run yet."])
            elif c == "?":
                self.dialog("Keys", HELP.splitlines(), "")
            elif s and c in ("\n", "\r", curses.KEY_ENTER, curses.KEY_RIGHT):
                self.contents(s)
            elif s and c in ("u", "v", "r", "d"):
                if s.name in self.st.busy:
                    self.st.say(f"{s.name} is still busy.")
                elif c == "u":
                    self.upload(s)
                elif c == "r":
                    self.restore(s)
                elif c == "d":
                    self.delete(s, snaps)
                elif s.path:
                    self.st.run("verify", s, ["verify", s.name])
                else:
                    self.st.say("Only in the cloud, so there is nothing here to verify.")


def main():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("keepsake: the terminal UI needs an interactive terminal")
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    state = State()
    threading.Thread(target=state.poll_forever, daemon=True).start()
    threading.Thread(target=state.watch_unit, daemon=True).start()
    try:
        curses.wrapper(lambda scr: UI(scr, state).loop())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

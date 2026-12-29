#!/usr/bin/env python3
"""xmrmine supervisor daemon + curses client.

The daemon (started automatically by the client, setsid-detached) owns
monerod/p2pool/xmrig processes attached to per-program PTYs and survives
the client (/close). The client is a curses view: selected program's
output on top, transient notice line, and a bottom input bar that only
forwards a line to the selected program when Enter is pressed.

Slash commands (handled by client/daemon, never forwarded):
    /switch <program>          select which program is shown / receives input
    /new <program> [flags...]  launch a program (config flag in flags replaces default)
    /quit <program> [--force]  stop one program (refused if it breaks shutdown order)
    /close                     detach UI, keep programs running
    /exit                      stop all, in xmrig > p2pool > monerod order
    /help [command]            command list, or details for one command

Ctrl-C clears the input line, or (when it is empty) stops all programs
like /exit; pressing it again while stopping detaches the console. When
the console closes it prints any programs (and the daemon) still running
in the background.

Wire protocol: newline-delimited JSON over a Unix stream socket.
"""

import argparse
import codecs
import curses
import errno
import fcntl
import json
import os
import re
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time
from collections import deque

# --------------------------------------------------------------------------
# Constants / program table
# --------------------------------------------------------------------------

STOP_ORDER = ["xmrig", "p2pool", "monerod"]  # graceful shutdown order
PROGRAMS = ["monerod", "p2pool", "xmrig"]    # startup order
ALIASES = {"m": "monerod", "p": "p2pool", "x": "xmrig"}
CONFIG_FILES = {"xmrig": "xmrig.json", "monerod": "monerod.conf", "p2pool": "p2pool.conf"}
CONFIG_OPTS = {
    "monerod": ("--config-file",),
    "p2pool": ("--params-file",),
    "xmrig": ("-c", "--config"),
}
DEFAULT_INSTALL_DIR = "/usr/local/xmrmine"

STOP_TIMEOUT = 15.0     # SIGTERM grace per program before SIGKILL
KILL_TIMEOUT = 5.0      # extra grace after SIGKILL
READY_TIMEOUT = 120     # initial-batch readiness (matches xmrmine.sh)
NOTICE_SECONDS = 5.0
BUFFER_MAX_LINES = 3000
SNAPSHOT_TAIL = 1000
PROTOCOL_VERSION = 2  # v2: output carries styled runs ("lines"), not plain "data"

# /help with no argument shows HELP_TEXT (the short list); /help <command>
# shows that command's entry from HELP_TOPICS.
HELP_TOPICS = {
    "switch": "/switch <prog>: select which running program is shown and "
              "receives input (prog = monerod|p2pool|xmrig, m/p/x ok; Tab cycles)",
    "new": "/new <prog> [flags...]: launch a program now (prog = "
           "monerod|p2pool|xmrig, m/p/x ok); a config flag among the flags "
           "replaces the default config",
    "quit": "/quit <prog> [--force|-f]: stop one program; refused while a "
            "program earlier in the xmrig > p2pool > monerod shutdown order "
            "is still running, unless --force",
    "close": "/close: detach this console, keeping the programs and daemon "
             "running in the background; rerun xmrmine to reattach",
    "exit": "/exit: stop all programs in xmrig > p2pool > monerod order; "
            "the daemon exits once they have stopped",
    "help": "/help [command]: show the command list, or details for one command",
}
HELP_TEXT = (
    "Commands: " + " · ".join("/" + name for name in HELP_TOPICS) +
    " · /help <command> for details · Ctrl-C (empty line) stops all; "
    "again while stopping detaches · anything else + Enter goes to the selected program"
)


def help_topic_text(topic):
    """Detailed /help text for a command name, or None if unknown."""
    topic = (topic or "").strip().lower().lstrip("/")
    if topic in ("command", "commands"):
        topic = "help"
    return HELP_TOPICS.get(topic)


def normalize_program(name):
    if not name:
        return None
    name = name.strip().lower()
    if name in ALIASES:
        return ALIASES[name]
    if name in PROGRAMS:
        return name
    return None


def default_registry(install_dir=DEFAULT_INSTALL_DIR):
    return {
        name: {
            "bin": os.path.join(install_dir, name),
            "config": os.path.join(install_dir, CONFIG_FILES[name]),
        }
        for name in PROGRAMS
    }


def runtime_dir():
    override = os.environ.get("XMRMINE_RUNTIME_DIR")
    if override:
        return override
    return os.path.join(tempfile.gettempdir(), "xmrmine-%d" % os.getuid())


def socket_path_for(rdir):
    return os.path.join(rdir, "xmrmine.sock")


def daemon_pid_path_for(rdir):
    return os.path.join(rdir, "daemon.pid")


def pid_alive(pid):
    """True if a process with this pid currently exists."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just owned by someone else
    except (OSError, OverflowError):
        return False
    return True


def read_daemon_pid(rdir):
    try:
        with open(daemon_pid_path_for(rdir), "r") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def remaining_processes(programs, daemon_pid=None, is_alive=pid_alive):
    """Processes still running after the client disconnects.

    `programs` maps name -> describe() dict (status/pid). Returns
    [(name, pid, status), ...] for programs that are starting, running
    or stopping and whose pid is still alive, plus the daemon itself
    (named "xmrmine daemon") when its pid is alive. Programs whose pid
    is known to be dead are dropped, so the result reflects the moment
    the console closed rather than its last state broadcast.
    """
    remaining = []
    ordered = [n for n in STOP_ORDER if n in programs]
    ordered += [n for n in programs if n not in STOP_ORDER]
    seen_pids = set()
    for name in ordered:
        info = programs.get(name) or {}
        if info.get("status") not in ("starting", "running", "stopping"):
            continue
        pid = info.get("pid")
        if pid is not None and not is_alive(pid):
            continue
        if pid is not None:
            seen_pids.add(pid)
        remaining.append((name, pid, info.get("status")))
    if (daemon_pid is not None and daemon_pid not in seen_pids
            and is_alive(daemon_pid)):
        remaining.append(("xmrmine daemon", daemon_pid, "running"))
    return remaining


def format_remaining_note(remaining):
    """Console lines printed after the curses UI has been torn down."""
    if not remaining:
        return ["[*] xmrmine TUI closed. All programs stopped; nothing "
                "left running in the background."]
    lines = ["[*] xmrmine TUI closed. Still running in the background:"]
    for name, pid, status in remaining:
        pid_text = "pid %s" % pid if pid is not None else "no pid known"
        lines.append("    %s (%s, %s)" % (name, pid_text, status or "running"))
    if any(name == "xmrmine daemon" for name, _pid, _status in remaining):
        lines.append("[*] Re-run xmrmine to reattach; stop them from the "
                     "TUI with /exit.")
    else:
        lines.append("[*] The xmrmine daemon is gone; stop any programs "
                     "above manually if needed.")
    return lines


def set_winsize(fd, rows, cols):
    try:
        winsz = struct.pack("HHHH", int(rows), int(cols), 0, 0)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, winsz)
    except (OSError, ValueError, OverflowError):
        pass


def port_open(host, port, timeout=0.25):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# Output cleaning / argv building / order guard (pure, unit-tested)
# --------------------------------------------------------------------------

_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"          # CSI sequences
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC sequences
    r"|\x1b[@-Z\\-_]"                    # other ESC sequences
    r"|\x1b"
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_segment(segment):
    """One PTY line segment -> displayable text.

    Handles carriage-return overwrites (progress lines) by keeping only
    the text after the last CR, strips ANSI escapes and control chars.
    """
    if segment.endswith("\r"):  # PTY emits \r\n; trailing CR is line ending
        segment = segment[:-1]
    if "\r" in segment:
        segment = segment.rsplit("\r", 1)[-1]
    segment = _ANSI_RE.sub("", segment)
    segment = _CTRL_RE.sub("", segment)
    return segment


# --------------------------------------------------------------------------
# ANSI styling: a style is [fg, bg, attrs] with fg/bg -1=default or a
# 0-255 colour index, attrs bitmask 1=bold 2=dim 4=underline 8=reverse
# 16=blink. Lines are stored as runs: [[text, style], ...] so the client
# can render colour while log files keep the plain text.
# --------------------------------------------------------------------------

_ANSI_TOKEN_RE = re.compile(
    r"\x1b\[[0-9;]*[@-~]"                 # CSI (SGR ends in 'm')
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[@-Z\\-_]"                      # other ESC sequence
    r"|\x1b"
)
_ANSI_16_RGB = [
    (0, 0, 0), (170, 0, 0), (0, 170, 0), (170, 85, 0),
    (0, 0, 170), (170, 0, 170), (0, 170, 170), (170, 170, 170),
    (85, 85, 85), (255, 85, 85), (85, 255, 85), (255, 255, 85),
    (85, 85, 255), (255, 85, 255), (85, 255, 255), (255, 255, 255),
]
STYLE_BOLD, STYLE_DIM, STYLE_UNDERLINE, STYLE_REVERSE, STYLE_BLINK = 1, 2, 4, 8, 16


def _nearest_16(r, g, b):
    best, best_dist = 0, None
    for idx, (pr, pg, pb) in enumerate(_ANSI_16_RGB):
        dist = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
        if best_dist is None or dist < best_dist:
            best, best_dist = idx, dist
    return best


def apply_sgr(style, params_str):
    """Apply an SGR parameter string to style [fg, bg, attrs] in place."""
    try:
        params = [int(p) if p else 0 for p in params_str.split(";")]
    except ValueError:
        return style
    if not params:
        params = [0]
    i = 0
    while i < len(params):
        code = params[i]
        if code == 0:
            style[0], style[1], style[2] = -1, -1, 0
        elif code == 1:
            style[2] |= STYLE_BOLD
        elif code == 2:
            style[2] |= STYLE_DIM
        elif code == 4:
            style[2] |= STYLE_UNDERLINE
        elif code == 5:
            style[2] |= STYLE_BLINK
        elif code == 7:
            style[2] |= STYLE_REVERSE
        elif code == 22:
            style[2] &= ~(STYLE_BOLD | STYLE_DIM)
        elif code == 24:
            style[2] &= ~STYLE_UNDERLINE
        elif code == 25:
            style[2] &= ~STYLE_BLINK
        elif code == 27:
            style[2] &= ~STYLE_REVERSE
        elif code == 39:
            style[0] = -1
        elif code == 49:
            style[1] = -1
        elif 30 <= code <= 37:
            style[0] = code - 30
        elif 40 <= code <= 47:
            style[1] = code - 40
        elif 90 <= code <= 97:
            style[0] = code - 90 + 8
        elif 100 <= code <= 107:
            style[1] = code - 100 + 8
        elif code in (38, 48):
            target = 0 if code == 38 else 1
            if i + 1 < len(params) and params[i + 1] == 5 and i + 2 < len(params):
                style[target] = max(0, min(255, params[i + 2]))
                i += 2
            elif i + 1 < len(params) and params[i + 1] == 2 and i + 4 < len(params):
                style[target] = _nearest_16(params[i + 2], params[i + 3], params[i + 4])
                i += 4
            elif i + 1 < len(params):
                i += 1
        i += 1
    return style


def parse_styled_segment(segment, style):
    """Parse one raw PTY segment into styled runs, mutating `style`.

    Carriage returns model progress-line overwrites: text before a CR
    is discarded, but SGR codes encountered along the way still apply
    to the surviving text. Style carries across segments/lines,
    matching terminal behaviour.
    """
    if segment.endswith("\r"):  # \r\n line ending, not an overwrite
        segment = segment[:-1]
    runs = []

    def add_text(text):
        if "\r" in text:
            parts = text.split("\r")
            for _discarded in parts[:-1]:
                runs.clear()
            text = parts[-1]
        text = _CTRL_RE.sub("", text)
        if not text:
            return
        key = list(style)
        if runs and runs[-1][1] == key:
            runs[-1][0] += text
        else:
            runs.append([text, key])

    pos = 0
    for match in _ANSI_TOKEN_RE.finditer(segment):
        if match.start() > pos:
            add_text(segment[pos:match.start()])
        token = match.group(0)
        if token.startswith("\x1b[") and token.endswith("m"):
            apply_sgr(style, token[2:-1])
        pos = match.end()
    if pos < len(segment):
        add_text(segment[pos:])
    return runs


def plain_of_styled_line(line):
    """Plain text of a styled line (list of runs) or a legacy string."""
    if isinstance(line, str):
        return line
    return "".join(run[0] for run in line if run)


def normalize_line(line):
    """Coerce a buffer line (legacy string or runs) to canonical runs."""
    if isinstance(line, str):
        return [[line, [-1, -1, 0]]] if line else []
    runs = []
    for run in line or []:
        if isinstance(run, str):
            text, style = run, [-1, -1, 0]
        elif run:
            text = run[0]
            raw = run[1] if len(run) > 1 else None
            if isinstance(raw, (list, tuple)) and len(raw) == 3:
                style = [int(raw[0]), int(raw[1]), int(raw[2])]
            else:
                style = [-1, -1, 0]
        else:
            continue
        if not text:
            continue
        if runs and runs[-1][1] == style:
            runs[-1][0] += text
        else:
            runs.append([text, style])
    return runs


def wrap_styled_line(line, width):
    """Wrap a styled line into display rows of runs (style preserved)."""
    if width <= 0:
        return [normalize_line(line)]
    chars = []  # (char, style)
    col = 0
    for text, style in normalize_line(line):
        for ch in text:
            if ch == "\t":
                count = 8 - (col % 8)
                chars.extend([(" ", style)] * count)
                col += count
            else:
                chars.append((ch, style))
                col += 1
    if not chars:
        return [[]]
    rows = []
    for i in range(0, len(chars), width):
        runs = []
        for ch, style in chars[i:i + width]:
            if runs and runs[-1][1] == style:
                runs[-1][0] += ch
            else:
                runs.append([ch, list(style)])
        rows.append(runs)
    return rows


def wrap_styled_lines(lines, width):
    rows = []
    for line in lines:
        rows.extend(wrap_styled_line(line, width))
    return rows


def wrap_text(text, width):
    """Hard-wrap one logical line to `width` columns (terminal-style).

    Tabs are expanded first. An empty line yields one empty row so
    blank lines keep their height.
    """
    if width <= 0:
        return [text]
    expanded = text.expandtabs(8)
    if expanded == "":
        return [""]
    return [expanded[i:i + width] for i in range(0, len(expanded), width)]


def wrap_lines(lines, width):
    """Wrap a list of logical lines into display rows."""
    rows = []
    for line in lines:
        rows.extend(wrap_text(line, width))
    return rows


# Notice severities -> curses colour pairs (configured in run_client):
# 1=error/red, 2=success/green, 3=warning/yellow, 4=info/cyan.
NOTICE_PAIRS = {"error": 1, "success": 2, "warning": 3, "info": 4}
NOTICE_LEVELS = tuple(NOTICE_PAIRS.keys())


def notice_pair(level):
    return NOTICE_PAIRS.get(level, NOTICE_PAIRS["info"])


def monerod_data_dir_problem(config_path):
    """Explain why monerod would die creating its data dir, or None.

    Catches config typos like data-dir=/User/... (missing 's') where the
    nearest existing ancestor (/) is not writable, turning monerod's
    cryptic boost::filesystem 'Read-only file system' crash into a
    clear xmrmine error naming the config key.
    """
    data_dir = config_value(config_path, "data-dir")
    if not data_dir:
        return None
    path = os.path.expanduser(data_dir)
    if os.path.exists(path):
        if not os.path.isdir(path):
            return "monerod data-dir %s exists but is not a directory" % path
        if not os.access(path, os.W_OK):
            return "monerod data-dir %s is not writable" % path
        return None
    ancestor = path
    while not os.path.exists(ancestor):
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            break
        ancestor = parent
    if not os.access(ancestor, os.W_OK):
        return ("monerod data-dir %s does not exist and cannot be created "
                "(%s is not writable); check data-dir in %s"
                % (path, ancestor, config_path))
    return None


def extract_config_value(name, argv):
    """Return the config path given in argv (after argv[0]), or None."""
    opts = CONFIG_OPTS[name]
    i = 1
    while i < len(argv):
        tok = argv[i]
        matched = False
        for opt in opts:
            if tok == opt:
                if i + 1 < len(argv):
                    return argv[i + 1]
                return None
            if tok.startswith(opt + "="):
                return tok[len(opt) + 1:]
            # attached short form, e.g. -c/path (xmrig only)
            if len(opt) == 2 and tok.startswith(opt) and len(tok) > 2 and not opts[1].find("config") < 0:
                if opt.startswith("-") and len(opt) == 2:
                    return tok[2:]
        i += 1
    return None


def build_argv(name, flags, defaults):
    """Default argv for a program, with user flags appended.

    If flags already contain the program's config flag, the default
    config pair is dropped (no duplicate config flags).
    """
    flags = list(flags or [])
    binary = defaults[name]["bin"]
    config = defaults[name]["config"]
    default_opt = CONFIG_OPTS[name][0]
    if extract_config_value(name, [binary] + flags) is not None:
        return [binary] + flags
    return [binary, default_opt, config] + flags


def quit_blockers(name, running):
    """Running programs that must stop before `name` (shutdown order)."""
    idx = STOP_ORDER.index(name)
    return [p for p in STOP_ORDER[:idx] if p in running]


def config_value(path, key):
    """Last key=value in a config file (mirrors xmrmine.sh config_value)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return ""
    value = ""
    pattern = re.compile(r"^\s*%s\s*=(.*)$" % re.escape(key))
    for line in lines:
        m = pattern.match(line)
        if m:
            raw = m.group(1)
            raw = re.sub(r"\s+#.*$", "", raw).strip()
            if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
                raw = raw[1:-1]
            value = raw
    return value


def ready_spec_for(name, config):
    """(host, port) to poll for readiness, or (None, None)."""
    if name == "monerod":
        host = config_value(config, "rpc-bind-ip")
        if not host or host == "0.0.0.0":
            host = "127.0.0.1"
        port = config_value(config, "rpc-bind-port") or "18081"
        return host, int(port)
    if name == "p2pool":
        stratum = config_value(config, "stratum").split(",")[0].strip()
        host, port = "127.0.0.1", 3333
        if stratum:
            if ":" in stratum:
                host, _, port_s = stratum.rpartition(":")
                try:
                    port = int(port_s)
                except ValueError:
                    pass
                if not host or host == "0.0.0.0":
                    host = "127.0.0.1"
            else:
                try:
                    port = int(stratum)
                except ValueError:
                    pass
        return host, port
    return None, None


class CommandError(Exception):
    pass


def parse_slash_command(line):
    """Parse a '/...' line -> (cmd, args, force). Raises CommandError."""
    try:
        tokens = shlex.split(line)
    except ValueError as exc:
        raise CommandError(str(exc))
    if not tokens or not tokens[0].startswith("/"):
        raise CommandError("not a command")
    cmd = tokens[0][1:].lower()
    force = False
    args = []
    for tok in tokens[1:]:
        if cmd == "quit" and tok in ("--force", "-f"):
            force = True
        else:
            args.append(tok)
    return cmd, args, force


# --------------------------------------------------------------------------
# Daemon
# --------------------------------------------------------------------------

class ProgramState(object):
    def __init__(self, name, argv):
        self.name = name
        self.argv = argv
        self.pid = None
        self.master_fd = None
        self.status = "starting"   # starting|running|stopping|exited|failed
        self.exit_code = None
        self.buffer = deque(maxlen=BUFFER_MAX_LINES)
        self.partial = ""
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.log_fh = None
        self.pending_input = bytearray()
        self.style = [-1, -1, 0]  # current ANSI style, carries across lines

    def active(self):
        return self.status in ("starting", "running", "stopping")

    def describe(self):
        return {
            "name": self.name,
            "status": self.status,
            "pid": self.pid,
            "exit_code": self.exit_code,
            "argv": list(self.argv),
        }


class ClientConn(object):
    def __init__(self, sock):
        self.sock = sock
        self.out = bytearray()
        self.inbuf = bytearray()


class Supervisor(object):
    def __init__(self, rdir, log_dir=None):
        self.rdir = rdir
        self.log_dir = log_dir or os.path.join(rdir, "logs")
        self.sock_path = socket_path_for(rdir)
        self.pid_path = daemon_pid_path_for(rdir)
        self.programs = {}
        self.selected = None
        self.defaults = default_registry()
        self.term_rows, self.term_cols = 24, 80
        self.clients = set()
        self.selector = None
        self.start_queue = deque()
        self.current_start = None        # dict(spec..., started_at, next_poll)
        self.stop_queue = deque()
        self.current_stop = None
        self.stop_deadline = 0.0
        self.stop_escalated = False
        self.exit_after_stop = False
        self.shutdown_requested = False
        self.ever_had_program = False
        self.listen_sock = None

    # -- setup ------------------------------------------------------------

    def prepare(self):
        import selectors
        self.selector = selectors.DefaultSelector()
        os.makedirs(self.rdir, mode=0o700, exist_ok=True)
        try:
            os.chmod(self.rdir, 0o700)
        except OSError:
            pass
        os.makedirs(self.log_dir, exist_ok=True)
        # Refuse to usurp a live daemon; clear stale socket files.
        if os.path.exists(self.sock_path):
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.3)
                probe.connect(self.sock_path)
            except OSError:
                try:
                    os.unlink(self.sock_path)
                except OSError:
                    pass
            else:
                probe.close()
                raise RuntimeError("xmrmine daemon already running (socket %s)" % self.sock_path)
            finally:
                probe.close()
        ls = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        ls.bind(self.sock_path)
        try:
            os.chmod(self.sock_path, 0o600)
        except OSError:
            pass
        ls.listen(16)
        ls.setblocking(False)
        self.listen_sock = ls
        self.selector.register(ls, selectors.EVENT_READ, ("listen", None))
        with open(self.pid_path, "w") as fh:
            fh.write(str(os.getpid()))
        signal.signal(signal.SIGTERM, self._on_shutdown_signal)
        signal.signal(signal.SIGINT, self._on_shutdown_signal)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
        signal.signal(signal.SIGCHLD, lambda *a: None)

    def _on_shutdown_signal(self, signum, frame):
        self.shutdown_requested = True

    # -- messaging ----------------------------------------------------------

    def _client_events(self, conn):
        import selectors
        events = selectors.EVENT_READ
        if conn.out:
            events |= selectors.EVENT_WRITE
        try:
            self.selector.modify(conn.sock, events, ("client", conn))
        except (KeyError, ValueError, OSError):
            pass

    def send(self, conn, obj):
        conn.out += (json.dumps(obj) + "\n").encode("utf-8")
        self._client_events(conn)

    def broadcast(self, obj):
        for conn in list(self.clients):
            self.send(conn, obj)

    def notice(self, text, conn=None, level="info"):
        if level not in NOTICE_LEVELS:
            level = "info"
        msg = {"type": "notice", "text": text, "timeout": NOTICE_SECONDS,
               "level": level}
        if conn is not None:
            self.send(conn, msg)
        else:
            self.broadcast(msg)

    def broadcast_state(self):
        self.broadcast({
            "type": "state",
            "selected": self.selected,
            "exiting": self.exit_after_stop,
            "programs": [p.describe() for p in self.programs.values()],
        })

    def send_snapshot(self, conn):
        self.send(conn, {
            "type": "snapshot",
            "version": PROTOCOL_VERSION,
            "selected": self.selected,
            "exiting": self.exit_after_stop,
            "programs": [p.describe() for p in self.programs.values()],
            "buffers": {
                name: list(p.buffer)[-SNAPSHOT_TAIL:]
                for name, p in self.programs.items()
            },
        })

    # -- program lifecycle --------------------------------------------------

    def spawn(self, name, argv):
        """Launch a program on a fresh PTY. Returns ProgramState or None."""
        if name == "monerod":
            cfg = extract_config_value(name, argv)
            problem = monerod_data_dir_problem(cfg) if cfg else None
            if problem:
                self.notice(problem, level="error")
                return None
        import pty as pty_mod
        master, slave = pty_mod.openpty()
        set_winsize(slave, self.term_rows, self.term_cols)
        try:
            proc = subprocess.Popen(
                argv, stdin=slave, stdout=slave, stderr=slave,
                start_new_session=True, close_fds=True,
            )
        except OSError as exc:
            os.close(master)
            os.close(slave)
            self.notice("Failed to launch %s: %s" % (name, exc), level="error")
            return None
        os.close(slave)
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)

        prog = ProgramState(name, list(argv))
        prog.pid = proc.pid
        prog.master_fd = master
        prog.status = "running"
        try:
            prog.log_fh = open(os.path.join(self.log_dir, name + ".log"),
                               "a", encoding="utf-8", errors="replace")
            prog.log_fh.write("\n=== xmrmine %s pid=%d argv=%s ===\n"
                              % (time.strftime("%Y-%m-%d %H:%M:%S"), proc.pid, " ".join(argv)))
            prog.log_fh.flush()
        except OSError:
            prog.log_fh = None
        self.programs[name] = prog
        self.selector.register(master, 1, ("pty", name))  # EVENT_READ == 1
        self.ever_had_program = True
        if self.selected is None:
            self.selected = name
        self.broadcast_state()
        return prog

    def _close_prog_pty(self, prog):
        if prog.master_fd is not None:
            try:
                self.selector.unregister(prog.master_fd)
            except (KeyError, ValueError, OSError):
                pass
            try:
                os.close(prog.master_fd)
            except OSError:
                pass
            prog.master_fd = None

    def _drop_program(self, name):
        prog = self.programs.pop(name, None)
        if prog is not None:
            self._close_prog_pty(prog)
            if prog.log_fh is not None:
                try:
                    prog.log_fh.close()
                except OSError:
                    pass

    def _append_lines(self, prog, styled_lines):
        """Store styled lines (runs) in the buffer; log/broadcast them.

        Log files get the plain text; clients get the styled runs.
        """
        for runs in styled_lines:
            prog.buffer.append(runs)
            if prog.log_fh is not None:
                try:
                    prog.log_fh.write(plain_of_styled_line(runs) + "\n")
                except OSError:
                    pass
        if prog.log_fh is not None:
            try:
                prog.log_fh.flush()
            except OSError:
                pass
        if styled_lines:
            self.broadcast({"type": "output", "name": prog.name,
                            "lines": styled_lines})

    def pump_pty(self, prog):
        while True:
            try:
                data = os.read(prog.master_fd, 65536)
            except BlockingIOError:
                return
            except OSError:
                data = b""
            if not data:
                self._flush_partial(prog)
                self._close_prog_pty(prog)
                return
            text = prog.decoder.decode(data)
            combined = prog.partial + text
            parts = combined.split("\n")
            prog.partial = parts.pop()
            self._append_lines(prog, [parse_styled_segment(p, prog.style) for p in parts])
            if len(data) < 65536:
                return

    def _flush_partial(self, prog):
        if prog.partial:
            self._append_lines(prog, [parse_styled_segment(prog.partial, prog.style)])
            prog.partial = ""

    def flush_pending_input(self, prog):
        while prog.pending_input and prog.master_fd is not None:
            try:
                n = os.write(prog.master_fd, bytes(prog.pending_input))
            except BlockingIOError:
                return
            except OSError:
                prog.pending_input = bytearray()
                return
            del prog.pending_input[:n]

    def poll_reap(self):
        for name in list(self.programs.keys()):
            prog = self.programs[name]
            if prog.pid is None or prog.status == "exited":
                continue
            try:
                pid, status = os.waitpid(prog.pid, os.WNOHANG)
            except ChildProcessError:
                pid, status = prog.pid, 0
            except OSError:
                continue
            if pid == 0:
                continue
            # Drain any final output, then close the PTY.
            if prog.master_fd is not None:
                try:
                    self.pump_pty(prog)
                except Exception:
                    pass
            self._flush_partial(prog)
            self._close_prog_pty(prog)
            prog.status = "exited"
            try:
                prog.exit_code = os.waitstatus_to_exitcode(status)
            except ValueError:
                prog.exit_code = -1
            if prog.log_fh is not None:
                try:
                    prog.log_fh.write("=== %s exited status=%s ===\n" % (name, prog.exit_code))
                    prog.log_fh.flush()
                except OSError:
                    pass
            self.notice("%s exited (status %s)" % (name, prog.exit_code),
                        level="warning" if prog.exit_code not in (0, None) else "info")
            # Startup failure aborts the rest of the initial batch.
            if self.current_start is not None and self.current_start["name"] == name:
                self.current_start = None
                if self.start_queue:
                    self.start_queue.clear()
                    self.notice("Startup aborted: %s died before becoming ready" % name, level="error")
            # Fall back selection to a survivor.
            if self.selected == name:
                survivor = self._fallback_selection()
                if survivor is not None:
                    self.selected = survivor
            self.broadcast_state()

    def _fallback_selection(self):
        for cand in STOP_ORDER + PROGRAMS:
            prog = self.programs.get(cand)
            if prog is not None and prog.active():
                return cand
        return None

    # -- startup sequencing ---------------------------------------------------

    def queue_start_batch(self, specs):
        for spec in specs:
            name = spec["name"]
            existing = self.programs.get(name)
            if existing is not None and existing.active():
                self.notice("%s already running (pid %s); leaving it as-is" % (name, existing.pid), level="warning")
                continue
            if existing is not None:
                self._drop_program(name)
            self.start_queue.append(spec)

    def tick_startup(self):
        if self.current_start is None:
            if not self.start_queue:
                return
            spec = self.start_queue.popleft()
            prog = self.spawn(spec["name"], spec["argv"])
            if prog is None:
                self.start_queue.clear()
                self.notice("Startup aborted: could not launch %s" % spec["name"], level="error")
                return
            prog.status = "starting"
            self.current_start = {
                "name": spec["name"],
                "host": spec.get("ready_host"),
                "port": spec.get("ready_port"),
                "started_at": time.time(),
                "next_poll": 0.0,
            }
            self.broadcast_state()
        cur = self.current_start
        if cur["port"] is None:
            self._finish_start()
            return
        now = time.time()
        if now >= cur["next_poll"]:
            cur["next_poll"] = now + 0.5
            if port_open(cur["host"], cur["port"]):
                self.notice("%s is ready on %s:%s" % (cur["name"], cur["host"], cur["port"]))
                self._finish_start()
                return
        if now - cur["started_at"] > READY_TIMEOUT:
            self.notice("Timed out waiting for %s on %s:%s; continuing without it"
                        % (cur["name"], cur["host"], cur["port"]), level="warning")
            self._finish_start()

    def _finish_start(self):
        if self.current_start is not None:
            prog = self.programs.get(self.current_start["name"])
            if prog is not None and prog.status == "starting":
                prog.status = "running"
        self.current_start = None
        self.broadcast_state()

    # -- graceful stopping ----------------------------------------------------

    def _send_signal(self, prog, sig):
        try:
            os.killpg(prog.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            os.kill(prog.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def request_stop(self, names):
        for name in names:
            if name != self.current_stop and name not in self.stop_queue:
                self.stop_queue.append(name)

    def tick_stopping(self):
        if self.current_stop is None:
            while self.stop_queue:
                name = self.stop_queue.popleft()
                prog = self.programs.get(name)
                if prog is None or not prog.active():
                    continue
                prog.status = "stopping"
                self._send_signal(prog, signal.SIGTERM)
                self.current_stop = name
                self.stop_deadline = time.time() + STOP_TIMEOUT
                self.stop_escalated = False
                self.notice("Stopping %s ..." % name)
                self.broadcast_state()
                break
            return
        prog = self.programs.get(self.current_stop)
        if prog is None or prog.status == "exited":
            self.current_stop = None
            return
        now = time.time()
        if now > self.stop_deadline:
            if not self.stop_escalated:
                self.stop_escalated = True
                self.stop_deadline = now + KILL_TIMEOUT
                self._send_signal(prog, signal.SIGKILL)
                self.notice("%s did not stop; sent SIGKILL" % prog.name, level="warning")
            else:
                self.notice("%s could not be stopped; giving up on it" % prog.name, level="error")
                self.current_stop = None

    def begin_exit_all(self):
        if self.exit_after_stop:
            return
        self.exit_after_stop = True
        names = [n for n in STOP_ORDER
                 if self.programs.get(n) is not None and self.programs[n].active()]
        names += [n for n in self.programs
                  if n not in names and self.programs[n].active()]
        if self.current_stop is not None:
            names = [n for n in names if n != self.current_stop]
            self.stop_queue = deque(names)
        else:
            self.stop_queue = deque(names)
        self.notice("Stopping all programs: %s" % " > ".join(
            [n for n in STOP_ORDER if n in names] or ["(none running)"]))
        self.broadcast_state()

    # -- client handling --------------------------------------------------------

    def handle_accept(self):
        try:
            conn_sock, _ = self.listen_sock.accept()
        except (BlockingIOError, OSError):
            return
        import selectors
        conn_sock.setblocking(False)
        conn = ClientConn(conn_sock)
        self.clients.add(conn)
        self.selector.register(conn_sock, selectors.EVENT_READ, ("client", conn))
        self.send_snapshot(conn)

    def handle_client_readable(self, conn):
        try:
            data = conn.sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self.drop_client(conn)
            return
        if not data:
            self.drop_client(conn)
            return
        conn.inbuf += data
        while b"\n" in conn.inbuf:
            line, _, rest = conn.inbuf.partition(b"\n")
            conn.inbuf = bytearray(rest)
            if not line.strip():
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            self.dispatch(conn, msg)

    def handle_client_writable(self, conn):
        if not conn.out:
            self._client_events(conn)
            return
        try:
            n = conn.sock.send(bytes(conn.out))
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self.drop_client(conn)
            return
        del conn.out[:n]
        self._client_events(conn)

    def drop_client(self, conn):
        if conn not in self.clients:
            return
        self.clients.discard(conn)
        try:
            self.selector.unregister(conn.sock)
        except (KeyError, ValueError, OSError):
            pass
        try:
            conn.sock.close()
        except OSError:
            pass

    def dispatch(self, conn, msg):
        mtype = msg.get("type")
        if mtype == "hello":
            defaults = msg.get("defaults") or {}
            for name, spec in defaults.items():
                if name in PROGRAMS and isinstance(spec, dict):
                    for key in ("bin", "config"):
                        if isinstance(spec.get(key), str) and spec[key]:
                            self.defaults[name][key] = spec[key]
            term = msg.get("term") or {}
            self.term_rows = int(term.get("rows") or self.term_rows)
            self.term_cols = int(term.get("cols") or self.term_cols)
            for prog in self.programs.values():
                if prog.master_fd is not None:
                    set_winsize(prog.master_fd, self.term_rows, self.term_cols)
            self.send_snapshot(conn)
        elif mtype == "start_batch":
            self.queue_start_batch(msg.get("specs") or [])
        elif mtype == "input":
            self.handle_input(conn, str(msg.get("line", "")))
        elif mtype == "select":
            self.handle_select(conn, normalize_program(str(msg.get("name", ""))))
        elif mtype == "resize":
            term = msg.get("term") or {}
            self.term_rows = int(term.get("rows") or self.term_rows)
            self.term_cols = int(term.get("cols") or self.term_cols)
            for prog in self.programs.values():
                if prog.master_fd is not None:
                    set_winsize(prog.master_fd, self.term_rows, self.term_cols)
        elif mtype == "new":
            self.handle_new(conn, msg)
        elif mtype == "quit":
            self.handle_quit(conn, msg)
        elif mtype == "exit":
            self.begin_exit_all()
        elif mtype == "close":
            pass  # client disconnects on its own after this; nothing to do

    def handle_input(self, conn, line):
        name = self.selected
        if name is None:
            self.notice("No program selected; use /switch or /new first", conn, level="warning")
            return
        prog = self.programs.get(name)
        if prog is None or not prog.active() or prog.master_fd is None:
            self.notice("%s is not running; use /new %s to launch it" % (name, name), conn, level="error")
            return
        prog.pending_input += (line + "\n").encode("utf-8")
        self.flush_pending_input(prog)

    def handle_select(self, conn, name):
        if name is None or name not in self.programs:
            self.notice("%s is not running; use /new to launch it" % (name or "?"), conn, level="error")
            return
        self.selected = name
        prog = self.programs[name]
        if prog.master_fd is not None:
            set_winsize(prog.master_fd, self.term_rows, self.term_cols)
        self.broadcast_state()

    def handle_new(self, conn, msg):
        name = normalize_program(str(msg.get("name", "")))
        if name is None:
            self.notice("Unknown program: %s" % msg.get("name"), conn, level="error")
            return
        existing = self.programs.get(name)
        if existing is not None and existing.active():
            self.notice("%s is already running (pid %s); /quit it first" % (name, existing.pid), conn, level="warning")
            return
        flags = [str(f) for f in (msg.get("flags") or [])]
        argv = build_argv(name, flags, self.defaults)
        binary = argv[0]
        if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
            restart = {"xmrig": "-x", "monerod": "-m", "p2pool": "-p"}[name]
            self.notice("%s binary not found at %s; restart xmrmine with %s (or --update %s) to install it"
                        % (name, binary, restart, name), conn, level="error")
            return
        cfg = extract_config_value(name, argv)
        if cfg is not None and not os.path.exists(cfg):
            self.notice("Config file for %s not found: %s" % (name, cfg), conn, level="error")
            return
        if name == "monerod" and cfg is not None:
            problem = monerod_data_dir_problem(cfg)
            if problem:
                self.notice(problem, conn, level="error")
                return
        if existing is not None:
            self._drop_program(name)
        prog = self.spawn(name, argv)
        if prog is not None:
            self.selected = name
            self.broadcast_state()
            self.notice("Started %s: %s" % (name, " ".join(argv)), conn)

    def handle_quit(self, conn, msg):
        name = normalize_program(str(msg.get("name", "")))
        if name is None:
            self.notice("Unknown program: %s" % msg.get("name"), conn, level="error")
            return
        prog = self.programs.get(name)
        if prog is None or not prog.active():
            self.notice("%s is not running" % name, conn, level="error")
            return
        running = {n for n, p in self.programs.items() if p.active()}
        blockers = quit_blockers(name, running)
        if blockers and not msg.get("force"):
            order = " > ".join(STOP_ORDER)
            self.notice(
                "Refusing to quit %s while %s still running (shutdown order: %s). "
                "/quit %s first, or /quit %s --force."
                % (name, ", ".join(blockers), order, blockers[0], name), conn, level="error")
            return
        self.request_stop([name])

    # -- main loop ----------------------------------------------------------------

    def _any_active(self):
        return any(p.active() for p in self.programs.values())

    def check_idle_exit(self):
        if not self.ever_had_program or self.clients or self._any_active():
            return False
        if self.start_queue or self.current_start or self.stop_queue or self.current_stop:
            return False
        return True

    def run(self):
        import selectors
        try:
            self.prepare()
        except RuntimeError as exc:
            print("xmrmine: %s" % exc, file=sys.stderr)
            return 1
        print("xmrmine daemon pid=%d socket=%s" % (os.getpid(), self.sock_path), flush=True)
        while True:
            events = self.selector.select(timeout=0.05)
            for key, mask in events:
                kind, payload = key.data
                if kind == "listen":
                    self.handle_accept()
                elif kind == "client":
                    if mask & selectors.EVENT_READ:
                        self.handle_client_readable(payload)
                    if payload in self.clients and (mask & selectors.EVENT_WRITE):
                        self.handle_client_writable(payload)
                elif kind == "pty":
                    prog = self.programs.get(payload)
                    if prog is not None and prog.master_fd == key.fd:
                        self.pump_pty(prog)
            self.poll_reap()
            for prog in list(self.programs.values()):
                if prog.pending_input:
                    self.flush_pending_input(prog)
            self.tick_startup()
            self.tick_stopping()
            if self.shutdown_requested:
                self.shutdown_requested = False
                self.begin_exit_all()
            if self.exit_after_stop and self.current_stop is None and not self.stop_queue:
                break
            if self.check_idle_exit():
                break
        self.cleanup()
        return 0

    def cleanup(self):
        self.broadcast({"type": "bye", "reason": "all programs stopped"})
        for conn in list(self.clients):
            try:
                if conn.out:
                    conn.sock.settimeout(0.5)
                    conn.sock.sendall(bytes(conn.out))
            except OSError:
                pass
            self.drop_client(conn)
        for name in list(self.programs.keys()):
            prog = self.programs[name]
            self._close_prog_pty(prog)
            if prog.log_fh is not None:
                try:
                    prog.log_fh.close()
                except OSError:
                    pass
        try:
            self.selector.unregister(self.listen_sock)
            self.listen_sock.close()
        except (KeyError, ValueError, OSError, AttributeError):
            pass
        for path in (self.sock_path, self.pid_path):
            try:
                os.unlink(path)
            except OSError:
                pass


def run_daemon(rdir):
    supervisor = Supervisor(rdir)
    return supervisor.run()


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------

class UiState(object):
    def __init__(self):
        self.programs = {}       # name -> describe() dict
        self.buffers = {}        # name -> [lines]
        self.selected = None
        self.exiting = False
        self.notice_text = ""
        self.notice_level = "info"  # error|warning|info|success
        self.notice_until = 0.0
        self.term_cols = 0
        self.input_text = ""
        self.cursor = 0
        self.history = []
        self.hist_pos = None
        self.scroll_offset = 0   # wrapped display rows scrolled up from bottom
        self.view_height = 10
        self.bye = False
        self.daemon_eof = False


def connect_client(rdir):
    """Connect to the daemon, spawning it detached if needed. Returns socket."""
    path = socket_path_for(rdir)

    def try_connect():
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2.0)
        sock.connect(path)
        return sock

    try:
        return try_connect()
    except OSError:
        pass
    # Stale socket file? Remove it, then spawn the daemon.
    try:
        os.unlink(path)
    except OSError:
        pass
    os.makedirs(rdir, mode=0o700, exist_ok=True)
    log_path = os.path.join(rdir, "daemon.log")
    log_fh = open(log_path, "a")
    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--daemon",
         "--runtime-dir", rdir],
        stdin=subprocess.DEVNULL, stdout=log_fh, stderr=log_fh,
        start_new_session=True, close_fds=True,
    )
    deadline = time.time() + 5.0
    while time.time() < deadline:
        try:
            return try_connect()
        except OSError:
            if proc.poll() is not None:
                break
            time.sleep(0.1)
    raise RuntimeError(
        "could not start xmrmine daemon (see %s)" % log_path)


def probe_running(rdir=None, timeout=2.0):
    """True if a daemon is reachable and tracks any active program.

    Unlike connect_client this never spawns a daemon. Used by
    xmrmine.sh for a bare `xmrmine` invocation: reattach when programs
    are already running in the background, otherwise show help.
    """
    path = socket_path_for(rdir or runtime_dir())
    if not os.path.exists(path):
        return False
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        sock.sendall((json.dumps({
            "type": "hello", "version": PROTOCOL_VERSION,
            "defaults": {}, "term": {},
        }) + "\n").encode("utf-8"))
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            buf.extend(data)
            while b"\n" in buf:
                line, _, rest = buf.partition(b"\n")
                buf = bytearray(rest)
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if msg.get("type") in ("snapshot", "state"):
                    return any(
                        (p.get("status") in ("starting", "running", "stopping"))
                        for p in (msg.get("programs") or []))
        return False
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def initial_specs(names, bins, configs, defaults):
    """Build daemon start_batch specs from --initial-* CLI values."""
    specs = []
    multi = len(names) > 1
    for name, binary, config in zip(names, bins, configs):
        argv = build_argv(name, [], defaults)
        if multi:
            host, port = ready_spec_for(name, config)
        else:
            host, port = None, None
        specs.append({"name": name, "argv": argv,
                      "ready_host": host, "ready_port": port})
    return specs


def run_client(args):
    rdir = args.runtime_dir or runtime_dir()

    # Ctrl-C/SIGTERM must never surface as KeyboardInterrupt or kill the
    # process mid-curses: queue the signal and let the UI loop act on it
    # (see handle_ctrl_c/handle_sigterm below). Installed before talking
    # to the daemon so it also covers startup, before curses owns the
    # terminal. Explicitly (re)installing the handler matters when this
    # process was started in the background, where SIGINT is inherited
    # as ignored and Python would otherwise leave it that way.
    signal_requests = []
    previous_handlers = {}

    def _queue_signal(signum, frame):
        signal_requests.append(signum)

    try:
        for _sig in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[_sig] = signal.signal(_sig, _queue_signal)
    except (ValueError, OSError):
        previous_handlers = {}

    def restore_signal_handlers():
        for _sig, _prev in previous_handlers.items():
            try:
                signal.signal(_sig, _prev)
            except (ValueError, OSError):
                pass

    defaults = default_registry()
    # --initial-bin/--initial-config override defaults for named programs
    for name, binary, config in zip(args.initial_name or [],
                                    args.initial_bin or [],
                                    args.initial_config or []):
        defaults[name] = {"bin": binary, "config": config}
    specs = initial_specs(args.initial_name or [], args.initial_bin or [],
                          args.initial_config or [], defaults)

    try:
        sock = connect_client(rdir)
    except (OSError, RuntimeError) as exc:
        print("xmrmine: %s" % exc, file=sys.stderr)
        restore_signal_handlers()
        return 1
    sock.setblocking(False)
    ui = UiState()
    inbuf = bytearray()

    def send(obj):
        sock.sendall((json.dumps(obj) + "\n").encode("utf-8"))

    try:
        cols, rows = os.get_terminal_size(sys.stdout.fileno())
    except (OSError, AttributeError, ValueError):
        rows, cols = 24, 80
    send({"type": "hello", "version": PROTOCOL_VERSION, "defaults": defaults,
          "term": {"rows": rows, "cols": cols}})
    if specs:
        send({"type": "start_batch", "specs": specs})

    def set_notice(text, timeout=NOTICE_SECONDS, level="info"):
        ui.notice_text = text
        ui.notice_level = level if level in NOTICE_LEVELS else "info"
        ui.notice_until = time.time() + timeout

    ui_dirty = [False]

    def handle_msg(msg):
        ui_dirty[0] = True
        mtype = msg.get("type")
        if mtype in ("snapshot", "state"):
            if mtype == "snapshot":
                ui.buffers = {
                    k: [normalize_line(line) for line in v]
                    for k, v in (msg.get("buffers") or {}).items()
                }
            ui.programs = {p["name"]: p for p in (msg.get("programs") or [])}
            for name in ui.programs:
                ui.buffers.setdefault(name, [])
            new_selected = msg.get("selected")
            if new_selected != ui.selected:
                ui.scroll_offset = 0
            ui.selected = new_selected
            ui.exiting = bool(msg.get("exiting"))
        elif mtype == "output":
            name = msg.get("name")
            if isinstance(msg.get("lines"), list):
                new_lines = [normalize_line(line) for line in msg["lines"]]
            else:  # legacy plain-text daemon
                new_lines = [normalize_line(line)
                             for line in str(msg.get("data", "")).splitlines()]
            buf = ui.buffers.setdefault(name, [])
            buf.extend(new_lines)
            if len(buf) > BUFFER_MAX_LINES * 2:
                del buf[:len(buf) - BUFFER_MAX_LINES]
            if name == ui.selected and ui.scroll_offset > 0:
                # Scroll offset is in wrapped rows at the current width.
                ui.scroll_offset += len(wrap_styled_lines(new_lines, ui.term_cols or 80))
        elif mtype == "notice":
            set_notice(str(msg.get("text", "")),
                       float(msg.get("timeout") or NOTICE_SECONDS),
                       level=str(msg.get("level") or "info"))
        elif mtype == "bye":
            ui.bye = True

    def drain_socket():
        while True:
            try:
                data = sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                return True
            except OSError:
                ui.daemon_eof = True
                return False
            if not data:
                ui.daemon_eof = True
                return False
            inbuf.extend(data)
            while b"\n" in inbuf:
                line, _, rest = inbuf.partition(b"\n")
                del inbuf[:len(line) + 1]
                inbuf[:] = rest
                if not line.strip():
                    continue
                try:
                    handle_msg(json.loads(line.decode("utf-8")))
                except (ValueError, UnicodeDecodeError):
                    continue

    def submit_line(raw, close_flag):
        line = raw
        if line.startswith("/"):
            try:
                cmd, cmd_args, force = parse_slash_command(line)
            except CommandError as exc:
                set_notice("Error: %s" % exc, level="error")
                return
            if cmd == "close":
                if cmd_args:
                    set_notice("Usage: /close", level="warning")
                else:
                    close_flag[0] = True
            elif cmd == "exit":
                if cmd_args:
                    set_notice("Usage: /exit", level="warning")
                elif ui.exiting:
                    set_notice("Already stopping...", level="info")
                else:
                    send({"type": "exit"})
            elif cmd == "switch":
                if len(cmd_args) != 1:
                    set_notice("Usage: /switch <program>", level="warning")
                else:
                    name = normalize_program(cmd_args[0])
                    if name is None:
                        set_notice("Unknown program: %s (expected monerod, p2pool or xmrig)"
                                   % cmd_args[0], level="error")
                    else:
                        send({"type": "select", "name": name})
            elif cmd == "new":
                if not cmd_args:
                    set_notice("Usage: /new <program> [flags...]", level="warning")
                else:
                    name = normalize_program(cmd_args[0])
                    if name is None:
                        set_notice("Unknown program: %s (expected monerod, p2pool or xmrig)"
                                   % cmd_args[0], level="error")
                    else:
                        send({"type": "new", "name": name, "flags": cmd_args[1:]})
            elif cmd == "quit":
                if len(cmd_args) != 1:
                    set_notice("Usage: /quit <program> [--force]", level="warning")
                else:
                    name = normalize_program(cmd_args[0])
                    if name is None:
                        set_notice("Unknown program: %s (expected monerod, p2pool or xmrig)"
                                   % cmd_args[0], level="error")
                    else:
                        send({"type": "quit", "name": name, "force": force})
            elif cmd == "help":
                if len(cmd_args) > 1:
                    set_notice("Usage: /help [command]", level="warning")
                elif cmd_args:
                    topic_text = help_topic_text(cmd_args[0])
                    if topic_text is None:
                        set_notice("Unknown help topic: %s (try /help)"
                                   % cmd_args[0], level="error")
                    else:
                        set_notice(topic_text, timeout=8.0, level="info")
                else:
                    set_notice(HELP_TEXT, timeout=8.0, level="info")
            else:
                set_notice("Unknown command: /%s (try /help)" % cmd, level="error")
            return
        # Passthrough input: only to the selected program, only on Enter.
        if ui.exiting:
            set_notice("Stopping all programs...", level="info")
            return
        name = ui.selected
        if name is None:
            set_notice("No program selected; use /switch or /new first", level="warning")
            return
        prog = ui.programs.get(name)
        if prog is None or prog.get("status") not in ("starting", "running", "stopping"):
            set_notice("%s is not running; use /new %s to launch it" % (name, name), level="error")
            return
        send({"type": "input", "name": name, "line": line})

    # -- curses setup -------------------------------------------------------
    stdscr = curses.initscr()
    close_requested = [False]
    exit_code = 0
    try:
        curses.noecho()
        # raw(), not cbreak(): with ISIG off, a terminal Ctrl-C arrives
        # as the "\x03" key handled below instead of raising SIGINT /
        # KeyboardInterrupt out of get_wch(). SIGINT/SIGTERM sent with
        # kill(1) are queued by the handlers installed at startup and
        # acted on between keypresses (get_wch times out every 100ms).
        curses.raw()
        color_ok = [False]
        pair_cache = {}
        next_pair = [10]  # pairs 1-4 are the notice colours
        try:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_RED, -1)     # error
            curses.init_pair(2, curses.COLOR_GREEN, -1)   # success
            curses.init_pair(3, curses.COLOR_YELLOW, -1)  # warning
            curses.init_pair(4, curses.COLOR_CYAN, -1)    # info
            color_ok[0] = True
        except curses.error:
            pass

        def style_attr(style):
            fg, bg, attrs = style
            attr = 0
            if attrs & STYLE_BOLD:
                attr |= curses.A_BOLD
            if attrs & STYLE_DIM:
                attr |= getattr(curses, "A_DIM", 0)
            if attrs & STYLE_UNDERLINE:
                attr |= getattr(curses, "A_UNDERLINE", 0)
            if attrs & STYLE_REVERSE:
                attr |= curses.A_REVERSE
            if attrs & STYLE_BLINK:
                attr |= curses.A_BLINK
            if (fg != -1 or bg != -1) and color_ok[0]:
                key = (fg, bg)
                if key not in pair_cache:
                    pair_cache[key] = 0
                    if next_pair[0] < max(10, curses.COLOR_PAIRS):
                        try:
                            curses.init_pair(next_pair[0],
                                             fg if fg != -1 else -1,
                                             bg if bg != -1 else -1)
                            pair_cache[key] = curses.color_pair(next_pair[0])
                        except curses.error:
                            pair_cache[key] = 0
                        next_pair[0] += 1
                attr |= pair_cache[key]
            return attr

        def draw_styled_row(y, runs, cols):
            x = 0
            for text, style in runs:
                if x >= cols:
                    break
                n = min(len(text), cols - x)
                if n <= 0:
                    continue
                try:
                    stdscr.addnstr(y, x, text, n, style_attr(style))
                except curses.error:
                    pass
                x += n

        stdscr.keypad(True)
        stdscr.timeout(100)

        def send_exit_request():
            """Ask the daemon to stop all programs. False if socket died."""
            try:
                send({"type": "exit"})
                return True
            except (BrokenPipeError, OSError):
                ui.daemon_eof = True
                close_requested[0] = True
                return False

        def handle_ctrl_c():
            # Ctrl-C: clear a half-typed line first; on an empty line
            # stop everything like /exit; pressing it again while the
            # stack is stopping detaches this console (the daemon keeps
            # stopping the programs in the background).
            nonlocal exit_code
            if ui.input_text:
                ui.input_text = ""
                ui.cursor = 0
            elif ui.exiting:
                close_requested[0] = True
            elif not send_exit_request():
                exit_code = 1

        def handle_sigterm():
            # Unlike Ctrl-C, termination ignores any half-typed line.
            nonlocal exit_code
            if ui.exiting:
                close_requested[0] = True
            elif not send_exit_request():
                exit_code = 1

        def drain_signal_requests():
            """Act on queued SIGINT/SIGTERM. True if any were handled."""
            handled = False
            while signal_requests:
                signum = signal_requests.pop(0)
                if signum == signal.SIGINT:
                    handle_ctrl_c()
                elif signum == signal.SIGTERM:
                    handle_sigterm()
                handled = True
                if close_requested[0]:
                    break
            return handled

        def draw():
            rows, cols = stdscr.getmaxyx()
            stdscr.erase()
            if rows < 6 or cols < 20:
                safe_add(stdscr, 0, 0, "Terminal too small (%dx%d)" % (cols, rows), cols)
                stdscr.refresh()
                return
            if cols != ui.term_cols:
                # Wrapped-row scroll offsets are only valid at one width.
                ui.term_cols = cols
                ui.scroll_offset = 0
            running = [n for n in STOP_ORDER if ui.programs.get(n, {}).get("status") in ("starting", "running", "stopping")]
            running += [n for n in ui.programs if n not in running and ui.programs[n].get("status") in ("starting", "running", "stopping")]
            header = "xmrmine | selected: %s | running: %s%s" % (
                ui.selected or "(none)",
                ", ".join(running) or "(none)",
                " | stopping..." if ui.exiting else "",
            )
            safe_add(stdscr, 0, 0, header, cols, curses.A_REVERSE)

            # Notice area directly above the input: wrapped, coloured by
            # severity, expires on its own. Capped so output keeps >= 1 row.
            notice_rows = []
            notice_attr = 0
            if ui.notice_text and time.time() < ui.notice_until:
                notice_rows = wrap_text(ui.notice_text, cols)[:max(0, rows - 3)]
                try:
                    notice_attr = curses.color_pair(notice_pair(ui.notice_level))
                except curses.error:
                    notice_attr = (curses.A_REVERSE
                                   if ui.notice_level in ("error", "warning") else 0)

            # Input area at the very bottom: prompt + text hard-wrapped
            # across as many rows as needed (tail shown if it outgrows
            # the space left, so the cursor always stays visible).
            prompt = "[%s] > " % (ui.selected or "none")
            full_input = prompt + ui.input_text
            input_rows_all = wrap_text(full_input, cols)
            cursor_pos = len(prompt) + ui.cursor
            cursor_row_idx = cursor_pos // cols
            cursor_col = cursor_pos % cols
            if cursor_row_idx >= len(input_rows_all):
                input_rows_all.append("")  # cursor sits on a fresh row
            max_input_rows = max(1, rows - 2 - len(notice_rows))
            input_row_offset = max(0, len(input_rows_all) - max_input_rows)
            input_rows = input_rows_all[input_row_offset:]

            output_height = max(1, rows - 1 - len(notice_rows) - len(input_rows))
            ui.view_height = output_height

            # Selected program output, wrapped to terminal width.
            lines = ui.buffers.get(ui.selected, []) if ui.selected else []
            wrapped = wrap_styled_lines(lines, cols)
            offset = min(ui.scroll_offset, max(0, len(wrapped) - output_height))
            end = len(wrapped) - offset
            start = max(0, end - output_height)
            for row, runs in enumerate(wrapped[start:end], start=1):
                draw_styled_row(row, runs, cols)

            notice_start = 1 + output_height
            for i, text in enumerate(notice_rows):
                safe_add(stdscr, notice_start + i, 0, text, cols, notice_attr)

            input_start = notice_start + len(notice_rows)
            for i, text in enumerate(input_rows):
                safe_add(stdscr, input_start + i, 0, text, cols)
            try:
                cursor_screen_row = input_start + (cursor_row_idx - input_row_offset)
                cursor_screen_row = max(input_start,
                                        min(cursor_screen_row, rows - 1))
                stdscr.move(cursor_screen_row, cursor_col)
            except curses.error:
                pass
            stdscr.refresh()

        draw()
        while not close_requested[0] and not ui.bye:
            if drain_signal_requests():
                if close_requested[0]:
                    break
                draw()
            if not drain_socket():
                if not ui.exiting:
                    exit_code = 1
                break
            try:
                key = stdscr.get_wch()
            except curses.error:
                # get_wch timeout surfaces as an error on some platforms.
                # Only redraw when something actually changed.
                if ui.notice_text and time.time() >= ui.notice_until:
                    ui.notice_text = ""
                    draw()
                elif ui_dirty[0]:
                    ui_dirty[0] = False
                    draw()
                continue
            if key == curses.ERR:
                if ui.notice_text and time.time() >= ui.notice_until:
                    ui.notice_text = ""
                    draw()
                elif ui_dirty[0]:
                    ui_dirty[0] = False
                    draw()
                continue
            ui_dirty[0] = False

            if isinstance(key, str):
                if key in ("\n", "\r"):
                    line = ui.input_text
                    ui.input_text = ""
                    ui.cursor = 0
                    ui.hist_pos = None
                    if line.strip() == "":
                        continue
                    ui.history.append(line)
                    if len(ui.history) > 200:
                        del ui.history[:len(ui.history) - 200]
                    try:
                        submit_line(line, close_requested)
                    except (BrokenPipeError, OSError):
                        ui.daemon_eof = True
                        exit_code = 1
                        break
                elif key == "\t":
                    cands = [n for n in STOP_ORDER
                             if ui.programs.get(n, {}).get("status") in ("starting", "running", "stopping")]
                    if cands:
                        idx = cands.index(ui.selected) if ui.selected in cands else -1
                        send({"type": "select", "name": cands[(idx + 1) % len(cands)]})
                elif key == "\x03":  # Ctrl-C (raw mode: no SIGINT generated)
                    handle_ctrl_c()
                elif key == "\x15":  # Ctrl-U
                    ui.input_text = ""
                    ui.cursor = 0
                elif key == "\x01":  # Ctrl-A
                    ui.cursor = 0
                elif key == "\x05":  # Ctrl-E
                    ui.cursor = len(ui.input_text)
                elif key == "\x04":  # Ctrl-D: delete char under cursor
                    if ui.cursor < len(ui.input_text):
                        ui.input_text = (ui.input_text[:ui.cursor]
                                         + ui.input_text[ui.cursor + 1:])
                elif key in ("\x7f", "\x08"):
                    if ui.cursor > 0:
                        ui.input_text = (ui.input_text[:ui.cursor - 1]
                                         + ui.input_text[ui.cursor:])
                        ui.cursor -= 1
                elif key.isprintable():
                    ui.input_text = (ui.input_text[:ui.cursor] + key
                                     + ui.input_text[ui.cursor:])
                    ui.cursor += 1
            else:  # function keys arrive as ints
                if key == curses.KEY_RESIZE:
                    rows, cols = stdscr.getmaxyx()
                    send({"type": "resize", "term": {"rows": rows, "cols": cols}})
                elif key == curses.KEY_LEFT:
                    ui.cursor = max(0, ui.cursor - 1)
                elif key == curses.KEY_RIGHT:
                    ui.cursor = min(len(ui.input_text), ui.cursor + 1)
                elif key == curses.KEY_HOME:
                    ui.cursor = 0
                elif key == curses.KEY_END:
                    ui.cursor = len(ui.input_text)
                elif key == curses.KEY_BACKSPACE:
                    if ui.cursor > 0:
                        ui.input_text = (ui.input_text[:ui.cursor - 1]
                                         + ui.input_text[ui.cursor:])
                        ui.cursor -= 1
                elif key == curses.KEY_DC:  # Delete
                    if ui.cursor < len(ui.input_text):
                        ui.input_text = (ui.input_text[:ui.cursor]
                                         + ui.input_text[ui.cursor + 1:])
                elif key == curses.KEY_UP:
                    if ui.history:
                        if ui.hist_pos is None:
                            ui.hist_pos = len(ui.history)
                        ui.hist_pos = max(0, ui.hist_pos - 1)
                        ui.input_text = ui.history[ui.hist_pos]
                        ui.cursor = len(ui.input_text)
                elif key == curses.KEY_DOWN:
                    if ui.hist_pos is not None:
                        ui.hist_pos += 1
                        if ui.hist_pos >= len(ui.history):
                            ui.hist_pos = None
                            ui.input_text = ""
                        else:
                            ui.input_text = ui.history[ui.hist_pos]
                        ui.cursor = len(ui.input_text)
                elif key == curses.KEY_PPAGE:  # PageUp
                    ui.scroll_offset += ui.view_height
                elif key == curses.KEY_NPAGE:  # PageDown
                    ui.scroll_offset = max(0, ui.scroll_offset - ui.view_height)
                elif key == getattr(curses, "KEY_ENTER", -2):
                    line = ui.input_text
                    ui.input_text = ""
                    ui.cursor = 0
                    if line.strip():
                        submit_line(line, close_requested)
            draw()
    finally:
        try:
            curses.endwin()
        except curses.error:
            pass
        try:
            sock.close()
        except OSError:
            pass
        restore_signal_handlers()
    # Terminal is restored: report whatever the daemon still owns (the
    # daemon itself plus any program that did not stop with this
    # console, e.g. after /close or detaching while stopping). On bye
    # the daemon is already exiting, so only a program that refused to
    # stop can remain.
    remaining = remaining_processes(
        ui.programs, None if ui.bye else read_daemon_pid(rdir))
    for line in format_remaining_note(remaining):
        print(line, flush=True)
    if ui.daemon_eof and not ui.bye and exit_code == 0 and not close_requested[0]:
        print("xmrmine: lost connection to daemon", file=sys.stderr)
        return 1
    return exit_code


def safe_add(stdscr, y, x, text, cols, attr=0):
    if cols <= x:
        return
    try:
        stdscr.addnstr(y, x, text, cols - x, attr)
    except curses.error:
        pass


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(prog="xmrmine_tui", add_help=False)
    parser.add_argument("--daemon", action="store_true",
                        help="run supervisor daemon (internal)")
    parser.add_argument("--runtime-dir", default=None,
                        help="socket/log directory (internal)")
    parser.add_argument("--probe-running", action="store_true",
                        help="exit 0 if a daemon tracks active programs (internal)")
    parser.add_argument("--initial-name", action="append", default=[])
    parser.add_argument("--initial-bin", action="append", default=[])
    parser.add_argument("--initial-config", action="append", default=[])
    args = parser.parse_args(argv)

    counts = {len(args.initial_name), len(args.initial_bin), len(args.initial_config)}
    if len(counts) > 1:
        parser.error("--initial-name/--initial-bin/--initial-config counts differ")

    try:
        if args.probe_running:
            return 0 if probe_running(args.runtime_dir or runtime_dir()) else 1
        if args.daemon:
            return run_daemon(args.runtime_dir or runtime_dir())
        return run_client(args)
    except KeyboardInterrupt:
        # Last-resort guard for a SIGINT arriving before run_client /
        # run_daemon install their flag-based handlers: never dump a
        # traceback for Ctrl-C. (Inside the TUI, run_client's finally
        # has already restored the terminal by the time this runs.)
        return 130


if __name__ == "__main__":
    sys.exit(main())

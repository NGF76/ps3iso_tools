"""Interactive ps3iso shell with persistent history and saved commands.

Run ``ps3iso`` with no arguments (in a terminal) or ``ps3iso shell`` to start
it.  Every command is appended to a history file and named command shortcuts
can be saved with ``save``.  The shell uses :mod:`readline` when available so
arrow keys recall previous commands.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import uuid
from difflib import get_close_matches
from pathlib import Path
from typing import Dict, List, Optional, Sequence, TextIO

from . import __author__, __version__
from .style import Theme, brand_header, resolve_color_mode, style_help_text

try:  # pragma: no cover - readline is unavailable on some platforms
    import readline
except ImportError:  # pragma: no cover
    readline = None

BUILTINS = {
    "help",
    "?",
    "exit",
    "quit",
    "cd",
    "pwd",
    "ls",
    "clear",
    "history",
    "save",
    "saved",
    "run",
    "forget",
    "delete",
}
CLI_COMMANDS = {"extract", "info", "list", "verify", "version", "shell"}
RESERVED = BUILTINS | CLI_COMMANDS

MAX_HISTORY = 1000
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_ISO_RE = re.compile(r"\.iso(\.\d+)?$", re.IGNORECASE)
_ESCAPE_RE = re.compile(r"([\s\"'`$&|;<>(){}[\]*?!#\\])")

EXTRACT_OPTIONS = [
    "--output",
    "--filesystem",
    "--force",
    "--continue",
    "--jobs",
    "--verify",
    "--dry-run",
    "--keep-partial",
    "--no-times",
    "--symlinks",
    "--ignore-space",
    "--require-ps3",
    "--include",
    "--exclude",
    "--manifest",
    "--verify-manifest",
    "--retries",
    "--skip-errors",
    "--verbose",
    "--no-progress",
    "--json",
    "--color",
]
VERIFY_OPTIONS = [
    "--manifest",
    "--image",
    "--filesystem",
    "--quick",
    "--strict",
    "--jobs",
    "--json",
    "--color",
]
LIST_OPTIONS = ["--filesystem", "--tree", "--flat", "--json", "--color"]
SIMPLE_OPTIONS = ["--filesystem", "--json", "--color"]
FILESYSTEM_VALUES = ["auto", "udf", "iso9660"]
COLOR_VALUES = ["auto", "always", "never"]


def _escape_path(value: str) -> str:
    """Escape a completed path so the shell parser reads it as one word."""

    if os.name == "nt":  # pragma: no cover - Windows quoting rules
        if any(character.isspace() for character in value):
            return '"%s"' % value.replace('"', '\\"')
        return value
    return _ESCAPE_RE.sub(r"\\\1", value)


def _filter_prefix(candidates: Sequence[str], text: str) -> List[str]:
    if not text:
        return list(candidates)
    lowered = text.lower()
    return [item for item in candidates if item.lower().startswith(lowered)]


def _dedupe(items: Sequence[str]) -> List[str]:
    seen = set()
    result: List[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


class ShellError(Exception):
    """A command could not be executed; reported without a traceback."""


class ShellExit(Exception):
    """Raised by ``exit``/``quit`` to leave the shell."""

    def __init__(self, code: int = 0) -> None:
        super().__init__(code)
        self.code = code


def _config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base).expanduser() / "ps3iso"
    return Path.home() / ".config" / "ps3iso"


def _state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    if base:
        return Path(base).expanduser() / "ps3iso"
    return Path.home() / ".local" / "state" / "ps3iso"


def default_commands_path() -> Path:
    return _config_dir() / "commands.json"


def default_history_path() -> Path:
    return _state_dir() / "history"


def _split_tokens(line: str) -> List[str]:
    try:
        if os.name == "nt":  # pragma: no cover - Windows argument rules
            parts = shlex.split(line, posix=False)
            cleaned = []
            for part in parts:
                if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'":
                    part = part[1:-1]
                cleaned.append(part)
            return cleaned
        return shlex.split(line)
    except ValueError as exc:
        raise ShellError("cannot parse command: %s" % exc)


def _join_tokens(tokens: Sequence[str]) -> str:
    if hasattr(shlex, "join"):
        return shlex.join(tokens)
    return " ".join(shlex.quote(token) for token in tokens)


def _expand_token(token: str) -> str:
    """Expand $VARS and a leading ~ like a normal shell would."""

    return os.path.expanduser(os.path.expandvars(token))


class Shell:
    """An interactive command loop with history and named command shortcuts."""

    def __init__(
        self,
        *,
        commands_path: Optional[os.PathLike[str] | str] = None,
        history_path: Optional[os.PathLike[str] | str] = None,
        no_history: bool = False,
        interactive: Optional[bool] = None,
        out: Optional[TextIO] = None,
        err: Optional[TextIO] = None,
        color_mode: str = "auto",
    ) -> None:
        self.out = out if out is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        self.color_mode = resolve_color_mode(color_mode)
        self.theme = Theme.detect(self.out, self.color_mode)
        self.err_theme = Theme.detect(self.err, self.color_mode)
        self.commands_path = Path(
            commands_path if commands_path is not None else default_commands_path()
        )
        self.history_path = Path(
            history_path if history_path is not None else default_history_path()
        )
        self.no_history = no_history
        self.interactive = (
            sys.stdin.isatty() if interactive is None else interactive
        )
        if readline is not None:
            try:
                readline.set_auto_history(False)
            except AttributeError:  # pragma: no cover
                pass
        self.saved: Dict[str, List[str]] = {}
        self.history: List[str] = []
        self._depth = 0
        self._load_commands()
        if not no_history:
            self._load_history()
        if self.interactive:
            self._setup_completion()

    # ------------------------------------------------------------------
    # Entry points
    # ------------------------------------------------------------------

    def run(self) -> int:
        """Run commands from the terminal or from standard input."""

        if self.interactive:
            self._print_banner()
        try:
            while True:
                try:
                    if self.interactive:
                        line = input(self._prompt())
                    else:
                        line = sys.stdin.readline()
                        if line == "":
                            break
                        line = line.rstrip("\r\n")
                except EOFError:
                    break
                except KeyboardInterrupt:
                    if self.interactive:
                        self._print("")
                    continue

                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                try:
                    self.execute(stripped)
                except ShellExit as exc:
                    return exc.code
                except KeyboardInterrupt:
                    self._print("", file=self.err)
                    continue
        finally:
            self._write_history()
        return 0

    def execute(self, line: str) -> int:
        """Execute one command line.  Returns a process-style exit code."""

        line = line.strip()
        if not line or line.startswith("#"):
            return 0
        try:
            tokens = _split_tokens(line)
        except ShellError as exc:
            self._error(str(exc))
            return 2
        if not tokens:
            return 0
        tokens = [_expand_token(token) for token in tokens]
        self._record(line)
        try:
            return self._dispatch(tokens)
        except ShellError as exc:
            self._error(str(exc))
            return 2

    # ------------------------------------------------------------------
    # Command dispatch
    # ------------------------------------------------------------------

    def _dispatch(self, tokens: Sequence[str]) -> int:
        name = tokens[0]
        rest = list(tokens[1:])

        if name in ("exit", "quit"):
            raise ShellExit(0)
        if name in ("help", "?"):
            self._help()
            return 0
        if name == "cd":
            return self._cmd_cd(rest)
        if name == "pwd":
            return self._cmd_pwd()
        if name == "ls":
            return self._cmd_ls(rest)
        if name == "clear":
            return self._cmd_clear()
        if name == "history":
            return self._cmd_history(rest)
        if name == "save":
            return self._cmd_save(rest)
        if name == "saved":
            return self._cmd_saved()
        if name == "run":
            return self._cmd_run(rest)
        if name in ("forget", "delete"):
            return self._cmd_forget(rest)

        if name in self.saved:
            return self._run_saved(name, rest)

        if name in CLI_COMMANDS:
            return self._run_cli([name] + rest)

        if self._looks_like_path(name):
            return self._run_cli(["extract", name] + rest)

        message = "unknown command %r (type help for the command list)" % name
        choices = sorted(set(CLI_COMMANDS) | set(self.saved) | BUILTINS)
        suggestions = get_close_matches(name, choices, n=3, cutoff=0.6)
        if suggestions:
            message += "; did you mean %s?" % " or ".join(
                repr(suggestion) for suggestion in suggestions
            )
        self._error(message)
        return 2

    def _run_cli(self, tokens: Sequence[str]) -> int:
        from . import cli  # imported lazily to avoid a cycle

        args = list(tokens)
        if args and not any(
            token == "--color" or token.startswith("--color=") for token in args
        ):
            args = [args[0], "--color", self.color_mode] + args[1:]
        return cli.main(args)

    def _looks_like_path(self, token: str) -> bool:
        path = Path(token).expanduser()
        if path.exists():
            return True
        if _ISO_RE.search(token):
            return True
        if token.startswith(("~", ".", "/")) or Path(token).is_absolute():
            return True
        return False

    # ------------------------------------------------------------------
    # Built-in commands
    # ------------------------------------------------------------------

    def _cmd_cd(self, args: Sequence[str]) -> int:
        if len(args) > 1:
            raise ShellError("usage: cd [directory]")
        target = Path(args[0]).expanduser() if args else Path.home()
        try:
            os.chdir(target)
        except OSError as exc:
            raise ShellError("cannot change directory to %s: %s" % (target, exc.strerror))
        return 0

    def _cmd_pwd(self) -> int:
        path = str(Path.cwd())
        if self.theme.rich:
            self._print(
                "  %s  %s"
                % (
                    self.theme.violet(self.theme.icon("orbit")),
                    self.theme.info(path),
                )
            )
        else:
            self._print(path)
        return 0

    def _cmd_ls(self, args: Sequence[str]) -> int:
        if len(args) > 1:
            raise ShellError("usage: ls [directory]")
        target = Path(args[0]).expanduser() if args else Path(".")
        try:
            with os.scandir(target) as iterator:
                entries = sorted(
                    iterator,
                    key=lambda entry: (not entry.is_dir(), entry.name.lower()),
                )
        except OSError as exc:
            raise ShellError("cannot list %s: %s" % (target, exc.strerror))
        theme = self.theme
        for entry in entries:
            if entry.is_dir():
                name = entry.name + "/"
                if theme.rich:
                    self._print(
                        "%s %s"
                        % (
                            theme.violet(theme.icon("gate")),
                            theme.accent(name),
                        )
                    )
                else:
                    self._print(name)
            elif entry.is_symlink():
                try:
                    link = os.readlink(entry.path)
                except OSError:
                    link = "?"
                if theme.rich:
                    self._print(
                        "%s %s%s%s"
                        % (
                            theme.magenta(theme.icon("orbit")),
                            theme.magenta(entry.name),
                            theme.dim(" -> "),
                            theme.info(link),
                        )
                    )
                else:
                    self._print("%s -> %s" % (entry.name, link))
            else:
                if theme.rich:
                    self._print(
                        "%s %s" % (theme.muted(theme.icon("spark")), entry.name)
                    )
                else:
                    self._print(entry.name)
        return 0

    def _cmd_clear(self) -> int:
        if self.interactive:
            self._print("\033[2J\033[H", end="")
        return 0

    def _cmd_history(self, args: Sequence[str]) -> int:
        if args and args[0] == "clear":
            self.history.clear()
            if readline is not None:
                try:
                    readline.clear_history()
                except AttributeError:  # pragma: no cover
                    pass
            self._write_history()
            self._print("History cleared.")
            return 0
        if args and args[0] == "export":
            if len(args) != 2:
                raise ShellError("usage: history export <file>")
            target = Path(args[1]).expanduser()
            try:
                target.write_text(
                    "".join(line + "\n" for line in self.history),
                    encoding="utf-8",
                )
            except OSError as exc:
                raise ShellError("cannot write %s: %s" % (target, exc))
            self._print("Wrote %d command(s) to %s" % (len(self.history), target))
            return 0
        if len(args) > 1:
            raise ShellError("usage: history [N | clear | export <file>]")

        if not self.history:
            self._print("No commands in history yet.")
            return 0
        count = len(self.history)
        if args:
            try:
                count = int(args[0])
            except ValueError:
                raise ShellError("history count must be a number")
            if count <= 0:
                raise ShellError("history count must be positive")
        start = max(0, len(self.history) - count)
        for index, line in enumerate(self.history[start:], start=start + 1):
            number = "%5d" % index
            if self.theme.rich:
                self._print(
                    "  %s  %s  %s"
                    % (
                        self.theme.muted(self.theme.icon("spark")),
                        self.theme.violet(number),
                        self.theme.starlight(line),
                    )
                )
            else:
                self._print("%s  %s" % (number, line))
        return 0

    def _cmd_save(self, args: Sequence[str]) -> int:
        force = False
        if args and args[0] == "--force":
            force = True
            args = args[1:]
        if len(args) < 2:
            raise ShellError("usage: save [--force] <name> <command ...>")
        name = args[0]
        if not _NAME_RE.match(name):
            raise ShellError(
                "command name may only contain letters, numbers, '.', '_' and '-'"
            )
        if name in RESERVED:
            raise ShellError("%r is a built-in command name; choose another" % name)
        if name in self.saved and not force:
            raise ShellError(
                "%r is already saved; use 'save --force %s ...' to replace it"
                % (name, name)
            )
        self.saved[name] = list(args[1:])
        self._write_commands()
        self._print("Saved %s: %s" % (name, _join_tokens(args[1:])))
        self._print("Run it with %r or %r." % (name, "run " + name))
        return 0

    def _cmd_saved(self) -> int:
        if not self.saved:
            self._print(
                "No saved commands yet.  Example:\n"
                "  save blur extract \"$HOME/Desktop/Blur (USA) (EnFr)\""
            )
            return 0
        width = max(len(name) for name in self.saved)
        for name in sorted(self.saved, key=str.lower):
            label = "%-*s" % (width, name)
            if self.theme.rich:
                self._print(
                    "  %s  %s  %s"
                    % (
                        self.theme.violet(self.theme.icon("spark")),
                        self.theme.accent(label),
                        self.theme.starlight(
                            _join_tokens(self.saved[name])
                        ),
                    )
                )
            else:
                self._print("%s  %s" % (label, _join_tokens(self.saved[name])))
        return 0

    def _cmd_run(self, args: Sequence[str]) -> int:
        if not args:
            raise ShellError("usage: run <name> [extra arguments ...]")
        name = args[0]
        if name not in self.saved:
            raise ShellError("no saved command named %r" % name)
        return self._run_saved(name, list(args[1:]))

    def _run_saved(self, name: str, extra: Sequence[str]) -> int:
        if self._depth >= 10:
            raise ShellError(
                "saved command recursion limit reached while running %r" % name
            )
        self._depth += 1
        try:
            return self._dispatch(list(self.saved[name]) + list(extra))
        finally:
            self._depth -= 1

    def _cmd_forget(self, args: Sequence[str]) -> int:
        if len(args) != 1:
            raise ShellError("usage: forget <name>")
        name = args[0]
        if name not in self.saved:
            raise ShellError("no saved command named %r" % name)
        del self.saved[name]
        self._write_commands()
        self._print("Forgot %s." % name)
        return 0

    # ------------------------------------------------------------------
    # History and saved command storage
    # ------------------------------------------------------------------

    def _record(self, line: str) -> None:
        if self.no_history:
            return
        if self.history and self.history[-1] == line:
            return
        self.history.append(line)
        if len(self.history) > MAX_HISTORY:
            del self.history[: len(self.history) - MAX_HISTORY]
        if readline is not None and self.interactive:
            try:
                readline.add_history(line)
            except AttributeError:  # pragma: no cover
                pass
        self._write_history()

    def _load_history(self) -> None:
        try:
            text = self.history_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        self.history = [line for line in text.splitlines() if line.strip()]
        if len(self.history) > MAX_HISTORY:
            self.history = self.history[-MAX_HISTORY:]
        if readline is not None and self.interactive:
            try:
                readline.set_auto_history(False)
                for line in self.history:
                    readline.add_history(line)
            except AttributeError:  # pragma: no cover
                pass

    def _write_history(self) -> None:
        if self.no_history:
            return
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(
                self.history_path,
                "".join(line + "\n" for line in self.history),
            )
        except OSError:
            pass

    def _load_commands(self) -> None:
        try:
            text = self.commands_path.read_text(encoding="utf-8")
        except OSError:
            return
        try:
            raw = json.loads(text)
        except ValueError:
            self._error("ignoring unreadable saved commands: %s" % self.commands_path)
            return
        if not isinstance(raw, dict):
            self._error("ignoring unreadable saved commands: %s" % self.commands_path)
            return
        for name, value in raw.items():
            if (
                isinstance(name, str)
                and _NAME_RE.match(name)
                and name not in RESERVED
                and isinstance(value, list)
                and all(isinstance(token, str) for token in value)
                and value
            ):
                self.saved[name] = list(value)

    def _write_commands(self) -> None:
        try:
            self.commands_path.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(
                self.commands_path,
                json.dumps(self.saved, indent=2, ensure_ascii=False) + "\n",
            )
        except OSError as exc:
            raise ShellError("cannot save commands to %s: %s" % (self.commands_path, exc))

    def _atomic_write(self, target: Path, text: str) -> None:
        temporary = target.with_name(
            ".%s.%s.tmp" % (target.name, uuid.uuid4().hex[:10])
        )
        try:
            fd = os.open(
                str(temporary),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(str(temporary), str(target))
        except BaseException:
            try:
                os.remove(str(temporary))
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------
    # Presentation
    # ------------------------------------------------------------------

    def _print_banner(self) -> None:
        theme = self.theme
        if theme.rich:
            self._print(
                brand_header(
                    theme,
                    __version__,
                    __author__,
                    "Interactive PS3 ISO shell",
                    width=54,
                )
            )
            self._print("")
            self._print(
                "  %s  %s"
                % (
                    theme.magenta(theme.icon("orbit")),
                    theme.gradient("ORBIT CONTROLS", bold=True),
                )
            )
            hints = (
                ("Tab", "Complete commands, options and paths"),
                ("Ctrl+R", "Search command history"),
                ("help", "Show commands"),
                ("saved", "List saved commands"),
                ("exit", "Leave the shell"),
            )
            for index, (key, description) in enumerate(hints):
                last = index == len(hints) - 1
                if theme.unicode:
                    branch = "└─" if last else "├─"
                else:
                    branch = "`--" if last else "|--"
                self._print(
                    "  %s %s  %s  %s"
                    % (
                        theme.violet(branch),
                        theme.magenta(theme.icon("spark")),
                        theme.accent(key.ljust(8)),
                        description,
                    )
                )
            self._print("")
            return
        self._print("ps3iso %s (developed by %s)" % (__version__, __author__))
        self._print(
            "Interactive PS3 ISO shell. Tab completes commands, saved names,\n"
            "options and paths; Ctrl+R searches history. Type help or exit."
        )
        self._print("")

    def _prompt(self) -> str:
        home = Path.home()
        cwd = Path.cwd()
        try:
            relative = cwd.relative_to(home)
            label = "~" if str(relative) == "." else "~/" + str(relative)
        except ValueError:
            label = str(cwd)
        if len(label) > 34:
            label = "..." + label[-31:]
        if not self.theme.color:
            return "ps3iso [%s]> " % label

        def wrap(text: str) -> str:
            # readline needs non-printing markers so colors do not affect
            # cursor position and line editing.
            if readline is not None:
                return "\001" + text + "\002"
            return text

        return "%s %s %s%s%s %s " % (
            wrap(self.theme.magenta(self.theme.icon("orbit") or "*")),
            wrap(self.theme.gradient("ps3iso", bold=True)),
            wrap(self.theme.violet("[")),
            wrap(self.theme.info(label)),
            wrap(self.theme.violet("]")),
            wrap(self.theme.accent(self.theme.icon("arrow") or ">")),
        )

    # ------------------------------------------------------------------
    # Tab completion
    # ------------------------------------------------------------------

    def _setup_completion(self) -> None:
        if readline is None:
            return
        readline.set_completer(self._complete)
        readline.set_completer_delims(" \t\n\"'")
        doc = getattr(readline, "__doc__", "") or ""
        if "libedit" in doc:  # macOS and BSD
            readline.parse_and_bind("bind ^I rl_complete")
        else:
            readline.parse_and_bind("tab: complete")

    def _complete(self, text: str, state: int) -> Optional[str]:
        if state == 0:
            try:
                line = readline.get_line_buffer()
                begin = readline.get_begidx()
                before = line[:begin]
                try:
                    words = shlex.split(before)
                except ValueError:
                    words = before.split()
                self._completions = self._completions_for(words, text)
            except Exception:
                self._completions = []
        if state < len(self._completions):
            return self._completions[state]
        return None

    def _completions_for(
        self, words: Sequence[str], text: str
    ) -> List[str]:
        context = list(words)
        if context and context[0] in self.saved:
            context = list(self.saved[context[0]]) + context[1:]
        position = len(context)
        first = context[0] if context else None

        if position == 0:
            if text and self._looks_like_path(text):
                return self._path_completions(text)
            candidates = (
                sorted(CLI_COMMANDS)
                + sorted(self.saved, key=str.lower)
                + sorted(BUILTINS)
            )
            return _dedupe(_filter_prefix(candidates, text))

        if first in ("run", "forget", "delete"):
            if position != 1:
                return []
            return _filter_prefix(sorted(self.saved, key=str.lower), text)

        if first == "history":
            if position != 1:
                return []
            return _filter_prefix(["clear", "export"], text)

        if first == "save":
            if position == 1:
                return []
            if position == 2:
                return _filter_prefix(
                    sorted(CLI_COMMANDS) + sorted(BUILTINS), text
                )
            return self._cli_completions(context[1], context[2:], text)

        if first == "cd":
            return self._path_completions(text, dirs_only=True)

        if first == "ls":
            return self._path_completions(text)

        if first in CLI_COMMANDS:
            return self._cli_completions(str(first), context[1:], text)

        if first is not None and self._looks_like_path(str(first)):
            return self._cli_completions("extract", context[1:], text)

        return []

    def _cli_completions(
        self, command: str, args: Sequence[str], text: str
    ) -> List[str]:
        if args and args[-1] == "--filesystem":
            return _filter_prefix(FILESYSTEM_VALUES, text)
        if args and args[-1] == "--color":
            return _filter_prefix(COLOR_VALUES, text)
        if args and args[-1] in ("--include", "--exclude"):
            return []
        if args and args[-1] in (
            "--manifest",
            "--verify-manifest",
            "--image",
            "-i",
        ):
            return self._path_completions(text)
        if text.startswith("-"):
            if command == "extract":
                options = EXTRACT_OPTIONS
            elif command == "verify":
                options = VERIFY_OPTIONS
            elif command == "list":
                options = LIST_OPTIONS
            else:
                options = SIMPLE_OPTIONS
            return _filter_prefix(options, text)
        if command == "extract" and args and args[-1] in ("-o", "--output"):
            return self._path_completions(text, dirs_only=True)
        return self._path_completions(text)

    def _path_completions(
        self, text: str, *, dirs_only: bool = False
    ) -> List[str]:
        expanded = os.path.expanduser(os.path.expandvars(text))
        if expanded.endswith(os.sep):
            directory, base = expanded, ""
        else:
            directory, base = os.path.split(expanded)
        search = directory or "."
        try:
            names = os.listdir(search)
        except OSError:
            return []

        home = str(Path.home())
        results: List[str] = []
        for name in names:
            if not name.lower().startswith(base.lower()):
                continue
            if not base and name.startswith("."):
                continue
            full = os.path.join(directory, name) if directory else name
            is_dir = os.path.isdir(full)
            if dirs_only and not is_dir:
                continue
            shown = full
            if text.startswith("~") and os.path.isabs(full):
                if full == home:
                    shown = "~"
                elif full.startswith(home + os.sep):
                    shown = "~" + full[len(home):]
            value = _escape_path(shown)
            if is_dir and not value.endswith(os.sep):
                value += os.sep
            results.append(value)
        return sorted(set(results), key=str.lower)

    def _help(self) -> None:
        text = (
            "Commands:\n"
            "  <path>                       Extract an ISO file or game folder\n"
            "  extract <path> [options]     Extract (same options as the CLI)\n"
            "  info <path>                  Show image details\n"
            "  list <path> [--tree]         List image contents\n"
            "  verify [dir]                 Verify against the ISO in/next to it\n"
            "  verify <dir> --manifest F    Check an extracted folder\n"
            "  verify <dir> --image ISO     Verify directly against the image\n"
            "\n"
            "Navigation:\n"
            "  cd [dir]   pwd   ls [dir]   clear\n"
            "\n"
            "Saved commands:\n"
            "  save <name> <command>        Save a command, e.g.\n"
            "                                 save blur extract ~/Desktop/Blur\n"
            "  saved                        List saved commands\n"
            "  run <name> [args ...]        Run a saved command\n"
            "  forget <name>                Delete a saved command\n"
            "\n"
            "History:\n"
            "  history [N]                  Show recent commands\n"
            "  history export <file>        Write history to a file\n"
            "  history clear                Delete history\n"
            "\n"
            "Session:\n"
            "  help / ? / exit / quit       Show this help or leave the shell\n"
            "\n"
            "Tab completes commands, saved names, options and file paths.\n"
            "Ctrl+R searches history. Typing a saved command name also runs it.\n"
            "\n"
            "Files:\n"
            "  history                      %s\n"
            "  saved commands               %s"
            % (self.history_path, self.commands_path)
        )
        self._print(style_help_text(text, self.theme))

    def _error(self, message: str) -> None:
        if self.err_theme.rich:
            self._print(
                "  %s %s %s"
                % (
                    self.err_theme.error(self.err_theme.icon("fail")),
                    self.err_theme.error("error:"),
                    message,
                ),
                file=self.err,
            )
            return
        prefix = "ps3iso: %s" % (
            self.err_theme.error("error:")
            if self.err_theme.color
            else "error:"
        )
        self._print("%s %s" % (prefix, message), file=self.err)

    def _print(self, message: str = "", *, end: str = "\n", file: Optional[TextIO] = None) -> None:
        target = file if file is not None else self.out
        try:
            target.write(message + end)
            target.flush()
        except OSError:
            pass


def main(no_history: bool = False, color_mode: str = "auto") -> int:
    """Convenience entry point used by the CLI."""

    shell = Shell(no_history=no_history, color_mode=color_mode)
    try:
        return shell.run()
    except ShellExit as exc:
        return exc.code

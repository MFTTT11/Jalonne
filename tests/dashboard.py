"""Noninteractive dashboard tests. All Git state is synthetic and local."""
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import struct
import subprocess as sp
import sys
import tempfile
import termios

BIN = Path(sys.argv[1]).resolve()
NOTE = "PRIVATE_NOTE_MARKER"
if not __debug__:
    raise RuntimeError("Run with Python assertions enabled")


def run(cwd, *args, code=0, **extra):
    # Background maintenance must not outlive setup and change a later byte snapshot.
    argv = ["git", "-c", "maintenance.auto=false", *args[1:]] if args[0] == "git" else args
    result = sp.run(argv, cwd=cwd, env={**env, **extra}, stdin=sp.DEVNULL,
                    capture_output=True, timeout=10)
    assert result.returncode == code, (args, result.returncode, result.stderr)
    return result


def dashboard(cwd, *args, **extra):
    proc = run(cwd, BIN, *args, GIT_TRACE2_EVENT=str(trace), **extra)
    assert not proc.stderr, proc.stderr
    assert b"\x1b" not in proc.stdout
    assert NOTE.encode() not in proc.stdout
    if "--json" in args:
        data = json.loads(proc.stdout)
        assert data["schema"] == 1
        assert all("note" not in s for s in data["sessions"])
        assert data["current"] is None or "note" not in data["current"]
        return data
    assert b"JALONNE" in proc.stdout
    return proc.stdout


def snapshot():
    return {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}


def terminal_lines(cwd, columns, code=0, **extra):
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
        proc = sp.run([BIN, "--plain"], cwd=cwd, env={**env, "GIT_TRACE2_EVENT": str(trace), **extra},
                      stdin=sp.DEVNULL, stdout=slave, stderr=sp.PIPE, timeout=10)
        assert proc.returncode == code and not proc.stderr, proc.stderr
        data = b""
        while select.select([master], [], [], 0.2)[0]:
            data += os.read(master, 8192)
        return data.decode().splitlines()
    finally:
        os.close(master)
        os.close(slave)


def checksum(data):
    """FNV-1a, 32 bits, as at the end of the history file."""
    value = 0x811C9DC5
    for byte in data:
        value = (value ^ byte) * 0x01000193 % 2**32
    return struct.pack(">I", value)


with tempfile.TemporaryDirectory(prefix="jarvis-dashboard-") as directory:
    tmp = Path(directory).resolve()
    home, trace = tmp / "home", tmp / "git-events"
    home.mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=str(home), TERM="xterm-256color",
               XDG_STATE_HOME=str(home / "state"), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CEILING_DIRECTORIES=str(tmp), GIT_CONFIG_NOSYSTEM="1",
               GIT_ALLOW_PROTOCOL="file", GIT_AUTHOR_NAME="Fixture",
               GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_NAME="Fixture",
               GIT_COMMITTER_EMAIL="test@example.invalid")

    for prefix in ((), ("dashboard",)):
        assert b"--offline" in dashboard(home, *prefix)
        dashboard(home, *prefix, "--plain")
        data = dashboard(home, *prefix, "--json")
        assert data["sessions"] == [] and data["current"] is None
    help_text = run(home, BIN, "dashboard", "--help").stdout.decode()
    for hint in ("j/k move", "Enter open", "c committed paths", "s sweep",
                 "f filter alerts", "d departure check", "r reload", "q quit"):
        assert hint in help_text, (hint, help_text)
    needs_terminal = "Interactive mode needs a terminal. See j dashboard --help.\n"
    unknown = "Invalid arguments: unknown option. See j dashboard --help.\n"
    one_option = "Invalid arguments: use only one option. See j dashboard --help.\n"
    for args, message in (
            (("-i",), needs_terminal), (("dashboard", "--interactive"), needs_terminal),
            (("dashboard", "--jsn"), unknown), (("dashboard", ""), unknown),
            (("--json", "--plain"), one_option), (("--plain", "--plain"), one_option),
            (("-i", "--json"), one_option), (("dashboard", "--help", "--json"), one_option)):
        refused = run(home, BIN, *args, code=64)
        assert not refused.stdout and refused.stderr.decode() == message, (args, refused.stderr)
    assert not list(home.iterdir()), "dashboard initialized an empty home"

    repo = home / "example"
    run(home, "git", "init", "-b", "main", repo)
    run(repo, "git", "remote", "add", "origin", tmp / "unavailable.git")
    tracked = repo / "source"
    tracked.write_text("initial")
    run(repo, "git", "add", ".")
    run(repo, "git", "commit", "-m", "baseline")
    head = run(repo, "git", "rev-parse", "HEAD").stdout.decode().strip()
    run(repo, BIN, "pause", NOTE)
    tracked.write_text("staged")
    run(repo, "git", "add", "source")
    tracked.write_text("modified")
    (repo / "extra").write_text("untracked")
    before = snapshot()
    for prefix in ((), ("dashboard",)):
        dashboard(repo, *prefix, NO_COLOR="1")
        dashboard(repo, *prefix, "--plain")
        data = dashboard(repo, *prefix, "--json")
        current = data["current"]
        assert (current["root"], current["head"], current["branch"]) == (str(repo), head, "main")
        assert len(data["sessions"]) == 1
        saved = data["sessions"][0]
        assert saved["root"] == str(repo)
        for key in ("staged", "modified", "untracked"):
            assert current[key] == 1 and saved[key] == 0
    outside = dashboard(home, "--json")
    assert outside["current"] is None and outside["sessions"] == [saved]
    assert snapshot() == before, "dashboard changed repository or saved history"

    # A repository that Git cannot inspect is not the same as no repository.
    nested = repo / "nested"
    nested.mkdir()
    ref, config = repo / ".git/refs/heads/main", repo / ".git/config"
    marker = repo / ".git/HEAD"
    cases = [(None, {"PATH": str(tmp / "missing")}),
             (None, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}),
             (ref, {}), (config, {}), (marker, {}), (ref, {}, "1" * 40 + "\n")]
    for path, extra, *content in cases:
        intact = path and path.read_bytes()
        if path:
            path.write_text(content[0] if content else "[garbage\n")
        for cwd in (repo, nested):
            for args in ((), ("--plain",), ("dashboard", "--plain")):
                text = dashboard(cwd, *args, code=2, **extra)
                assert b"Git worktree unavailable" in text and b"nspection failed" in text
                assert b"j doctor" in text and b"No active Git worktree" not in text, text
            data = dashboard(cwd, "--json", code=2, **extra)
            assert data["repository_unreadable"] is True and data["history_available"] is True
            assert data["current"] is None and data["cached_upstream"] is None
            assert data["sessions"] == [saved]
        if path:
            path.write_bytes(intact)
    assert dashboard(repo, "--json")["repository_unreadable"] is False
    dashboard(home, "--json", code=2, GIT_DIR=str(tmp / "missing"))

    # Unknown edit counts are never clean, but the repository itself is readable.
    index = repo / ".git/index"
    (repo / ".git/info/attributes").write_text("* filter=x\n")
    for path, content in ((index, b"garbage"),
                          (config, config.read_bytes() + b'[filter "x"]\n\tclean = cat\n')):
        intact = path.read_bytes()
        path.write_bytes(content)
        text = dashboard(repo, "--plain")
        assert b"changes unknown (" in text and b"clean worktree" not in text, text
        data = dashboard(repo, "--json")
        assert data["repository_unreadable"] is False and data["current"]["head"] == head
        assert all(data["current"][key] == -1 for key in ("staged", "modified", "untracked"))
        path.write_bytes(intact)

    # A new repository has no commit and is healthy.
    unborn = home / "unborn"
    run(home, "git", "init", "-b", "main", unborn)
    assert b"unborn" in dashboard(unborn, "--plain")
    data = dashboard(unborn, "--json")
    assert data["current"]["head"] == "" and data["repository_unreadable"] is False

    # Without a worktree, the output and exit code stay normal, even without Git.
    bare, stray = home / "bare.git", home / "stray"
    run(home, "git", "init", "--bare", bare)
    (stray / ".git").mkdir(parents=True)
    ref.write_text("garbage\n")
    for cwd, extra in ((home, {}), (home, {"PATH": str(tmp / "missing")}), (bare, {}),
                       (repo / ".git", {}), (stray, {}),
                       (nested, {"GIT_CEILING_DIRECTORIES": str(repo)})):
        text = dashboard(cwd, "--plain", **extra)
        assert b"No active Git worktree" in text and b"unavailable" not in text, (cwd, text)
        data = dashboard(cwd, "--json", **extra)
        assert data["current"] is None and data["repository_unreadable"] is False, (cwd, data)
    # Git resolves no link after an empty entry, so this ceiling does not stop it.
    # It finds a repository it cannot open and names no root.
    alias, intact = home / "alias", config.read_bytes()
    alias.symlink_to(repo)
    config.write_bytes(b"[broken")
    dashboard(nested, "--json", GIT_CEILING_DIRECTORIES=str(alias))
    data = dashboard(nested, "--json", code=2, GIT_CEILING_DIRECTORIES=f":{alias}")
    assert data["repository_unreadable"] is True, data
    alias.unlink()
    config.write_bytes(intact)
    ref.write_text(head + "\n")

    # core.bare hides an ordinary checkout, alone or beside core.worktree. Send the
    # user to doctor, also from resume. Inside .git, nothing is hidden.
    flagged = home / "flagged"
    run(home, "git", "init", "-b", "main", flagged)
    run(flagged, "git", "commit", "--allow-empty", "-m", "baseline")
    run(flagged, BIN, "pause")
    (flagged / "below").mkdir()
    for key, value in (("core.bare", "true"), ("core.worktree", str(repo))):
        run(flagged, "git", "config", key, value)
        for cwd in (flagged, flagged / "below"):
            text = dashboard(cwd, "--plain", code=2)
            assert b"Git worktree unavailable" in text and b"j doctor" in text, text
            assert b"cd to your" not in text and b"j resume 1" not in text, text
            data = dashboard(cwd, "--json", code=2)
            assert data["repository_unreadable"] is True and data["current"] is None
        assert dashboard(flagged / ".git", "--json")["repository_unreadable"] is False
        resumed = run(home, BIN, "resume", "1", code=2).stdout
        assert b"Saved worktree unavailable.\nNext     Run j doctor in that" in resumed, resumed

    # Only a complete answer shows that no checkout is hidden.
    layout, shim = home / "layout", home / "shim"
    run(home, "git", "clone", "-q", "--bare", repo, layout / ".bare")
    (layout / ".git").write_text("gitdir: ./.bare\n")
    assert dashboard(layout, "--json")["repository_unreadable"] is False
    shim.mkdir()
    for body, cause, extra in (("kill -9 $$", b"Git was killed", {}),
                               ("exec sleep 30", b"Git timed out",
                                {"JALONNE_GIT_TIMEOUT": "2"}),
                               ("exit 128", b"nspection failed", {})):
        (shim / "git").write_text(
            '#!/bin/sh\ncase " $* " in *" --is-inside-git-dir --absolute-git-dir "*) '
            f'{body} ;; esac\nexec {shlex.quote(shutil.which("git"))} "$@"\n')
        (shim / "git").chmod(0o700)
        extra["PATH"] = f"{shim}{os.pathsep}{env['PATH']}"
        text = dashboard(layout, "--plain", code=2, **extra)
        assert b"Git worktree unavailable" in text and cause in text, text
        assert dashboard(layout, "--json", code=2, **extra)["repository_unreadable"] is True

    # A saved status is history: head its column, without opening the saved project.
    gone = home / "gone"
    run(home, "git", "init", "-b", "main", gone)
    run(gone, BIN, "pause")
    shutil.rmtree(gone)
    for columns in (38, 62, 92):
        lines = terminal_lines(home, columns)
        heading = next(line for line in lines if "RECENT" in line)
        row = next(line for line in lines if " gone " in line)
        assert heading.index("at pause") == row.index("clean"), (columns, heading, row)
        assert max(len(heading), len(row)) < columns, (columns, heading, row)

    # A pause from another year must not look recent. The local year decides, so take
    # moments near midnight in a zone where UTC still has the year before.
    db = home / "state/jarvis/sessions.v1"
    healthy = db.read_bytes()
    zone = timezone(timedelta(hours=5))
    saved = json.loads(run(home, BIN, "--json").stdout)["sessions"][0]["saved"]
    year = datetime.now(zone).year
    for moment, shown in ((datetime(year, 1, 1, 0, 30), "01-01 00:30"),
                          (datetime(year - 1, 12, 31, 23, 30), f"{year - 1}-12-31"),
                          (datetime(year + 1, 1, 1, 0, 30), f"{year + 1}-01-01"),
                          (datetime(1970, 1, 2), "1970-01-02"), (None, "unknown")):
        stamp = int(moment.replace(tzinfo=zone).timestamp()) if moment else 2**62
        data = healthy[:-4].replace(struct.pack(">Q", saved), struct.pack(">Q", stamp), 1)
        db.write_bytes(data + checksum(data))
        for columns in (62, 92):
            lines = terminal_lines(home, columns, TZ="TST-5")
            row = next(line for line in lines if " gone " in line)
            assert row.split("clean")[1].strip() == shown and len(row) < columns, (columns, row)
    db.write_bytes(healthy)

    # Unreadable history names its cause and a command that explains it. Never
    # suggest a pause, which would fail.
    unset = {"HOME": "", "XDG_STATE_HOME": ""}
    for contents, mode, extra, kind, wide, narrow in (
            (healthy[:-3], 0o600, {}, "history_damaged", "damaged or incompatible", "history damaged"),
            (healthy, 0o644, {}, "state_unsafe", "Check permissions", "permissions"),
            (healthy, 0o600, unset, "state_location", "state location", "state location")):
        db.write_bytes(contents)
        db.chmod(mode)
        for cwd in (repo, unborn, home):
            for columns in (38, 53, 54, 92):
                lines = terminal_lines(cwd, columns, code=2, **extra)
                recent = next(line for line in lines if "RECENT" in line)
                following = next(line for line in lines if "NEXT" in line)
                assert (wide if columns >= 54 else narrow) in recent, (kind, columns, recent)
                assert ("ermission" in recent) == (kind == "state_unsafe"), recent
                assert "j recent" in following, (kind, columns, following)
                assert not any("j pause" in line for line in lines), lines
                assert max(len(recent), len(following)) < columns, (columns, recent, following)
        data = json.loads(run(repo, BIN, "--json", code=2, **extra).stdout)
        assert data["sessions"] is None and data["error_code"] == kind
    db.write_bytes(healthy)
    db.chmod(0o600)

    # A push still writes the cached copy of an excluded branch, but no fetch updates it.
    server, clone = home / "server.git", home / "clone"
    run(home, "git", "init", "-q", "--bare", "-b", "main", server)
    run(repo, "git", "push", "-q", server, "main")
    run(home, "git", "clone", "-q", server, clone)
    calls, log = home / "calls", home / "calls-log"
    calls.mkdir()
    (calls / "git").write_text(
        f'#!/bin/sh\necho "$*" >> {shlex.quote(str(log))}\n'
        'if [ "$FAULT" ]; then case "$*" in *"$FAULT"*) kill -9 $$ ;; esac; fi\n'
        f'exec {shlex.quote(shutil.which("git"))} "$@"\n')
    (calls / "git").chmod(0o700)
    counted = {"PATH": f"{calls}{os.pathsep}{env['PATH']}"}

    def cached(**extra):
        lines = dashboard(clone, "--plain", **counted, **extra).decode().splitlines()
        rows = {line.split()[0]: line[12:].strip() for line in lines if line.strip()}
        return rows["CACHED"], rows["NEXT"], dashboard(clone, "--json", **counted, **extra)

    def interactive(columns):
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
            with sp.Popen([BIN, "-i"], cwd=clone, env=env, stdin=slave, stdout=slave,
                          stderr=slave) as proc:
                try:
                    data = b""
                    while b"q quit" not in data:
                        assert select.select([master], [], [], 10)[0], data
                        data += os.read(master, 8192)
                    os.write(master, b"q")
                    assert proc.wait(timeout=10) == 0
                finally:
                    if proc.poll() is None:
                        proc.kill()
            return data.decode()
        finally:
            os.close(master)
            os.close(slave)

    LEFT_OUT, SHORT = "Upstream left out by the fetch settings", "Upstream not fetched"
    level = {"ahead": 0, "behind": 0}
    log.write_text("")
    assert cached()[0] == "0 ahead   0 behind"
    assert len(log.read_text().splitlines()) == 2 * 9, "one more Git process in an ordinary clone"
    for rule, branch in (("^refs/heads/wip", "wip"), ("^refs/heads/draft/*", "draft/a")):
        run(clone, "git", "config", "--add", "remote.origin.fetch", rule)
        run(clone, "git", "switch", "-q", "-c", branch, "main")
        run(clone, "git", "commit", "-q", "--allow-empty", "-m", "work")
        run(clone, "git", "push", "-q", "-u", "origin", branch)
        run(server, "git", "update-ref", "-d", f"refs/heads/{branch}")
        run(clone, "git", "fetch", "-q", "--prune")
        text, following, data = cached()
        assert (text, following) == (LEFT_OUT, "j departure"), (rule, text, following)
        assert data["cached_upstream"] is None and data["current"]["branch"] == branch, data
        for columns, shown in ((38, SHORT), (52, SHORT), (53, LEFT_OUT), (92, LEFT_OUT)):
            lines = terminal_lines(clone, columns)
            assert any(line == f"  CACHED    {shown}" for line in lines), (columns, lines)
            assert max(map(len, lines)) <= columns, (columns, lines)
        for columns, shown in ((38, SHORT), (92, LEFT_OUT)):
            screen = interactive(columns)
            assert shown in screen and " ahead" not in screen, screen
        # A setting or an upstream that cannot be read must not bring the counts back.
        for fault in ("for-each-ref", ".mirror$", "(remote|merge)"):
            text, following, data = cached(FAULT=fault)
            assert text == "Upstream unknown   Git was killed", (fault, text)
            assert following == "j doctor" and data["cached_upstream"] is None, (fault, data)
        # Without the reply of the scan, ask for the settings again.
        assert cached(FAULT="clean|process")[0] == LEFT_OUT
    # Another branch keeps its counts.
    run(clone, "git", "switch", "-q", "main")
    text, _, data = cached()
    assert text == "0 ahead   0 behind" and data["cached_upstream"] == level, (text, data)
    run(clone, "git", "config", "--unset-all", "remote.origin.fetch", "^\\^")
    assert cached(FAULT="clean|process")[2]["cached_upstream"] == level

    # A clean project paused without a note must not suggest reading a note at either width.
    def next_text(cwd):
        lines = dashboard(cwd, "--plain").decode().splitlines()
        return next(line[12:].strip() for line in lines if line.strip().startswith("NEXT "))

    run(clone, BIN, "pause")
    assert next_text(clone) == "j resume 1", next_text(clone)
    narrow_empty = terminal_lines(clone, 44)
    assert any(line == "  NEXT      j resume 1" for line in narrow_empty), narrow_empty

    # With a saved note, both widths keep the note hint.
    run(clone, BIN, "pause", "Finish docs")
    assert next_text(clone) == "j resume 1   /   read note", next_text(clone)
    narrow_noted = terminal_lines(clone, 44)
    assert any(line == "  NEXT      j resume 1  /  note" for line in narrow_noted), narrow_noted

    # A changed revision is still named first even when a saved note is present.
    run(clone, "git", "commit", "-q", "--allow-empty", "-m", "advance")
    run(clone, "git", "push", "-q", "origin", "main")
    assert next_text(clone) == "j resume 1   /   revision changed", next_text(clone)
    narrow_changed = terminal_lines(clone, 44)
    assert any(line == "  NEXT      j resume 1  /  changed" for line in narrow_changed), narrow_changed

    # Trace the synthetic dashboard commands only. A blocked request is also a failure.
    names = {event["name"] for event in map(json.loads, trace.read_text().splitlines())
             if event["event"] == "cmd_name"}
    assert "status" in names
    assert not names.intersection({"fetch", "push", "pull", "ls-remote", "clone"}), names
    print("ok dashboard text, JSON, privacy, offline mode and worktree integrity")

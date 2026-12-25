"""Workspace integration tests with isolated local Git repositories and state."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess as sp
import sys
import tempfile
import time

BIN = Path(sys.argv[1]).resolve()
if not __debug__:
    raise RuntimeError("Run with Python assertions enabled")


def run(cwd, *argv, code=0):
    proc = sp.run(argv, cwd=cwd, env=env, capture_output=True, timeout=30)
    assert proc.returncode == code, (argv, proc.returncode, proc.stderr)
    return proc.stdout


def git(cwd, *args):
    # Background maintenance must not outlive setup and change a later byte snapshot.
    return run(cwd, "git", "-c", "maintenance.auto=false", *args).decode().strip()


def report(*args, cwd=None, code=0):
    data = json.loads(run(cwd or home, BIN, *args, "--json", code=code))
    assert data["schema"] == 1
    return data


def files(root):
    # Cover the index, refs and worktree contents, including previously absent files.
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


with tempfile.TemporaryDirectory(prefix="jarvis-workspace-") as directory:
    home = Path(directory).resolve()
    state = home / "state" / "jarvis"
    db = state / "sessions.v1"
    env = dict(PATH=os.environ["PATH"], HOME=str(home), LC_ALL="C",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL="file", XDG_STATE_HOME=str(state.parent),
               GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="test@example.invalid")
    assert report("recent")["sessions"] == []
    run(home, BIN, "resume", code=1)
    run(home, BIN, "pause", code=2)
    for args in (("resume", "0"), ("resume", "1a"), ("forget", "0"),
                 ("forget",), ("pause", "a", "b"), ("recent", "--bad")):
        run(home, BIN, *args, code=64)
    assert not state.exists()

    repo = home / 'one "project"'
    git(home, "init", "-b", "main", repo)
    env["XDG_STATE_HOME"] = f"{home}//./{repo.name}/private"
    run(repo, BIN, "pause", "secret", code=2)
    assert not (repo / "private").exists()
    env["XDG_STATE_HOME"] = str(state.parent)
    assert report("pause", cwd=repo)["session"]["head"] == ""
    src = repo / "src"
    src.mkdir()
    tracked = src / "tracked"
    tracked.write_text("baseline")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    head = git(repo, "rev-parse", "HEAD")
    tracked.write_text("staged")
    git(repo, "add", ".")
    tracked.write_text("modified")
    (src / "scratch").write_text("PRIVATE_FILE_CONTENT")
    before = files(repo)
    note = 'Next step "parser" \\ check'
    saved = report("pause", note, cwd=src)["session"]
    assert saved["saved"] > 0
    assert (saved["root"], saved["branch"], saved["head"]) == (str(repo), "main", head)
    assert (saved["staged"], saved["modified"], saved["untracked"]) == (1, 1, 1)
    assert saved["note"] == note
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    assert b"PRIVATE_FILE_CONTENT" not in db.read_bytes()
    recent = report("recent")["sessions"]
    assert len(recent) == 1 and "note" not in recent[0]
    assert b"parser" not in run(home, BIN, "recent")
    resumed = report("resume")
    assert resumed["changed"] is False and resumed["session"] == saved
    assert run(home, BIN, "resume", "--path") == os.fsencode(repo) + b"\n"
    assert files(repo) == before

    git(repo, "switch", "-c", "experiment")
    before = files(repo)
    resumed = report("resume", "1")
    assert resumed["changed"] is True and resumed["current"]["branch"] == "experiment"
    assert files(repo) == before
    report("pause", "revisit", cwd=repo)
    git(repo, "commit", "-m", "advance")
    resumed = report("resume")
    assert resumed["changed"] is True and resumed["current"]["head"] != head
    git(repo, "switch", "--detach")
    assert report("pause", cwd=repo)["session"]["branch"] == ""
    git(repo, "config", "filter.fixture.clean", "false")
    (repo / ".git/info/attributes").write_text("* filter=fixture\n")
    filtered = report("pause", cwd=repo)["session"]
    assert all(filtered[k] == -1 for k in ("staged", "modified", "untracked"))

    # Unique roots make any dropped concurrent update observable.
    roots = [home / f"project-{i}" for i in range(6)]
    for root in roots:
        git(home, "init", "-b", "main", root)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda p: report("pause", p.name, cwd=p), roots))
    recent = report("recent")["sessions"]
    assert len(recent) == 7 and {s["root"] for s in recent} == set(map(str, [repo, *roots]))

    # Hold the writer lock as another process would. POSIX record locks make
    # this deterministic without depending on a race or on /proc/locks.
    kept = db.read_bytes()
    late, waiting = home / "late", home / "waiting"
    for root in (late, waiting):
        git(home, "init", "-b", "main", root)
    started = time.monotonic()
    report("pause", "late", cwd=late)
    # Long enough for an unlocked writer to finish on a loaded machine, and short
    # enough to stay within a bounded lock wait of ten seconds.
    window = min(5.0, max(2.0, 10 * (time.monotonic() - started)))
    newer = db.read_bytes()
    db.write_bytes(kept)
    with (state / ".lock").open("r+b") as lock:
        fcntl.lockf(lock, fcntl.LOCK_EX)
        writers = []
        try:
            for cwd, args in ((waiting, ("pause",)), (home, ("forget", "--project", roots[5].name))):
                writers.append(sp.Popen([BIN, *args], cwd=cwd, env=env, stdin=sp.DEVNULL,
                                        stdout=sp.DEVNULL, stderr=sp.DEVNULL))
            time.sleep(window)
            assert [w.poll() for w in writers] == [None, None], "a writer ignored the session lock"
            assert db.read_bytes() == kept, "history changed under another writer's lock"
            # Both must load what the lock holder left, not an earlier snapshot.
            db.write_bytes(newer)
            fcntl.lockf(lock, fcntl.LOCK_UN)
            assert [w.wait(timeout=30) for w in writers] == [0, 0]
        finally:
            for writer in writers:
                if writer.poll() is None:
                    writer.kill()
                    writer.wait()
    expected = {repo, *roots[:5], late, waiting}
    assert {s["root"] for s in report("recent")["sessions"]} == set(map(str, expected))
    db.write_bytes(kept)
    for root in roots[:2]:
        report("pause", root.name, cwd=root)
    assert report("resume", "2")["session"]["root"] == str(roots[0])
    run(home, BIN, "forget", "2")
    recent = report("recent")["sessions"]
    assert len(recent) == 6 and all(s["root"] != str(roots[0]) for s in recent)
    roots[1].rename(home / "moved")
    missing = report("resume", code=1)
    assert missing["current"] is None and missing["changed"] is None
    run(home, BIN, "forget", "--all")
    assert report("recent")["sessions"] == []

    # A branch without any commit is unborn, including through the saved root.
    damaged = home / "damaged"
    git(home, "init", "-b", "main", damaged)
    assert b"unborn" in run(damaged, BIN, "pause", "first step")
    resumed = report("resume")
    assert resumed["session"]["head"] == resumed["current"]["head"] == ""
    assert resumed["changed"] is False
    assert b"unborn" in run(damaged, BIN, "dashboard", "--plain")

    def receipt_head():
        found = report("receipt", "--offline", cwd=damaged, code=2)["checks"]
        return [(c["status"], c["detail"]) for c in found if c["id"] == "head"]

    assert receipt_head() == [("UNKNOWN", "no local commit")]

    # A branch naming an unreadable commit is not. Keep the saved reference point.
    git(damaged, "commit", "--allow-empty", "-m", "base")
    git(damaged, "commit", "--allow-empty", "-m", "advance")
    head = git(damaged, "rev-parse", "HEAD")
    # Add a stash and an unpushed commit that stay readable without that commit.
    remote = home / "damaged.git"
    git(home, "init", "--bare", remote)
    git(damaged, "remote", "add", "origin", remote)
    git(damaged, "push", "-u", "origin", "main")
    git(damaged, "switch", "-c", "side", "HEAD~1")
    git(damaged, "commit", "--allow-empty", "-m", "pushed")
    git(damaged, "push", "-u", "origin", "side")
    git(damaged, "commit", "--allow-empty", "-m", "unpushed")
    git(damaged, "switch", "main")
    (damaged / "draft").touch()
    git(damaged, "add", "draft")
    git(damaged, "stash", "push")
    departures = ((("departure",), damaged), (("departure", "--project", "damaged"), home))
    edits = ("staged", "modified", "untracked")
    assert report("pause", "next step", cwd=damaged)["session"]["head"] == head
    original = db.read_bytes()
    commit = damaged / ".git" / "objects" / head[:2] / head[2:]
    parked = home / "parked-commit"
    commit.rename(parked)
    for contents in (None, b""):
        if contents is not None:
            commit.write_bytes(contents)
        assert git(damaged, "rev-parse", "--verify", "--quiet", "HEAD") == head
        for args in (("pause",), ("pause", "replacement"), ("pause", "--keep-note")):
            error = report(*args, cwd=damaged, code=2)
            assert set(error) == {"schema", "error", "error_code"} and "unchanged" in error["error"]
            assert error["error_code"] == "worktree_unavailable"
            assert not run(damaged, BIN, *args, code=2)
            assert db.read_bytes() == original
        resumed = report("resume", code=2)
        assert resumed["current"] is None and resumed["changed"] is None
        assert resumed["session"]["head"] == head
        shown = run(home, BIN, "resume", code=2)
        assert b"commit unreadable" in shown and head[:10].encode() in shown, shown
        assert b"unborn" not in shown and b"worktree unavailable" not in shown, shown
        # The directory is intact and is where git fsck must run.
        located = sp.run([BIN, "resume", "--path"], cwd=home, env=env,
                         capture_output=True, timeout=30)
        assert located.returncode == 0 and located.stdout == os.fsencode(damaged) + b"\n"
        assert b"Cannot read" in located.stderr and os.fsencode(home) not in located.stderr
        board = report("dashboard", cwd=damaged, code=2)
        assert board["current"] is None and board["repository_unreadable"] is True
        shown = run(damaged, BIN, "dashboard", "--plain", code=2)
        assert b"Git worktree unavailable" in shown and b"unborn" not in shown
        # The commit is unreadable on a branch and with a detached HEAD.
        ref = damaged / ".git" / "HEAD"
        attached = ref.read_bytes()
        for target in (attached, head.encode() + b"\n"):
            ref.write_bytes(target)
            assert receipt_head() == [("UNKNOWN", "current commit unreadable")]
            project = report("sweep", code=2)["projects"][0]
            assert project["status"] == "UNKNOWN" and project["current"] is None
            assert project["reason"] == "commit_unreadable", project
            shown = run(home, BIN, "sweep", code=2)
            assert b"current commit unreadable" in shown and b"worktree unavailable" not in shown
        ref.write_bytes(attached)
        for args, cwd in departures:
            found = report(*args, cwd=cwd, code=2)["checks"]
            checks = {c["id"]: c["status"] for c in found}
            assert all(checks[k] == "UNKNOWN" for k in ("repository", *edits)), checks
            assert {c["detail"] for c in found if c["id"] in edits} == {
                "not scanned, current commit unreadable"}, found
            assert checks["stash"] == "WARNING" and checks["conflicts"] == "PASS", checks
            # Git cannot list branches at all when an object is corrupt.
            if contents is None:
                assert checks["current_branch"] == "UNKNOWN", checks
                assert checks["other_branches"] == "WARNING", checks
            else:
                assert checks.get("branches", checks.get("current_branch")) == "UNKNOWN", checks
    parked.replace(commit)
    assert report("resume")["changed"] is False
    assert b"0 changed paths" in run(home, BIN, "resume", "--changes")
    assert db.read_bytes() == original

    # A ref can also name an ID that no object ever had. A first pause saves nothing.
    ref = damaged / ".git/refs/heads/main"
    run(home, BIN, "forget", "--all")
    assert not db.exists()
    ref.write_text("1".zfill(40) + "\n")
    assert not run(damaged, BIN, "pause", "note", code=2)
    assert not db.exists()
    ref.write_text(head + "\n")
    report("pause", "next step", cwd=damaged)

    # Git skips damaged refs, so finding no branch or stash is not evidence.
    refs = [damaged / ".git" / "refs" / name for name in ("heads/main", "heads/side", "stash")]
    intact = [ref.read_bytes() for ref in refs]
    for ref in refs:
        ref.write_bytes(b"")
    for args, cwd in departures:
        checks = {c["id"]: c["status"] for c in report(*args, cwd=cwd, code=2)["checks"]}
        assert all(checks[k] == "UNKNOWN" for k in ("repository", *edits, "stash")), checks
        assert checks.get("branches", checks.get("other_branches")) == "UNKNOWN", checks
    for ref, contents in zip(refs, intact):
        ref.write_bytes(contents)
    assert report("resume")["changed"] is False
    run(home, BIN, "forget", "--all")

    report("pause", "preserve", cwd=roots[0])
    original = db.read_bytes()
    # A copied checkout can keep an absolute core.worktree naming the original.
    git(roots[2], "config", "core.worktree", roots[0])
    (roots[2] / "new").touch()
    for options in ((), ("--keep-note",)):
        refused = sp.run([BIN, "pause", *options], cwd=roots[2], env=env,
                         capture_output=True, timeout=30)
        assert refused.returncode == 2 and not refused.stdout
        assert refused.stderr == b"j: Run j pause in a trusted Git worktree.\n"
        assert db.read_bytes() == original
    board = json.loads(run(roots[2], BIN, "--json", code=2))
    assert board["current"] is None and board["repository_unreadable"] is True
    assert b"git fsck" not in run(roots[2], BIN, code=2)
    # GIT_DIR can select a second repository in a root that has its own .git.
    # Resume and sweep would later inspect that .git instead.
    shared = {**env, "GIT_DIR": str(roots[2] / ".git"), "GIT_WORK_TREE": str(roots[0])}
    refused = sp.run([BIN, "pause"], cwd=roots[0], env=shared, capture_output=True, timeout=30)
    assert refused.returncode == 2 and not refused.stdout
    assert refused.stderr == (b"j: GIT_DIR override does not match this worktree. "
                              b"Saved context is unchanged.\n")
    assert db.read_bytes() == original
    db.chmod(0o644)
    run(home, BIN, "recent", code=2)
    run(roots[0], BIN, "pause", code=2)
    assert db.read_bytes() == original
    db.chmod(0o600)
    state.chmod(0o755)
    run(home, BIN, "recent", code=2)
    state.chmod(0o700)
    db.write_bytes(original[:3])
    run(home, BIN, "recent", code=2)
    run(roots[0], BIN, "pause", code=2)
    assert db.read_bytes() == original[:3]
    target = home / "outside"
    db.rename(target)
    target.write_bytes(original)
    db.symlink_to(target)
    run(home, BIN, "recent", code=2)
    run(roots[0], BIN, "pause", code=2)
    assert db.is_symlink() and target.read_bytes() == original
    db.unlink()
    target.rename(db)

    # A wrong checksum is refused even when every field still parses.
    tampered = original.replace(b"preserve", b"Preserve")
    assert tampered != original
    db.write_bytes(tampered)
    run(home, BIN, "recent", code=2)
    run(roots[0], BIN, "pause", code=2)
    assert db.read_bytes() == tampered
    db.write_bytes(original)

    second = home / "second-name"
    os.link(db, second)
    run(home, BIN, "recent", code=2)
    run(roots[0], BIN, "pause", code=2)
    run(home, BIN, "forget", "--all", code=2)
    assert db.read_bytes() == original and db.samefile(second)
    second.unlink()

    # A link in the user's own directory is refused, even to a valid private
    # history. tests/state_links.py covers the trusted links that are followed.
    alias = home / "state-alias"
    alias.symlink_to(state.parent)
    leaf = home / "leaf-alias"
    leaf.mkdir()
    (leaf / "jarvis").symlink_to(state)
    empty = home / "empty-target"
    empty.mkdir()
    unused = home / "unused-alias"
    unused.symlink_to(empty)
    for linked in (alias, leaf, unused):
        env["XDG_STATE_HOME"] = str(linked)
        run(home, BIN, "recent", code=2)
        run(roots[0], BIN, "pause", code=2)
        assert db.read_bytes() == original
    assert not list(empty.iterdir())
    env["XDG_STATE_HOME"] = str(state.parent)

    del env["XDG_STATE_HOME"]
    report("pause", "fallback", cwd=roots[0])
    assert (home / ".local/state/jarvis/sessions.v1").is_file()
    assert report("resume")["session"]["note"] == "fallback"
    # Each storage cause has its own fixed message, without paths or notes.
    def refusal(command, cwd, expected, error_code, *args):
        verb = "save" if command == "pause" else "read"
        obj = report(command, *args, cwd=cwd, code=2)
        assert set(obj) == {"schema", "error", "error_code"}
        assert obj["error_code"] == error_code, obj
        message = obj["error"]
        assert message.startswith(f"Cannot {verb} private history. "), message
        assert expected in message, message
        assert str(home) not in message and "PRIVATE_NOTE" not in message
        proc = sp.run([BIN, command, *args], cwd=cwd, env=env, capture_output=True, timeout=30)
        assert proc.returncode == 2 and not proc.stdout
        assert proc.stderr.decode() == f"j: {message}\n"

    def scan_refusal(cwd, root, expected, error_code):
        proc = sp.run([BIN, "scan", root, "--json"], cwd=cwd, env=env,
                      capture_output=True, timeout=30)
        assert proc.returncode == 2
        assert json.loads(proc.stdout) == {
            "schema": 1, "error": "index unavailable", "error_code": error_code}
        message = proc.stderr.decode()
        assert expected in message and str(home) not in message, message

    real_home = home / "real-home"
    real_home.mkdir()
    linked_home = home / "linked-home"
    linked_home.symlink_to(real_home, target_is_directory=True)
    env["HOME"] = str(linked_home)
    refusal("pause", roots[0], "symbolic link", "state_unsafe", "PRIVATE_NOTE")
    scan_refusal(home, roots[0], "symbolic link", "state_unsafe")
    assert not list(real_home.iterdir())
    (real_home / ".local/state").mkdir(parents=True)
    (real_home / ".local/state/jarvis").mkdir(mode=0o700)
    refusal("recent", home, "symbolic link", "state_unsafe")

    # A home directory tracked by Git contains the default state directory.
    dotfiles = home / "dotfiles"
    git(home, "init", "-b", "main", dotfiles)
    env["HOME"] = str(dotfiles)
    refusal("pause", dotfiles, "inside the worktree", "state_location", "PRIVATE_NOTE")
    scan_refusal(home, dotfiles, "state is inside the root", "state_location")
    report("pause", cwd=roots[0])
    refusal("pause", dotfiles, "inside the worktree", "state_location", "PRIVATE_NOTE")

    # The worktree can also be the state directory itself.
    private = dotfiles / ".local/state/jarvis"
    git(private, "init", "-b", "main")
    before = files(private)
    refusal("pause", private, "inside the worktree", "state_location", "PRIVATE_NOTE")
    assert files(private) == before

    env["HOME"] = str(home)
    fallback_state = home / ".local/state/jarvis"
    fallback_db = fallback_state / "sessions.v1"
    fallback_state.chmod(0o755)
    refusal("pause", roots[0], "directory mode 0700", "state_unsafe", "PRIVATE_NOTE")
    refusal("recent", home, "directory mode 0700", "state_unsafe")
    scan_refusal(home, roots[0], "directory mode 0700", "state_unsafe")
    fallback_state.chmod(0o700)
    fallback_db.chmod(0o644)
    refusal("pause", roots[0], "file mode 0600", "state_unsafe", "PRIVATE_NOTE")
    fallback_db.chmod(0o600)
    valid = fallback_db.read_bytes()
    fallback_db.write_bytes(valid[:-1])
    refusal("pause", roots[0], "damaged or incompatible", "history_damaged", "PRIVATE_NOTE")
    refusal("resume", home, "damaged or incompatible", "history_damaged")
    assert fallback_db.read_bytes() == valid[:-1]
    fallback_db.write_bytes(valid)

    env["XDG_STATE_HOME"] = f"{home}/absent/../state"
    refusal("pause", roots[0], "No usable state location", "state_location", "PRIVATE_NOTE")
    del env["XDG_STATE_HOME"]
    del env["HOME"]
    refusal("recent", home, "No usable state location", "state_location")
    env["HOME"] = str(home)

    unsafe = home / "tab\tname"
    git(home, "init", "-b", "main", unsafe)
    report("pause", "Réviser l'entrée", cwd=unsafe)
    assert report("resume")["session"]["note"] == "Réviser l'entrée"
    run(home, BIN, "resume", "--path", code=2)

    # A path is printed raw or not at all, and j go agrees. Some file systems
    # refuse names that are not valid UTF-8.
    names = [(name, True) for name in ("caf\u00e9 \u5831\u544a", "\u0645\u0634\u0631\u0648\u0639")]
    names += [(f"x{mark}y", False) for mark in "\t\x7f\x9b\u061c\u200e\u200f\u202a\u202e\u2066\u2069"]
    names += [(os.fsdecode(b"x" + raw + b"y"), False)
              for raw in (b"\xff", b"\xe9", b"\xc0\xaf", b"\xed\xa0\x80")]
    for number, (name, shown) in enumerate(names):
        folder = home / f"names-{number}"
        folder.mkdir()
        root = folder / name
        try:
            root.mkdir()
        except OSError:
            assert "\udc80" <= max(name) <= "\udcff", name
            continue
        run(root, "git", "init", "-q", "-b", "main")
        run(root, BIN, "pause")
        run(home, BIN, "scan", folder)
        for args, code, message in ((("resume", "--path"), 2, b"j: Unsafe terminal path.\n"),
                                    (("go", root), 1, b"Unsupported project name")):
            proc = sp.run([BIN, *args], cwd=home, env=env, capture_output=True, timeout=30)
            if shown:
                assert (proc.returncode, proc.stderr) == (0, b""), (name, args, proc)
                assert proc.stdout == os.fsencode(root) + b"\n", (name, args, proc)
            else:
                assert (proc.returncode, proc.stdout) == (code, b""), (name, args, proc)
                assert proc.stderr.startswith(message), (name, args, proc)
        # The report still opens. JSON holds the exact bytes of a refused name.
        saved = report("resume")["session"]
        exact = bytes.fromhex(saved["root_hex"]) if "root_hex" in saved else saved["root"].encode()
        assert exact == os.fsencode(root), (name, saved)

    # Shared hosts often grant only search permission above a user's home.
    if os.geteuid():  # Root ignores these permission bits.
        school = home / "school"
        user = school / "u"
        work = user / "work"
        git(home, "init", "-b", "main", work)
        git(work, "commit", "--allow-empty", "-m", "baseline")
        env["HOME"] = str(user)
        school.chmod(0o311)
        try:
            # Creates every missing state component below the locked ancestor.
            report("pause", "locked", cwd=work)
            assert report("recent")["sessions"][0]["root"] == str(work)
            assert report("resume")["session"]["note"] == "locked"
            checks = json.loads(run(work, BIN, "doctor", "--json", code=1))["checks"]
            status = {c["id"]: c["status"] for c in checks}
            assert (status["state"], status["history"]) == ("PASS", "PASS"), status
            run(work, BIN, "forget", "1")
            assert report("recent")["sessions"] == []

            # The first missing component can sit directly in the locked directory.
            env["XDG_STATE_HOME"] = str(school / "state")
            report("pause", "first", cwd=work)
            assert report("resume")["session"]["note"] == "first"
            run(work, BIN, "forget", "--all")
            assert report("recent")["sessions"] == []

            (user / "alias").symlink_to(user / ".local/state")
            for unsafe_state in (user / "alias", f"{user}/work/../.local/state",
                                 work / "state"):
                env["XDG_STATE_HOME"] = str(unsafe_state)
                run(work, BIN, "pause", code=2)
            assert not (user / ".local/state/jarvis/sessions.v1").exists()
            assert not (work / "state").exists()
        finally:
            school.chmod(0o700)
    print("ok workspace snapshots, privacy, concurrent saves and unsafe state")

# An absent state directory and an empty history give the same list, not the same object.
with tempfile.TemporaryDirectory(prefix="jarvis-presence-") as directory:
    home = Path(directory).resolve()
    repo, state = home / "repo", home / ".local/state/jarvis"
    env = dict(PATH=os.environ["PATH"], HOME=str(home), LC_ALL="C",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    git(home, "init", "-q", "-b", "main", repo)

    def presence(expected):
        results = {name: report(name, cwd=repo) for name in ("recent", "sweep", "dashboard")}
        assert {name: data["state_exists"] for name, data in results.items()} == dict.fromkeys(
            results, expected), results
        assert results["dashboard"]["history_available"] is True
        assert results["sweep"]["exit_code"] == 0
        lists = [results[name][key] for name, key in
                 (("recent", "sessions"), ("sweep", "projects"), ("dashboard", "sessions"))]
        assert lists == [[], [], []], lists

    presence(False)
    assert not (home / ".local").exists(), "reading created the state directory"
    report("pause", "work", cwd=repo)
    assert report("recent")["state_exists"] is True and len(report("recent")["sessions"]) == 1
    env["XDG_STATE_HOME"] = str(home / "unmounted/state")
    presence(False)
    assert not (home / "unmounted").exists(), "reading created the missing parent"
    del env["XDG_STATE_HOME"]
    run(repo, BIN, "forget", "--all")
    presence(True)
    # Only a state directory counts, with or without a session file in it.
    assert not (state / "sessions.v1").exists()
    for damage in ("history", "directory"):
        if damage == "history":
            (state / "sessions.v1").touch(mode=0o600)
        else:
            state.chmod(0o755)
        for name in ("recent", "sweep", "dashboard"):
            failed = report(name, cwd=repo, code=2)
            assert "error_code" in failed and "state_exists" not in failed, (damage, failed)
    print("ok JSON separates a missing state directory from an empty history")

# Directional marks stay visibly escaped in plain text while letters and JSON stay intact.
with tempfile.TemporaryDirectory(prefix="jarvis-bidi-") as directory:
    home = Path(directory).resolve()
    env = dict(PATH=os.environ["PATH"], HOME=str(home), LC_ALL="C",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               XDG_STATE_HOME=str(home / "state"))
    marks = ("\u061c", "\u200e", "\u200f")
    escapes = (b"\\u061c", b"\\u200e", b"\\u200f")
    scripts = ("\u0645\u0634\u0631\u0648\u0639", "\u05e9\u05dc\u05d5\u05dd")
    sample = f"{scripts[0]}\u061c-{scripts[1]}\u200e-\u200fend"
    branch = f"topic-{sample}"
    note = f"note-{sample}"
    repo = home / f"dir-{sample}"
    git(home, "init", "-q", "-b", branch, repo)
    saved = report("pause", note, cwd=repo)["session"]
    assert saved["note"] == note
    assert saved["branch"] == branch
    assert saved["root"] == str(repo)

    resumed_plain = run(home, BIN, "resume")
    recent_plain = run(home, BIN, "recent")
    sweep_plain = run(home, BIN, "sweep", code=2)
    for out in (resumed_plain, recent_plain, sweep_plain):
        for mark in marks:
            assert mark.encode() not in out, (mark, out)
        for esc in escapes:
            assert esc in out, (esc, out)
        for word in scripts:
            assert word.encode() in out, (word, out)
    # Plain resume shows escaped marks in the path, branch and note lines.
    lines = {line.split()[0]: line for line in resumed_plain.splitlines() if line.strip()}
    for field in (b"RESUME", b"Saved", b"Now", b"Note"):
        for esc in escapes:
            assert esc in lines[field], (field, esc, lines[field])
        for word in scripts:
            assert word.encode() in lines[field], (field, word, lines[field])

    resumed_json = report("resume")["session"]
    recent_json = report("recent")["sessions"][0]
    sweep_json = report("sweep", code=2)["projects"][0]["saved"]
    assert resumed_json["note"] == note
    for item in (resumed_json, recent_json, sweep_json):
        assert item["branch"] == branch and item["root"] == str(repo)
    print("ok bidi marks U+061C, U+200E and U+200F stay escaped in plain output")

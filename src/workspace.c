#define _XOPEN_SOURCE 700
#include "workspace.h"
#include "codes.h"
#include "snapshot.h"
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include <wchar.h>
#include <wctype.h>

static bool bidi_control(wchar_t wc)
{
    return wc == 0x061c || wc == 0x200e || wc == 0x200f ||
           (wc >= 0x202a && wc <= 0x202e) || (wc >= 0x2066 && wc <= 0x2069);
}

/* Preserve printable UTF-8 while keeping terminal controls out of reports. */
void write_text(FILE *out, const char *text, bool json)
{
    if (json)
        fputc('"', out);
    mbstate_t state = {0};
    for (const char *p = text; *p;) {
        wchar_t wc;
        size_t n = mbrtowc(&wc, p, MB_CUR_MAX, &state);
        if (n == (size_t)-1 || n == (size_t)-2) {
            memset(&state, 0, sizeof state);
            fprintf(out, json ? "\\u%04x" : "\\x%02x", (unsigned)(unsigned char)*p++);
            continue;
        }
        if (!iswprint(wc) || bidi_control(wc)) {
            unsigned value = (unsigned)wc;
            if (json && value > 0xffff) {
                value -= 0x10000;
                fprintf(out, "\\u%04x\\u%04x", 0xd800 + (value >> 10),
                       0xdc00 + (value & 0x3ff));
            } else if (value > 0xffff)
                fprintf(out, "\\U%08x", value);
            else
                fprintf(out, "\\u%04x", value);
        } else {
            if (json && (*p == '"' || *p == '\\'))
                fputc('\\', out);
            fwrite(p, 1, n, out);
        }
        p += n;
    }
    if (json)
        fputc('"', out);
}

void write_string(const char *text, bool json)
{
    write_text(stdout, text, json);
}

bool printable_path(const char *path)
{
    mbstate_t state = {0};
    for (const char *p = path; *p;) {
        wchar_t wc;
        size_t n = mbrtowc(&wc, p, MB_CUR_MAX, &state);
        if (n == (size_t)-1 || n == (size_t)-2 || !iswprint(wc) || bidi_control(wc))
            return false;
        p += n;
    }
    return true;
}

static const char *folder_name(const char *root)
{
    const char *p = strrchr(root, '/');
    return p && p[1] ? p + 1 : root;
}

const char *project_name(const struct session *s)
{
    return folder_name(s->root);
}

void local_date(long long saved, char date[32])
{
    time_t when = (time_t)saved;
    struct tm tm;
    if (!localtime_r(&when, &tm) || !strftime(date, 32, "%Y-%m-%d %H:%M", &tm))
        strcpy(date, "unknown");
}

bool valid_utf8(const char *text)
{
    const unsigned char *p = (const unsigned char *)text;
    while (*p) {
        unsigned c = *p++;
        if (c < 0x80)
            continue;
        int more = c >= 0xc2 && c <= 0xdf ? 1 : c >= 0xe0 && c <= 0xef ? 2 :
                   c >= 0xf0 && c <= 0xf4 ? 3 : 0;
        if (!more)
            return false;
        /* The second byte excludes long forms, surrogates and values past U+10FFFF. */
        unsigned low = c == 0xe0 ? 0xa0 : c == 0xf0 ? 0x90 : 0x80;
        unsigned high = c == 0xed ? 0x9f : c == 0xf4 ? 0x8f : 0xbf;
        for (; more; more--, p++) {
            if (*p < low || *p > high)
                return false;
            low = 0x80;
            high = 0xbf;
        }
    }
    return true;
}

void write_hex(const char *text)
{
    putchar('"');
    for (const unsigned char *p = (const unsigned char *)text; *p; p++)
        printf("%02x", (unsigned)*p);
    putchar('"');
}

/* JSON strings cannot carry arbitrary bytes. Add them only when needed. */
static void hex_member(const char *key, const char *text)
{
    if (!valid_utf8(text)) {
        printf(",\"%s\":", key);
        write_hex(text);
    }
}

static void session_fields(const struct session *s, bool note)
{
    fputs("{\"root\":", stdout);
    write_string(s->root, true);
    fputs(",\"branch\":", stdout);
    write_string(s->branch, true);
    fputs(",\"head\":", stdout);
    write_string(s->head, true);
    if (note) {
        fputs(",\"note\":", stdout);
        write_string(s->note, true);
    }
    hex_member("root_hex", s->root);
    hex_member("branch_hex", s->branch);
    if (note)
        hex_member("note_hex", s->note);
    printf(",\"saved\":%lld,\"staged\":%d,\"modified\":%d,\"untracked\":%d",
           s->saved, s->staged, s->modified, s->untracked);
}

void session_json(const struct session *s, bool note)
{
    session_fields(s, note);
    putchar('}');
}

void current_json(const struct session *s)
{
    session_fields(s, false);
    printf(",\"conflicts\":%d}", s->conflicts);
}

void operation_json(const struct operation *op)
{
    if (op->kind)
        printf(",\"operation\":{\"kind\":\"%s\",\"autostash\":%s}", op->kind,
               op->autostash ? "true" : "false");
    else
        fputs(",\"operation\":null", stdout);
}

void submodules_json(int folders)
{
    /* The search stops at the first kind of problem, so the other is unknown. */
    bool known = folders >= SUBMODULES_USABLE, bare = folders == SUBMODULE_NO_COMMIT;
    bool loose = known && !bare && folders != SUBMODULES_USABLE;
    printf(",\"submodule_files\":%s", !known ? "null" : loose ? "true" : "false");
    printf(",\"submodule_no_commit\":%s", !known || loose ? "null" : bare ? "true" : "false");
}

/* Silent only when no operation is known to be unfinished. */
static void operation_warning(const struct operation *op)
{
    if (op->kind && !operation_pending(op))
        return;
    char text[80];
    operation_text(op, sizeof text, text);
    printf("Warning  %s\n", text);
}

static void scan_warning(const struct session *s)
{
    const struct scan_cause *cause = scan_cause(s);
    if (cause)
        printf("Warning  %s\n", cause->why.text);
    const char *folders = submodule_warning(s, 80);
    if (folders)
        printf("Warning  %s, run j departure\n", folders);
}

void conflict_label(const struct session *s, const char *gap, char text[32])
{
    *text = 0;
    if (s->conflicts > 0)
        snprintf(text, 32, "%d conflict%s%s", s->conflicts, s->conflicts == 1 ? "" : "s", gap);
}

void recent_json(const struct history *h)
{
    putchar('[');
    for (size_t i = 0; i < h->count; i++) {
        if (i)
            putchar(',');
        session_json(&h->items[i], false);
    }
    putchar(']');
}

static void revision(const struct session *s)
{
    write_string(*s->branch ? s->branch : "detached", false);
    printf("  %.10s", *s->head ? s->head : "unborn");
}

static void counts(const struct session *s)
{
    char conflicts[32];
    conflict_label(s, "  ", conflicts);
    fputs(conflicts, stdout);
    if (s->staged < 0)
        fputs("changes unknown", stdout);
    else if (!s->staged && !s->modified && !s->untracked)
        fputs("clean", stdout);
    else
        printf("%d staged  %d modified  %d untracked", s->staged, s->modified, s->untracked);
}

/* Indent later lines below the value column, so that saved text cannot pose
 * as a report label. Every other control character stays escaped. */
void write_note(FILE *out, const char *note)
{
    char text[NOTE_LIMIT + 1];
    strcpy(text, note);
    char *line = text, *end;
    while ((end = strchr(line, '\n'))) {
        *end = 0;
        write_text(out, line, false);
        fputs("\n         ", out);
        line = end + 1;
    }
    write_text(out, line, false);
}

static void recent(const struct history *h, bool json)
{
    if (json) {
        fputs("{\"schema\":1,\"sessions\":", stdout);
        recent_json(h);
        printf(",\"state_exists\":%s}\n", h->state_exists ? "true" : "false");
    } else if (!h->count)
        puts("No saved projects. Run j pause in a Git worktree.");
    else {
        puts("RECENT PROJECTS   /   saved locally");
        for (size_t i = 0; i < h->count; i++) {
            const struct session *s = &h->items[i];
            char date[32];
            local_date(s->saved, date);
            printf("%2zu   %s   ", i + 1, date);
            write_string(s->root, false);
            fputs("\n                      ", stdout);
            revision(s);
            fputs("   ", stdout);
            counts(s);
            putchar('\n');
        }
        puts("\nOpen a saved note with j resume NUMBER");
    }
}

/* code comes from codes.h and appears in JSON only. */
static int error_result(bool json, int result, const char *code, const char *message)
{
    if (json) {
        fputs("{\"schema\":1,\"error\":", stdout);
        write_string(message, true);
        printf(",\"error_code\":\"%s\"}\n", code);
    } else
        fprintf(stderr, "j: %s\n", message);
    return result;
}

/* True only if both listings are complete and neither has the name. */
static bool branch_gone(struct output *o, int dirfd, const char *name)
{
    char local[sizeof ((struct session *)0)->branch + 12], cached[sizeof local + 8];
    snprintf(local, sizeof local, "refs/heads/%s", name);
    snprintf(cached, sizeof cached, "refs/remotes/*/%s", name);
    if (GIT_AT(o, dirfd, "for-each-ref", "--format=%(refname)", local, cached) || o->warned)
        return false;
    /* A literal pattern also lists the branches below the name. */
    size_t length = strlen(local);
    for (size_t i = 0; i < o->len;) {
        const char *line = o->data + i, *end = memchr(line, '\n', o->len - i);
        if (!end || !strncmp(line, "refs/remotes/", 13) ||
            ((size_t)(end - line) == length && !memcmp(line, local, length)))
            return false;
        i = (size_t)(end - o->data) + 1;
    }
    /* The pattern does not cross the slash in a remote name such as team/origin. */
    if (GIT_AT(o, dirfd, "remote") || o->warned)
        return false;
    char *remotes = strdup(o->data);
    if (!remotes)
        return false;
    bool gone = true;
    for (char *remote = remotes, *end; gone && (end = strchr(remote, '\n')); remote = end + 1) {
        *end = 0;
        if (!strchr(remote, '/'))
            continue;
        char ref[4096];
        int n = snprintf(ref, sizeof ref, "refs/remotes/%s/%s", remote, name);
        gone = n > 0 && (size_t)n < sizeof ref &&
               GIT_AT(o, dirfd, "show-ref", "--exists", ref) == 2;
    }
    free(remotes);
    /* Git passes over a folder of refs that it cannot read. */
    return gone && refs_readable(o, dirfd);
}

enum saved_worktree_state session_now(const struct session *s, struct session *now,
                                     struct output *o, struct operation *op,
                                     enum saved_commit *commit, struct saved_names *names)
{
    struct saved_worktree worktree;
    enum saved_worktree_state state = saved_worktree_open(&worktree, s->root);
    *now->root = 0;
    if (op)
        *op = (struct operation){0};
    if (commit)
        *commit = SAVED_COMMIT_NONE;
    if (names)
        *names = (struct saved_names){0};
    if (state == SAVED_WORKTREE_AVAILABLE) {
        int inspected = (op ? snapshot_folders : revision_at_fd)(now, o, worktree.fd, s->root);
        if (op && !inspected)
            pending_operation(op, o, worktree.fd);
        if (commit && !inspected)
            *commit = saved_commit_at_fd(o, worktree.fd, s->head, now->head);
        if (names && !inspected && *s->branch && strcmp(s->branch, now->branch))
            names->branch_gone = branch_gone(o, worktree.fd, s->branch);
        /* Containment by the current HEAD is not enough to drop the advice. */
        if (names && !inspected && !*s->branch && *commit == SAVED_COMMIT_CONTAINED &&
            strcmp(s->head, now->head))
            names->commit_named = commit_named_at_fd(o, worktree.fd, s->head) > 0;
        enum saved_worktree_state after = saved_worktree_unchanged(&worktree, s->root);
        state = after != SAVED_WORKTREE_AVAILABLE ? after :
                inspected ? SAVED_WORKTREE_ERROR : SAVED_WORKTREE_AVAILABLE;
        if (after != SAVED_WORKTREE_AVAILABLE) {
            *now->root = 0;
            if (op)
                *op = (struct operation){0};
            if (commit)
                *commit = SAVED_COMMIT_NONE;
            if (names)
                *names = (struct saved_names){0};
        }
        saved_worktree_close(&worktree);
    }
    return state;
}

/* Say what is at the saved path now. Only a completed lookup proves absence. */
static void path_advice(const struct session *s, enum saved_worktree_state state)
{
    struct stat st;
    if (!lstat(s->root, &st)) {
        if (state == SAVED_WORKTREE_ERROR) {
            if (access(s->root, R_OK | X_OK)) /* Otherwise Git failed, which says nothing about .git. */
                puts("         The path exists, but its folder cannot be opened.\n"
                     "Next     Check your access to that folder. This saved entry is kept.");
            return;
        }
        puts("         The path exists, but cannot be opened as the saved repository.\n"
             "Next     Check its .git before you change anything there. This saved entry is kept.");
    } else if (errno == ENOENT || errno == ENOTDIR) {
        printf("         Nothing exists at the saved path. %s kept.\n",
               *s->note ? "The saved note is" : "This saved entry is");
        printf("Next     Reconnect the disk if the project is on one. If the project moved, run\n"
               "         j pause there%s, then forget the old entry.\n",
               *s->note ? " with the note" : "");
    } else
        puts("         The saved path cannot be checked, so it may still exist.\n"
             "Next     Check access to the folders above it. This saved entry is kept.");
}

int show_session(const struct session *s, size_t number, bool json, bool path_only)
{
    if (!saved_git_allowed()) {
        char message[96];
        snprintf(message, sizeof message, "Unset %s to run j resume without Git overrides.",
                 saved_git_override());
        return error_result(json, 2, CODE_GIT_OVERRIDE, message);
    }
    struct session now = {0};
    struct operation op = {0};
    enum saved_commit commit = SAVED_COMMIT_NONE;
    struct saved_names names = {0};
    struct output *o = malloc(sizeof *o);
    if (!o)
        return error_result(json, 2, CODE_OTHER, "Out of memory.");
    enum saved_worktree_state state = session_now(s, &now, o, path_only ? NULL : &op,
                                                  path_only ? NULL : &commit,
                                                  path_only || json ? NULL : &names);
    const char *unfinished = state == SAVED_WORKTREE_ERROR ? git_unfinished(o) : NULL;
    char cause[80];
    snprintf(cause, sizeof cause, "%s%s", unfinished ? unfinished :
             state == SAVED_WORKTREE_ERROR && !*now.root && git_unsupported(o) ?
             GIT_REQUIRED_SENTENCE : "Saved worktree unavailable.", unfinished ? "." : "");
    free(o);
    bool available = state == SAVED_WORKTREE_AVAILABLE;
    int unavailable = state == SAVED_WORKTREE_UNAVAILABLE;
    bool changed = available && (strcmp(s->head, now.head) || strcmp(s->branch, now.branch));
    if (path_only) {
        if (!available && !*now.root)
            return error_result(false, unavailable ? 1 : 2, CODE_WORKTREE_UNAVAILABLE, cause);
        if (!printable_path(s->root))
            return error_result(false, 2, CODE_OTHER, "Unsafe terminal path.");
        puts(s->root);
        if (!available)
            fprintf(stderr, "j: %s\n", unfinished ? cause :
                    "Cannot read the current branch or commit there. Try git fsck.");
        return 0;
    } else if (json) {
        fputs("{\"schema\":1,\"session\":", stdout);
        session_json(s, true);
        fputs(",\"current\":", stdout);
        if (available)
            current_json(&now);
        else
            fputs("null", stdout);
        printf(",\"changed\":%s", !available ? "null" : changed ? "true" : "false");
        saved_commit_json(commit);
        operation_json(&op);
        submodules_json(available ? now.submodules : SUBMODULES_UNKNOWN);
        puts("}");
    } else {
        char date[32];
        local_date(s->saved, date);
        fputs("RESUME   /   ", stdout);
        write_string(s->root, false);
        printf("\nSaved    %s   ", date);
        revision(s);
        fputs("\n         ", stdout);
        counts(s);
        if (available) {
            fputs("\nNow      ", stdout);
            revision(&now);
            fputs("   ", stdout);
            counts(&now);
            putchar('\n');
            scan_warning(&now);
            operation_warning(&op);
            if (changed) {
                puts("Warning  Branch or commit changed since pause.");
                const char *fact, *advice;
                if (saved_commit_text(commit, &fact, &advice))
                    printf("Warning  %s\n         %s\n", fact, advice);
                /* A new clone may never have had the branch. */
                if (names.branch_gone)
                    puts(commit == SAVED_COMMIT_MISSING ?
                         "Warning  No branch here has the saved name." :
                         "Warning  The saved branch no longer exists in this checkout.");
                /* A comparison needs two different commits. */
                if (*s->head && *now.head && strcmp(s->head, now.head) &&
                    commit != SAVED_COMMIT_MISSING)
                    printf("Inspect  j resume %zu --changes\n", number);
                if (commit == SAVED_COMMIT_UNREFERENCED)
                    printf("         git show %s   in that checkout\n", s->head);
                if (!*s->branch && commit != SAVED_COMMIT_MISSING && strcmp(s->head, now.head) &&
                    !names.commit_named)
                    printf("First    Give the saved commit a branch: git branch NEW_NAME %s\n"
                           "         The pause was on a detached HEAD.\n", s->head);
                else if (*s->branch && strcmp(s->branch, now.branch) && !names.branch_gone)
                    puts("First    Return to the saved branch if the note belongs there.");
                puts("Record   j pause --keep-note from that checkout (keeps the note)\n"
                     "         This replaces the saved branch and commit.");
            }
        } else {
            printf("\nWarning  %s\n", *now.root && !unfinished ?
                   "Current branch or commit unreadable. Try git fsck there." : cause);
            if (!*now.root && !unfinished)
                path_advice(s, state);
        }
        if (*s->note) {
            fputs("Note     ", stdout);
            write_note(stdout, s->note);
            putchar('\n');
        }
    }
    if (available)
        return !path_only && now.staged < 0 ? 2 : 0;
    return unavailable ? 1 : 2;
}

static bool same_file(const char *a, const char *b)
{
    struct stat x, y;
    return !stat(a, &x) && !stat(b, &y) && x.st_dev == y.st_dev && x.st_ino == y.st_ino;
}

/* One rev-parse path. A path holding a newline is refused. */
static bool git_path(struct output *o, const char *option, char path[4096])
{
    if (GIT(o, "-C", ".", "rev-parse", (char *)option) || o->len < 2 || o->len > 4096 ||
        o->data[o->len - 1] != '\n' || memchr(o->data, '\n', o->len - 1))
        return false;
    memcpy(path, o->data, o->len - 1);
    path[o->len - 1] = 0;
    return true;
}

/* The index of this worktree, or a temporary one that git commit puts beside
 * it. As in Git, a relative name starts at the top of the worktree. */
static bool own_index(const char *value, const char *top, const char *git_dir)
{
    char path[8192];
    int n = *value == '/' ? snprintf(path, sizeof path, "%s", value) :
                            snprintf(path, sizeof path, "%s/%s", top, value);
    if (!*value || n < 0 || (size_t)n >= sizeof path)
        return false;
    char *name = strrchr(path, '/');
    if (!name)
        return false;
    *name++ = 0;
    size_t length = strlen(name);
    return same_file(path, git_dir) &&
           (!strcmp(name, "index") || !strcmp(name, "index.lock") ||
            (!strncmp(name, "next-index-", 11) && length > 16 &&
             !strcmp(name + length - 5, ".lock")));
}

/* Hooks inherit Git's repository variables. Accept those that name what Git
 * finds without them, then drop them so they cannot change the snapshot.
 * Returns the name of a variable that disagrees, or NULL. Configuration
 * variables select no repository and are left alone. */
static const char *pause_override(struct output *o)
{
    static const char *const refused[] = {
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE"
    };
    static const char *const names[] = {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"
    };
    enum { COUNT = sizeof names / sizeof *names };
    for (size_t i = 0; i < sizeof refused / sizeof *refused; i++)
        if (getenv(refused[i]))
            return refused[i];
    char values[COUNT][4096];
    bool set[COUNT];
    const char *first = NULL;
    for (size_t i = 0; i < COUNT; i++) {
        const char *value = getenv(names[i]);
        set[i] = value != NULL;
        if (!value)
            continue;
        int n = snprintf(values[i], sizeof values[i], "%s", value);
        if (n < 0 || (size_t)n >= sizeof values[i])
            return names[i];
        if (!first)
            first = names[i];
    }
    if (!first)
        return NULL;
    for (size_t i = 0; i < COUNT; i++)
        if (set[i] && unsetenv(names[i]))
            return names[i];
    char top[4096], git_dir[4096], common[4096];
    if (!git_path(o, "--show-toplevel", top) || !git_path(o, "--absolute-git-dir", git_dir) ||
        !git_path(o, "--git-common-dir", common))
        return first;
    const char *const found[] = {git_dir, top, common};
    for (size_t i = 0; i < COUNT; i++)
        if (set[i] && !(i < 3 ? same_file(values[i], found[i]) :
                                own_index(values[i], top, git_dir)))
            return names[i];
    return NULL;
}

/* One optional LF or CRLF and one extra byte to detect overflow. */
static int read_note(char *text, size_t capacity)
{
    size_t n = fread(text, 1, capacity, stdin);
    if (ferror(stdin))
        return 2;
    if (!feof(stdin) || n == capacity || memchr(text, 0, n))
        return 64;
    if (n && text[n - 1] == '\n') {
        n--;
        if (n && text[n - 1] == '\r')
            n--;
    }
    if (!n || n > NOTE_LIMIT)
        return 64;
    text[n] = 0;
    return 0;
}

/* Keep the general advice when the storage cause is unknown. */
static int storage_error(bool json, const char *action)
{
    const char *cause = state_failure(), *code = state_failure_code();
    char message[256];
    snprintf(message, sizeof message, "%s %s", action,
             cause ? cause : "Check state permissions and format.");
    return error_result(json, 2, code, message);
}

static const char busy[] =
    "Another process is still updating saved history. Nothing changed. Try again later.";

/* Without the result, the exit code looks like a failed save. A second
 * "forget 1" would then remove another project. */
static int changed_history(void)
{
    if (fflush(stdout) != EOF && !ferror(stdout))
        return 0;
    fputs("j: Saved history was changed, but the result could not be printed. "
          "Check j recent before retrying.\n", stderr);
    return 2;
}

static int pause_project(const char *note, bool json, bool keep_note)
{
    struct session s;
    struct output *o = malloc(sizeof *o);
    if (!o)
        return error_result(json, 2, CODE_OTHER, "Out of memory.");
    const char *override = pause_override(o);
    if (override) {
        char message[200];
        const char *cause = git_unfinished(o);
        if (cause)
            snprintf(message, sizeof message, "Cannot verify the %s override. %s. "
                     "Saved context is unchanged.", override, cause);
        else
            snprintf(message, sizeof message, git_unsupported(o) ?
                     "Cannot verify the %s override. " GIT_REQUIRED_SENTENCE
                     " Saved context is unchanged." :
                     "%s override does not match this worktree. Saved context is unchanged.",
                     override);
        free(o);
        return error_result(json, 2, cause ? CODE_QUERY_FAILED : CODE_GIT_OVERRIDE, message);
    }
    int rc = snapshot_folders(&s, o, -1, NULL);
    const char *cause = rc ? git_unfinished(o) : NULL;
    struct operation op = {0};
    if (!rc)
        pending_operation(&op, o, -1);
    bool ignored = !rc && !json && directory_ignored(o, s.root) == 1;
    bool outer = !rc && inside_unusable_submodule(o, s.root) > 0;
    bool unsupported = rc && !cause && !*s.root && git_unsupported(o);
    bool gone = rc && !cause && !*s.root && folder_gone();
    bool refused = rc && !cause && !*s.root && !gone && !unsupported && repository_refused(o, -1);
    free(o);
    if (outer)
        return error_result(json, 2, CODE_SUBMODULE, "This submodule folder has no usable .git. "
                            "Saved context is unchanged.");
    if (cause) {
        char message[120];
        snprintf(message, sizeof message, "%s. Saved context is unchanged.", cause);
        return error_result(json, 2, CODE_QUERY_FAILED, message);
    }
    if (rc)
        return error_result(json, 2, CODE_WORKTREE_UNAVAILABLE, *s.root ?
            "Cannot read the current branch or commit. Saved context is unchanged." :
            gone ? GONE_SENTENCE " Saved context is unchanged." :
            unsupported ? GIT_REQUIRED_SENTENCE " Saved context is unchanged." :
            refused ? REFUSED_SENTENCE " Saved context is unchanged." :
            "Run j pause in a trusted Git worktree.");
    strcpy(s.note, note);
    struct save_effect effect;
    int saved = history_save(&s, keep_note, &effect);
    if (saved == HISTORY_BUSY)
        return error_result(json, 2, CODE_HISTORY_BUSY, busy);
    if (saved)
        return storage_error(json, "Cannot save private history.");
    if (json) {
        fputs("{\"schema\":1,\"session\":", stdout);
        session_json(&s, true);
        printf(",\"note_cleared\":%s,\"project_dropped\":%s",
               effect.note_cleared ? "true" : "false", effect.evicted ? "true" : "false");
        operation_json(&op);
        submodules_json(s.submodules);
        puts("}");
    } else {
        fputs("Paused   ", stdout);
        write_string(project_name(&s), false);
        fputs("   ", stdout);
        revision(&s);
        fputs("\n         ", stdout);
        counts(&s);
        puts("\nContext saved locally. Files stay here. Run j resume to return.");
        scan_warning(&s);
        operation_warning(&op);
        if (effect.note_cleared)
            puts("Warning  Previous note cleared. Use --keep-note to retain a note.");
        if (effect.nothing_kept)
            puts("Warning  No earlier note was found for this path. If the project moved,\n"
                 "         find its old entry with j recent before you forget it.");
        if (effect.evicted)
            puts("Warning  Project limit reached. Dropped the oldest entry and any note it had.");
        if (ignored)
            puts("Warning  Git ignores this directory. Only the repository around it was paused.\n"
                 "         Run j departure here for the next step.");
    }
    return changed_history();
}

int workspace(int argc, char **argv)
{
    bool pause = !strcmp(argv[0], "pause"), resume = !strcmp(argv[0], "resume");
    bool forget = !strcmp(argv[0], "forget"), json = false, path = false;
    bool from_stdin = false, keep_note = false, changes = false;
    const char *arg = NULL, *project = NULL;
    if (argc == 2 && !strcmp(argv[1], "--help")) {
        puts("j pause [NOTE | --stdin | --keep-note] [--json]   Save context and up to 1024 note bytes\n"
             "  j pause -- \"-note\"   Save a note that starts with a dash\n"
             "j recent [--json]        List saved projects, newest first\n"
             "j resume [N | --project NAME | --project=NAME] [--path | [--changes] [--json]]\n"
             "  --changes   List committed path changes since pause, without the note\n"
             "j forget N | --project NAME | --project=NAME | --all   Remove saved context only");
        return 0;
    }
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--json") && !forget && !path && !json)
            json = true;
        else if (!strcmp(argv[i], "--path") && resume && !json && !path && !changes)
            path = true;
        else if (resume && !strcmp(argv[i], "--changes") && !path && !changes)
            changes = true;
        else if (pause && !strcmp(argv[i], "--stdin") && !from_stdin)
            from_stdin = true;
        else if (pause && !strcmp(argv[i], "--keep-note") && !keep_note)
            keep_note = true;
        else if ((resume || forget) && !project &&
                 !strncmp(argv[i], "--project=", sizeof "--project=" - 1) &&
                 argv[i][sizeof "--project=" - 1])
            project = argv[i] + sizeof "--project=" - 1;
        else if ((resume || forget) && !strcmp(argv[i], "--project") && !project &&
                 i + 1 < argc && *argv[i + 1] && argv[i + 1][0] != '-')
            project = argv[++i];
        else if (pause && !strcmp(argv[i], "--") && !arg && i + 2 == argc)
            arg = argv[++i];
        else if (!arg && (pause || resume || forget) &&
                 (argv[i][0] != '-' || (forget && !strcmp(argv[i], "--all"))))
            arg = argv[i];
        else
            goto usage;
    }
    if (pause) {
        if (arg && strlen(arg) > NOTE_LIMIT) {
            fprintf(stderr, "A note can contain at most %d bytes.\n", NOTE_LIMIT);
            return 64;
        }
        if ((arg && (keep_note || from_stdin)) ||
            (keep_note && from_stdin))
            goto usage;
        char input[NOTE_LIMIT + 3];
        if (from_stdin) {
            if (isatty(STDIN_FILENO)) {
                fputs("Pipe a note or redirect a file to j pause --stdin.\n", stderr);
                return 64;
            }
            int rc = read_note(input, sizeof input);
            if (rc == 2)
                return error_result(json, 2, CODE_OTHER,
                                    "Cannot read note from standard input.");
            if (rc) {
                fputs("Expected 1 to 1024 note bytes without NUL.\n", stderr);
                return 64;
            }
            arg = input;
        }
        return pause_project(arg ? arg : "", json, keep_note);
    }
    if (project && arg)
        goto usage;
    size_t number = 1;
    if (forget && !arg && !project)
        goto usage;
    if (arg) {
        if (forget && !strcmp(arg, "--all"))
            number = 0;
        else {
            if (!*arg || strspn(arg, "0123456789") != strlen(arg))
                goto usage;
            number = strtoul(arg, NULL, 10);
            if (!number || number > SESSION_LIMIT)
                goto usage;
        }
    }
    if (forget) {
        struct removal removed;
        int rc = project ? history_forget_project(project, &removed) :
                           history_forget(number, &removed);
        if (rc == HISTORY_BUSY)
            return error_result(false, 2, CODE_HISTORY_BUSY, busy);
        if (rc == 1)
            return error_result(false, 1, CODE_NO_UNIQUE_PROJECT, project ?
                "No unique saved project. Check j recent or use a longer path." :
                "No such saved project. Try j recent or j pause.");
        if (rc && rc != HISTORY_LEFTOVERS)
            return storage_error(false, "Cannot remove entry.");
        if (number || project) {
            fputs("Saved context removed for ", stdout);
            write_string(folder_name(removed.root), false);
            puts(". Worktrees are unchanged.");
        } else if (removed.unreadable)
            puts("Removed unreadable saved history. Worktrees are unchanged.");
        else
            printf("Removed %zu saved %s. Worktrees are unchanged.\n", removed.count,
                   removed.count == 1 ? "entry" : "entries");
        if (removed.leftovers)
            printf("Also erased %zu leftover session %s from interrupted saves.\n",
                   removed.leftovers, removed.leftovers == 1 ? "file" : "files");
        if (rc == HISTORY_LEFTOVERS)
            puts("Warning  Left unsafe entries named .sessions.* in " STATE_PLACE ". "
                 "They may hold saved notes. Inspect and remove them yourself.");
        return removed.count || removed.unreadable || removed.leftovers ? changed_history() : 0;
    }
    struct history *h = malloc(sizeof *h);
    if (!h)
        return error_result(json, 2, CODE_OTHER, "Out of memory.");
    if (history_load(h)) {
        int rc = storage_error(json, "Cannot read private history.");
        free(h);
        return rc;
    }
    int result = 0;
    if (project)
        number = history_project(h, project);
    if (!resume)
        recent(h, json);
    else if (!number)
        result = error_result(json, 1, CODE_NO_UNIQUE_PROJECT,
                              "No unique saved project. Check j recent or use a longer path.");
    else if (number > h->count)
        result = error_result(json, 1, CODE_NO_UNIQUE_PROJECT,
                              "No such saved project. Try j recent or j pause.");
    else if (changes) {
        const char *code, *error = show_changes(&h->items[number - 1], json, &code);
        const char *fact, *advice;
        if (error && !json && !strcmp(code, CODE_SAVED_COMMIT_MISSING) &&
            saved_commit_text(SAVED_COMMIT_MISSING, &fact, &advice)) {
            fprintf(stderr, "j: %s\n   %s\n", fact, advice); /* Fits 80 columns. */
            result = 2;
        } else if (error)
            result = error_result(json, 2, code, error);
    } else
        result = show_session(&h->items[number - 1], number, json, path);
    free(h);
    return result;
usage:
    fprintf(stderr, "Invalid arguments. See j %s --help.\n", argv[0]);
    if (pause && argc == 2 && argv[1][0] == '-')
        fputs("For a note starting with a dash, use j pause -- \"-note\".\n", stderr);
    return 64;
}

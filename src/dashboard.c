#define _XOPEN_SOURCE 700
#include "dashboard.h"
#include "codes.h"
#include "departure.h"
#include "overview.h"
#include "snapshot.h"
#include "terminal.h"
#include "workspace.h"
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

struct board {
    struct history history;
    struct session here;
    struct operation operation; /* No kind without a readable worktree. */
    long long taken;
    bool repo, failed, bare, tracking;
    const char *history_error; /* Code from codes.h, NULL when readable. */
    unsigned ahead, behind;
    const char *cause;      /* Why Git did not finish the failed inspection, or NULL. */
    const char *brief;      /* The same, or why it did not count commits. At most 19 columns. */
    const char *uncounted;  /* Set when Git failed instead of finding no upstream. */
    enum fetch_gap gap;     /* Unless GAP_NONE, the cached upstream says nothing. */
};

/* Call right after a failed Git query. Keep the first cause. */
static void failed_query(struct board *b, struct output *o)
{
    enum git_failure failure = git_last_failure();
    const char *cause = b->cause ? NULL : git_unfinished(o);
    if (!cause)
        return;
    b->cause = cause;
    b->brief = failure == GIT_TIMEOUT ? "Git timed out" :
               failure == GIT_KILLED ? "Git was killed" : "Git could not start";
}

static int refresh(struct board *b)
{
    struct output *o = malloc(sizeof *o);
    if (!o)
        return -1;
    b->taken = (long long)time(NULL);
    b->history_error = history_load(&b->history) ? state_failure_code() : NULL;
    b->repo = !snapshot_folders(&b->here, o, -1, NULL);
    if (!b->repo)
        failed_query(b, o);
    /* Never present the project around a damaged submodule as the current one. */
    if (b->repo && inside_unusable_submodule(o, b->here.root) > 0) {
        b->repo = false;
        *b->here.root = 0;
    }
    /* HEAD still resolves to an ID when its commit is missing. Exit 1 alone means unborn. */
    if (b->repo && !*b->here.head) {
        b->repo = GIT(o, "rev-parse", "--verify", "--quiet", "HEAD") == 1;
        if (!b->repo)
            failed_query(b, o);
    }
    b->failed = !b->repo && (*b->here.root || !worktree_absent(o));
    if (b->failed)
        failed_query(b, o);
    /* Git refused, and the files show why. A timeout proves neither. */
    b->bare = b->failed && !*b->here.root && repository_refused(o, -1) && bare_layout_here();
    if (b->repo)
        pending_operation(&b->operation, o, -1);
    if (b->repo && *b->here.head && *b->here.branch) {
        int rc = cached_counts(o, ".", &b->ahead, &b->behind);
        b->tracking = !rc;
        if (rc)
            failed_query(b, o);
        b->uncounted = rc == UPSTREAM_NOT_COMPARED ? "Upstream not compared" :
                       rc && b->cause ? "Upstream unknown" : NULL;
        /* The scan usually showed that no fetch setting excludes a branch. */
        if (!b->here.no_exclusion && !b->cause) {
            b->gap = current_exclusion(o);
            b->tracking = b->tracking && b->gap == GAP_NONE;
            if (b->gap == GAP_UNREAD) {
                failed_query(b, o);
                b->uncounted = "Upstream unknown";
            }
        }
    }
    free(o);
    return 0;
}

static void json_board(const struct board *b)
{
    fputs("{\"schema\":1,\"current\":", stdout);
    if (b->repo)
        current_json(&b->here);
    else
        fputs("null", stdout);
    operation_json(&b->operation);
    submodules_json(b->repo ? b->here.submodules : SUBMODULES_UNKNOWN);
    fputs(",\"cached_upstream\":", stdout);
    if (b->tracking)
        printf("{\"ahead\":%u,\"behind\":%u}", b->ahead, b->behind);
    else
        fputs("null", stdout);
    fputs(",\"sessions\":", stdout);
    if (b->history_error)
        fputs("null", stdout);
    else
        recent_json(&b->history);
    printf(",\"history_available\":%s,\"repository_unreadable\":%s",
           b->history_error ? "false" : "true", b->failed ? "true" : "false");
    if (b->history_error)
        printf(",\"error_code\":\"%s\"}\n", b->history_error);
    else
        printf(",\"state_exists\":%s}\n", b->history.state_exists ? "true" : "false");
}

static const char *status(const struct session *s)
{
    return s->staged < 0 ? "unknown" :
           s->staged || s->modified || s->untracked ? "edits" : "clean";
}

/* Work to finish, or missing evidence that there is none. */
static bool unsettled(const struct operation *op)
{
    return !op->kind || operation_pending(op);
}

/* Below this width the compact view puts names and counts on separate lines.
 * Interactive frames have a fixed height and refuse such a width. */
static bool stacked(const struct screen *v)
{
    return !v->interactive && v->width < 38;
}

/* Print items separated by wide gaps, starting at this column. The compact view
 * moves what does not fit to another line instead of clipping it. */
static void items(const struct screen *v, const char *text, int column)
{
    if (v->interactive) {
        field(text, v->width - column - 1, false);
        return;
    }
    int indent = stacked(v) ? 2 : 12, gap = 0;
    while (*text) {
        const char *end = strstr(text, "  ");
        int size = (int)(end ? (size_t)(end - text) : strlen(text));
        if (column > indent && column + gap + size >= v->width) {
            printf("\n%*s", indent, "");
            column = indent;
            gap = 0;
        }
        printf("%*s%.*s", gap, "", size, text);
        column += gap + size;
        text += size;
        gap = (int)strspn(text, " ");
        text += gap;
    }
}

/* The line for submodule folders. The smallest terminal has room for one warning, so
 * an unsettled operation comes first there. */
static const char *folder_line(const struct board *b, const struct screen *v)
{
    return !b->repo || (v->interactive && v->rows < 15 && unsettled(&b->operation)) ? NULL :
           submodule_warning(&b->here, v->width - (stacked(v) ? 3 : 13));
}

/* Whether the NOW section adds a line beyond the two-line fallback. */
static bool current(const struct board *b, const struct screen *v)
{
    const struct session *s = &b->here;
    label(v, "NOW");
    if (b->failed) {
        bool gone = folder_gone();
        puts("Git worktree unavailable");
        if (gone)
            puts(v->width < 64 ? "            Folder deleted/replaced.\n"
                                 "            Enter the project again." :
                                 "            The current folder was deleted or replaced.\n"
                                 "            Enter the project folder again.");
        else if (b->bare)
            puts(v->width < 64 ? "            Bare layout not opened.\n"
                                 "            GIT_DIR, only if trusted." :
                                 "            Bare repository layout, not opened.\n"
                                 "            If you trust it, name it with GIT_DIR.");
        else if (b->cause)
            printf("            %s.\n", v->width < 64 ? b->brief : b->cause);
        else
            puts(v->width < 64 ? "            Git inspection failed." :
             *s->root ? "            Inspection failed. Cannot read branch or commit." :
                        "            Inspection failed. Check Git and repository access.");
        return gone || b->bare;
    }
    if (!b->repo) {
        puts("No active Git worktree");
        puts(v->width >= 52 ? "            Open a clone to inspect local changes." :
                              "            Open a trusted clone.");
        return false;
    }
    bool stack = stacked(v);
    int indent = stack ? 2 : 12, room = v->width - indent - 1;
    if (stack)
        fputs("\n  ", stdout);
    paint(v, TITLE);
    project_field(&b->history, s->root, stack ? room : room / 2 - 2, false);
    paint(v, MUTED);
    fputs(stack ? "\n  " : "  /  ", stdout);
    paint(v, NORMAL);
    field(*s->branch ? s->branch : "detached", stack ? room : room / 2 - 4, false);
    printf("\n%*s%.9s%s", indent, "", *s->head ? s->head : "unborn", stack ? "\n  " : "   ");
    int column = stack ? indent : 24;
    char conflicts[32], changes[128];
    conflict_label(s, v->width >= 72 ? "   " : "  ", conflicts);
    if (s->staged < 0) {
        paint(v, REVIEW);
        char cause[48];
        scan_text(s, v->width - column - 1 - (int)strlen(conflicts), cause);
        snprintf(changes, sizeof changes, "%s%s", conflicts, cause);
        items(v, changes, column);
    } else if (s->staged || s->modified || s->untracked) {
        paint(v, REVIEW);
        /* A conflict count needs room taken from the long labels. */
        snprintf(changes, sizeof changes, v->width >= (*conflicts ? 72 : 60) ?
                 "%s%d staged   %d modified   %d new" : "%sS%d  M%d  ?%d",
                 conflicts, s->staged, s->modified, s->untracked);
        items(v, changes, column);
    } else {
        paint(v, unsettled(&b->operation) || b->here.submodules ? NORMAL : GOOD);
        fputs(v->width >= 39 ? "clean worktree" : "clean", stdout);
    }
    paint(v, NORMAL);
    putchar('\n');
    if (unsettled(&b->operation)) {
        char text[80];
        operation_text(&b->operation, room, text);
        printf("%*s", indent, "");
        paint(v, b->operation.kind ? REVIEW : UNKNOWN_STYLE);
        field(text, room, false);
        paint(v, NORMAL);
        putchar('\n');
    }
    const char *folders = folder_line(b, v);
    if (folders) {
        printf("%*s", indent, "");
        paint(v, b->here.submodules < 0 ? UNKNOWN_STYLE : REVIEW);
        puts(folders);
        paint(v, NORMAL);
    }
    label(v, "CACHED");
    if (b->tracking) {
        char counts[64];
        snprintf(counts, sizeof counts, "%u ahead   %u behind", b->ahead, b->behind);
        items(v, counts, 12);
        putchar('\n');
    } else if (b->gap == GAP_EXCLUDED)
        puts(v->width >= 53 ? "Upstream left out by the fetch settings" : "Upstream not fetched");
    else if (b->uncounted) {
        char text[64];
        snprintf(text, sizeof text, "%s   %s", b->uncounted,
                 b->brief && v->width >= 56 ? b->brief : "");
        items(v, text, 12);
        putchar('\n');
    } else
        puts("No upstream evidence");
    return true;
}

/* Name the cause of unreadable history within a 38-column view. */
static void history_problem(const char *code, bool wide)
{
    if (!strcmp(code, CODE_HISTORY_DAMAGED))
        puts(wide ? "Saved history is damaged or incompatible." : "Saved history damaged");
    else if (!strcmp(code, CODE_STATE_UNSAFE))
        puts(wide ? "History unavailable. Check permissions." : "Check history permissions");
    else if (!strcmp(code, CODE_STATE_LOCATION))
        puts(wide ? "No usable state location. Check HOME." : "No usable state location");
    else
        puts("History unavailable");
}

/* Leave out the year only while it is the year of the snapshot. Both forms of a
 * readable date fit in 11 columns. */
static void pause_date(long long saved, long long taken)
{
    char date[32], now[32];
    local_date(saved, date);
    local_date(taken, now);
    if (strlen(date) != 16)
        printf("  %.11s", date);
    else if (strncmp(date, now, 5))
        printf("  %.10s", date);
    else
        printf("  %s", date + 5);
}

/* Return the line of the selection marker in this section, or 0 without one. */
static int projects(const struct board *b, const struct screen *v)
{
    size_t count = b->history.count;
    label(v, "RECENT");
    if (b->history_error) {
        history_problem(b->history_error, v->width >= 54);
        return 0;
    }
    if (!count) {
        puts("No saved projects yet");
        puts(v->width >= 42 ? "            j pause \"Finish edge cases\"" : "            j pause \"Next step\"");
        return 0;
    }
    bool crowded = b->repo && unsettled(&b->operation) && folder_line(b, v);
    int capacity = v->interactive ? v->rows - 13 - crowded : 5;
    if (capacity < 1)
        capacity = 1;
    size_t from = v->selected / capacity * capacity;
    size_t to = from + (size_t)capacity;
    if (to > count)
        to = count;
    bool stack = stacked(v);
    int name = (v->width - (v->width >= 62 ? 36 : 21)) / 2;
    paint(v, MUTED);
    /* Head the status column: these counts were recorded by j pause. */
    char heading[80];
    int used = snprintf(heading, sizeof heading, "%zu-%zu of %zu", from + 1, to, count);
    if (stack) {
        strcat(heading, "  at pause");
        items(v, heading, 12);
        putchar('\n');
    } else {
        int gap = 1 + 2 * name - used;
        printf("%s%*sat pause\n", heading, gap > 2 ? gap : 2, "");
    }
    paint(v, NORMAL);
    for (size_t i = from; i < to; i++) {
        const struct session *s = &b->history.items[i];
        bool active = v->interactive && v->selected == i;
        paint(v, active ? SELECTED : MUTED);
        printf("  %s %2zu   ", active ? ">" : " ", i + 1);
        paint(v, active ? SELECTED : TITLE);
        project_field(&b->history, s->root, stack ? v->width - 10 : name, !stack);
        fputs(stack ? "\n  " : "  ", stdout);
        paint(v, NORMAL);
        field(*s->branch ? s->branch : "detached", stack ? v->width - 12 : name, true);
        paint(v, s->staged == 0 && !s->modified && !s->untracked ? GOOD : REVIEW);
        printf("  %-7s", status(s));
        paint(v, MUTED);
        if (v->width >= 62)
            pause_date(s->saved, b->taken);
        paint(v, NORMAL);
        putchar('\n');
    }
    return 2 + (int)(v->selected - from);
}

/* After Git did not finish, no advice about damage applies. */
static void unfinished_next(const struct board *b, const struct screen *v,
                            const char *otherwise)
{
    bool slow = b->cause && strstr(b->cause, "JALONNE_GIT_TIMEOUT");
    puts(!b->cause ? otherwise : slow && v->width > 53 ?
         "j doctor   /   see JALONNE_GIT_TIMEOUT" : "j doctor");
}

static void draw(const struct board *b, const struct screen *v)
{
    char date[32];
    local_date(b->taken, date);
    /* Interactive redraws reuse the snapshot, so date it instead of the screen. */
    bool narrow = v->interactive && v->width < 48;
    if (v->interactive)
        fputs("\033[H\033[2J", stdout);
    paint(v, ACCENT);
    fputs("  JALONNE", stdout);
    paint(v, MUTED);
    fputs(narrow ? " / OFFLINE" : "   /   OFFLINE", stdout);
    if (v->interactive) {
        char stamp[40];
        snprintf(stamp, sizeof stamp, "as of %s",
                 narrow && strlen(date) == 16 ? date + 5 : date);
        if (v->width >= 38)
            printf("%*s", v->width - (narrow ? 20 : 25), stamp);
    } else if (v->width > 44)
        printf("%*s", v->width - 25, date);
    paint(v, NORMAL);
    putchar('\n');
    if (v->interactive && (v->rows < 14 || v->width < 38)) {
        puts("  Resize to 38 x 14.  q quit");
        place_cursor(1, 1);
        return;
    }
    rule(v);
    bool extra = current(b, v);
    /* The first warning takes the place of this blank line, so that the smallest
     * terminal still fits and the selected row does not move. */
    bool pending = b->repo && unsettled(&b->operation), folders = folder_line(b, v);
    if (!v->interactive || (!pending && !folders))
        putchar('\n');
    int marker = projects(b, v);
    putchar('\n');
    label(v, "NEXT");
    if (b->failed)
        unfinished_next(b, v, *b->here.root ? "j doctor   /   git fsck" : "j doctor");
    else if (b->history_error) /* A pause would fail. Recent explains the way back. */
        puts(v->width >= 48 ? "j recent   /   explains this error" : "j recent");
    else if (!b->repo)
        puts(b->history.count ? "j resume 1" : "cd to your project");
    else if (b->here.conflicts > 0 || operation_pending(&b->operation))
        puts("git status");
    else if (b->here.submodules > 0)
        puts("j departure");
    else if (b->here.staged < 0)
        puts(v->width > 53 ? scan_cause(&b->here)->next : scan_cause(&b->here)->narrow);
    else if (!b->operation.kind || b->here.submodules == SUBMODULES_UNKNOWN)
        puts("j departure");
    else if (b->here.hidden)
        puts("git ls-files -v :/");
    else if (b->here.staged || b->here.modified || b->here.untracked)
        puts("git status --short");
    else if (b->cause)
        unfinished_next(b, v, NULL);
    else if (b->gap != GAP_NONE) /* Departure explains the setting. */
        puts("j departure");
    else if (b->tracking && (b->ahead || b->behind))
        puts(v->width >= 45 ? "j receipt   /   check live ref" : "j receipt (live)");
    else {
        size_t i = 0;
        while (i < b->history.count && strcmp(b->history.items[i].root, b->here.root))
            i++;
        if (i == b->history.count)
            puts("j pause \"Next step\"");
        else {
            const struct session *saved = &b->history.items[i];
            bool changed = strcmp(saved->head, b->here.head) || strcmp(saved->branch, b->here.branch);
            if (changed)
                printf(v->width >= 48 ? "j resume %zu   /   revision changed\n"
                                      : "j resume %zu  /  changed\n",
                       i + 1);
            else if (*saved->note)
                printf(v->width >= 48 ? "j resume %zu   /   read note\n"
                                      : "j resume %zu  /  note\n",
                       i + 1);
            else
                printf("j resume %zu\n", i + 1);
        }
    }
    rule(v);
    if (v->interactive) {
        if (v->width >= 71)
            puts("  j/k move  Enter open  c changes  s sweep  d depart  r reload  q quit");
        else
            puts("  j/k move  Enter  c paths  s sweep\n"
                 "  d depart  r reload  q quit");
        /* The current section reports its extra line, if any. */
        if (marker)
            place_cursor(5 + extra + (pending && folders) + marker, 3);
        else
            place_cursor(1, 1);
    }
    else {
        puts(v->width >= 60 ? "  j -i   browse     j recent   list     j --help   commands" :
                              "  j -i   browse    j --help   help");
        paint(v, MUTED);
        puts(v->width >= 66 ? "  j departure   before leaving     j receipt --offline   local" :
                              "  j receipt --offline   local checks");
        paint(v, NORMAL);
    }
}

/* Evidence behind one open view, collected once. Paging and resizing only lay
 * it out again, so they never run Git or mix two inspections. */
struct page {
    struct report report;       /* First member, add_check receives it. */
    FILE *review, *rest;
    unsigned alerts, unknown;
    struct session now;
    struct operation operation;
    enum saved_worktree_state state;
    enum saved_commit commit;
    char cause[96];             /* Saved context only: warning when Git gave no commit. */
    char *text;
    size_t first, room, total;  /* Rows, as last drawn. */
    struct history *latest;     /* Saved context only: history as it opened. */
    size_t entry;               /* Its entry there, unless stale says why not. */
    const char *stale;
};

static void add_check(struct report *r, enum state state, const char *id, const char *detail)
{
    struct page *p = (struct page *)r;
    bool passed = state == PASS || state == SKIPPED;
    FILE *out = passed ? p->rest : p->review;
    if (!id) {
        fputs("         ", out);
        write_text(out, detail, false);
        fputc('\n', out);
        return;
    }
    p->unknown += state == UNKNOWN;
    p->alerts += !passed && state != UNKNOWN;
    fprintf(out, "%-8s %-16s ", state_name(state), id);
    write_text(out, detail, false);
    fputc('\n', out);
}

static int finish(FILE *out)
{
    int failed = ferror(out);
    return fclose(out) || failed;
}

/* Lines needing review come first. The caller frees p->text. */
static int load_departure(struct page *p)
{
    char *rest = NULL;
    size_t length, unused;
    p->report.row = add_check;
    p->review = open_memstream(&p->text, &length);
    p->rest = open_memstream(&rest, &unused);
    int failed = !p->review || !p->rest;
    if (!failed)
        departure_inspect(&p->report, NULL);
    if (p->rest && finish(p->rest))
        failed = 1;
    if (!failed)
        fprintf(p->review, "%sCached refs only. Push destination may differ. Try j receipt.\n",
                rest);
    if (p->review && finish(p->review))
        failed = 1;
    free(rest);
    return failed;
}

static void write_counts(FILE *out, const struct session *s)
{
    char conflicts[32];
    conflict_label(s, "  ", conflicts);
    fputs(conflicts, out);
    if (s->staged < 0)
        fputs("changes unknown\n", out);
    else if (!s->staged && !s->modified && !s->untracked)
        fputs("clean\n", out);
    else
        fprintf(out, "%d staged  %d modified  %d untracked\n",
                s->staged, s->modified, s->untracked);
}

/* Revisions and warnings are drawn apart. The rest may need several pages. */
static int load_detail(struct page *p, const struct session *s)
{
    if (!saved_git_allowed())
        return 0;
    struct output *o = malloc(sizeof *o);
    if (!o)
        return -1;
    /* If the folder cannot be opened, no Git runs. The list's last call is not the cause. */
    git_forget_failure();
    p->state = session_now(s, &p->now, o, &p->operation, &p->commit, NULL);
    if (p->state != SAVED_WORKTREE_AVAILABLE) {
        /* The words of plain resume. Ask before any other Git call. */
        bool error = p->state == SAVED_WORKTREE_ERROR;
        const char *unfinished = error ? git_unfinished(o) : NULL;
        snprintf(p->cause, sizeof p->cause, "Warning  %s%s", unfinished ? unfinished :
                 *p->now.root ? "Current commit unreadable." :
                 error && git_unsupported(o) ? GIT_REQUIRED_SENTENCE :
                 "Saved worktree unavailable.", unfinished ? "." : "");
    }
    free(o);
    size_t length;
    FILE *out = open_memstream(&p->text, &length);
    if (!out)
        return -1;
    const char *fact, *advice;
    if (saved_commit_text(p->commit, &fact, &advice))
        fprintf(out, "Warning  %s %s\n", fact, advice);
    char date[32];
    local_date(s->saved, date);
    fprintf(out, "Paused   %s   ", date);
    write_counts(out, s);
    if (p->state == SAVED_WORKTREE_AVAILABLE) {
        fputs("Current  ", out);
        write_counts(out, &p->now);
        const struct scan_cause *cause = scan_cause(&p->now);
        if (cause)
            fprintf(out, "Warning  %s\n", cause->why.text);
        const char *folders = submodule_warning(&p->now, 80);
        if (folders)
            fprintf(out, "Warning  %s\n", folders);
    }
    if (*s->note) {
        fputs("Note     ", out);
        write_note(out, s->note);
        fputc('\n', out);
    }
    /* The header clips long branch names. */
    if (*s->branch) {
        fputs("Branch   ", out);
        write_text(out, s->branch, false);
        fputc('\n', out);
    }
    if (p->state == SAVED_WORKTREE_AVAILABLE && *p->now.branch &&
        strcmp(s->branch, p->now.branch)) {
        fputs("Now on   ", out);
        write_text(out, p->now.branch, false);
        fputc('\n', out);
    }
    fputs("Path     ", out);
    write_text(out, s->root, false);
    fputc('\n', out);
    return finish(out);
}

/* Show the entry as saved now, which may not be the one the list read. */
static int load_context(struct page *p, const char *root)
{
    p->latest = malloc(sizeof *p->latest);
    if (!p->latest)
        return -1;
    p->stale = history_reread(p->latest, root, &p->entry);
    if (!p->stale)
        return load_detail(p, &p->latest->items[p->entry]);
    size_t length;
    FILE *out = open_memstream(&p->text, &length);
    if (!out)
        return -1;
    fprintf(out, "Warning  %s\n%s\n", p->stale, STALE_NEXT);
    return finish(out);
}

/* Bytes that fit in one row, preferably ending at a space. */
static size_t row_length(const char *p, int width)
{
    size_t used = 0, space = 0;
    int cells = 0;
    while (p[used] && p[used] != '\n') {
        int size;
        bool unsafe; /* The text is already escaped. */
        size_t n = glyph(p + used, &size, &unsafe);
        if (cells + size > width)
            return space && p[used] != ' ' ? space : used;
        if (p[used] == ' ' && cells > width / 2)
            space = used;
        cells += size;
        used += n;
    }
    return used;
}

/* Wrap escaped text under its nine-column labels. Print up to room rows
 * starting at first and return the total number of rows. */
static size_t rows(const char *p, int width, size_t first, size_t room)
{
    enum { INDENT = 9 };
    size_t row = 0;
    bool wrapped = false;
    while (p && *p) {
        size_t n = row_length(p, width - (wrapped ? INDENT : 0));
        if (row >= first && row - first < room)
            printf("%*s%.*s\n", wrapped ? INDENT : 0, "", (int)n, p);
        row++;
        p += n;
        wrapped = *p && *p != '\n';
        if (*p == '\n' || *p == ' ')
            p++;
    }
    return row;
}

static void revision(const char *name, const struct session *s, const struct screen *v)
{
    printf("%-9s", name);
    field(*s->branch ? s->branch : "detached", v->width - 22, false);
    printf("  %.10s\n", *s->head ? s->head : "unborn");
}

/* Both headers return their row count and stay on every page. */
static int detail_header(const struct page *p, const struct history *h,
                         const struct session *s, const struct screen *v)
{
    if (!saved_git_allowed()) {
        puts("RESUME   Git path overrides set");
        return 1;
    }
    fputs("RESUME   ", stdout);
    project_field(h, s->root, v->width - 10, false);
    putchar('\n');
    if (p->stale)
        return 1;
    revision("Saved", s, v);
    bool available = p->state == SAVED_WORKTREE_AVAILABLE;
    int used = 2;
    if (available) {
        revision("Now", &p->now, v);
        used++;
        if (unsettled(&p->operation)) {
            char text[80];
            operation_text(&p->operation, v->width - 10, text);
            paint(v, p->operation.kind ? REVIEW : UNKNOWN_STYLE);
            fputs("Warning  ", stdout);
            field(text, v->width - 10, false);
            paint(v, NORMAL);
            putchar('\n');
            used++;
        }
        if (!strcmp(s->head, p->now.head) && !strcmp(s->branch, p->now.branch))
            return used;
    }
    paint(v, REVIEW);
    used += (int)rows(!available ? p->cause :
                      v->width > 46 ? "Warning  Branch or commit changed since pause." :
                                      "Warning  Branch or commit changed.",
                      v->width - 1, 0, SIZE_MAX);
    paint(v, NORMAL);
    return used;
}

static int departure_header(const struct page *p, const struct history *h,
                            const struct session *here, const struct screen *v)
{
    fputs("Current worktree: ", stdout);
    project_field(h, here->root, v->width - 19, false);
    puts("\nJalonne | Departure check");
    paint(v, p->unknown ? UNKNOWN_STYLE : p->alerts ? REVIEW : GOOD);
    printf("%u alert%s   %u unknown", p->alerts, p->alerts == 1 ? "" : "s", p->unknown);
    paint(v, NORMAL);
    putchar('\n');
    return 3;
}

static void draw_page(struct page *p, const struct board *b, bool departing,
                      const struct screen *v)
{
    fputs("\033[H\033[2J", stdout);
    const struct history *h = &b->history;
    int used;
    if (departing)
        used = departure_header(p, h, &b->here, v);
    else if (p->stale) /* Only its name: the list's entry is not current. */
        used = detail_header(p, h, &h->items[v->selected], v);
    else
        used = detail_header(p, p->latest, &p->latest->items[p->entry], v);
    rule(v);
    /* The rule, two footer rows and the cursor row also need space. */
    size_t room = (size_t)(v->rows - used - 4);
    size_t total = rows(p->text, v->width - 1, 0, 0);
    if (p->first >= total)
        p->first = total ? total - 1 : 0;
    /* Start on a whole page after a resize. Arrows may stop between two. */
    if (room != p->room || total != p->total)
        p->first -= p->first % room;
    p->room = room;
    p->total = total;
    rows(p->text, v->width - 1, p->first, room);
    bool more = total - p->first > room;
    if (total > room)
        printf("  %s  %zu-%zu of %zu   j/k page", more ? "MORE" : "END ",
               p->first + 1, more ? p->first + room : total, total);
    puts("\n  Enter back    q quit");
    place_cursor(1, 1);
}

static void show_checking(void)
{
    puts("\033[H\033[2J  Checking locally. Esc cancel");
}

static int browse(struct board *b, struct screen *v)
{
    if (terminal_open())
        return 2;
    enum { LIST, DETAIL, DEPARTURE } view = LIST;
    int result = 0;
    struct page page = {0};
    for (;;) {
        dimensions(v);
        bool small = v->width < 38 || v->rows < 14;
        if (small || view == LIST)
            draw(b, v);
        else
            draw_page(&page, b, view == DEPARTURE, v);
        if (fflush(stdout) == EOF) {
            result = 2;
            break;
        }
        int key;
        do {
            key = terminal_key();
        } while (key >= 0 && view != LIST && key != 'q' && key != 27 &&
                 key != '\n' && key != 'w' && key != 'r' && key != 'j' && key != 'k' &&
                 key != KEY_UP && key != KEY_DOWN);
        if (key == 'q' || key < 0)
            break;
        bool changes = key == 'c' && b->history.count;
        if ((key == 's' || changes) && !small && !b->history_error && view == LIST) {
            int action = changes ? browse_changes(&b->history, v)
                                 : overview(&b->history, v);
            if (action) {
                result = action == 2 ? 2 : 0;
                break;
            }
        } else if (key == 'r') {
            /* Replace the board only after a reload that was not cancelled. */
            struct board *next = calloc(1, sizeof *next);
            show_checking();
            cancel_begin();
            bool failed = !next || refresh(next);
            int stop = cancel_end();
            if (!failed && !stop) {
                /* Stay on the same project when its position changed. */
                size_t same = 0;
                for (size_t i = 0; v->selected < b->history.count && i < next->history.count; i++)
                    if (!strcmp(next->history.items[i].root,
                                b->history.items[v->selected].root))
                        same = i;
                *b = *next;
                v->selected = same;
            }
            free(next);
            if (failed) {
                result = 2;
                break;
            }
            if (stop && stop != 27)
                break;
            view = LIST;
        } else if (key == 27 || key == '\n') {
            /* Escape does nothing here. On a slow link it can be the start of an
             * arrow key whose other bytes come after the wait in terminal_key. */
            if (view != LIST)
                view = LIST;
            else if (key == '\n' && b->history.count && !small)
                view = DETAIL;
        } else if (view != LIST) {
            if (!small && key != 'w')
                page.first = scroll(page.first, key, page.room, page.total);
            continue;
        } else if (key == 'd' && !small && (b->repo || *b->here.root))
            view = DEPARTURE;
        else if ((key == 'j' || key == KEY_DOWN) && v->selected + 1 < b->history.count)
            v->selected++;
        else if ((key == 'k' || key == KEY_UP) && v->selected)
            v->selected--;
        if (view != LIST) {
            free(page.text);
            free(page.latest);
            page = (struct page){0};
            show_checking();
            cancel_begin();
            bool failed = view == DETAIL ?
                          load_context(&page, b->history.items[v->selected].root) :
                          load_departure(&page);
            int stop = cancel_end();
            if (stop && stop != 27)
                break;
            if (stop) {
                /* A stopped inspection is partial, so never show its rows. */
                view = LIST;
            } else if (failed) {
                result = 2;
                break;
            }
        }
    }
    free(page.text);
    free(page.latest);
    terminal_close();
    return result;
}

int dashboard(int argc, char **argv)
{
    bool json = false, plain = false, interactive = false;
    if (argc == 1) {
        json = !strcmp(argv[0], "--json");
        plain = !strcmp(argv[0], "--plain");
        interactive = !strcmp(argv[0], "-i") || !strcmp(argv[0], "--interactive");
        if (!strcmp(argv[0], "--help")) {
            puts("j dashboard [--plain | --json | --interactive]\n"
                 "Read local Git state and saved projects. Use j -i to browse.\n"
                 "Keys: j/k move, Enter open, c committed paths, s sweep (f filter alerts),\n"
                 "d departure check, r reload, q quit.\n"
                 "In opened views, j/k turn a page and arrows move one row.");
            return 0;
        }
    }
    const char *term = getenv("TERM");
    bool capable = term && *term && strcmp(term, "dumb");
    bool output = isatty(STDOUT_FILENO), tty = output && capable;
    if (argc && !json && !plain && !interactive) {
        fputs(argc == 1 ? "Invalid arguments: unknown option. See j dashboard --help.\n"
                        : "Invalid arguments: use only one option. See j dashboard --help.\n",
              stderr);
        return 64;
    }
    if (interactive && (!tty || !isatty(STDIN_FILENO))) {
        fputs(capable || !output || !isatty(STDIN_FILENO) ?
              "Interactive mode needs a terminal. See j dashboard --help.\n" :
              "Interactive mode needs TERM to name your terminal type. Set it, or use j --plain.\n",
              stderr);
        return 64;
    }
    struct screen v = {.interactive = interactive, .color = tty && !plain && !getenv("NO_COLOR"),
                       .utf8 = tty && !plain && MB_CUR_MAX > 1};
    dimensions(&v);
    struct board *b = calloc(1, sizeof *b);
    /* The terminal is still in its normal mode, so Ctrl-C needs no cleanup. */
    static const char starting[] = "Checking locally. Ctrl-C cancel";
    if (interactive) {
        fputs(starting, stdout);
        fflush(stdout);
    }
    bool failed = !b || refresh(b);
    if (interactive)
        printf("\r%*s\r", (int)(sizeof starting - 1), "");
    if (failed) {
        free(b);
        return 2;
    }
    int result = 0;
    if (json)
        json_board(b);
    else if (interactive)
        result = browse(b, &v);
    else
        draw(b, &v);
    if (b->history_error || (b->failed && !interactive))
        result = 2;
    free(b);
    return result;
}

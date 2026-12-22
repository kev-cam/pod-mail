/* mailhub desktop: tell the cache watcher about each message Thunderbird
 * stores.
 *
 * Preloaded into Thunderbird (LD_PRELOAD, by mailhub-thunderbird). With the
 * Maildir message store, Thunderbird writes a message into <folder>/tmp/ and
 * renames it into <folder>/cur/ when it is complete; this library sees that
 * rename and appends the new path, one per line, to the file named by
 * MAILHUB_TBWATCH_LOG, where mailhub-tbwatch picks it up. Every other call is
 * passed straight on; without MAILHUB_TBWATCH_LOG it only passes calls on.
 *
 * rename() and renameat() are defined here, not patched into the libraries
 * already loaded, so that libraries Thunderbird loads later (libxul.so)
 * resolve to them as well.
 *
 * Part of pod-mail, GPLv3 (see LICENSE).
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef int (*rename_fn)(const char *, const char *);
typedef int (*renameat_fn)(int, const char *, int, const char *);
typedef int (*renameat2_fn)(int, const char *, int, const char *, unsigned int);

/* The path as written, or made absolute against dirfd. */
static const char *full_path(int dirfd, const char *path, char *buf, size_t len)
{
    char link[64], dir[PATH_MAX];
    ssize_t n;

    if (path[0] == '/')
        return path;
    if (dirfd == AT_FDCWD) {
        if (!getcwd(dir, sizeof dir))
            return NULL;
        n = (ssize_t)strlen(dir);
    } else {
        snprintf(link, sizeof link, "/proc/self/fd/%d", dirfd);
        n = readlink(link, dir, sizeof dir - 1);
        if (n <= 0)
            return NULL;
        dir[n] = 0;
    }
    if ((size_t)snprintf(buf, len, "%s/%s", dir, path) >= len)
        return NULL;
    return buf;
}

/* Whether the directory a path is in is called name. */
static int parent_is(const char *path, const char *name)
{
    const char *slash = strrchr(path, '/'), *p;
    size_t n = strlen(name);

    if (!slash || slash == path)
        return 0;
    for (p = slash - 1; p > path && *p != '/'; p--)
        ;
    return *p == '/' && (size_t)(slash - p - 1) == n && !strncmp(p + 1, name, n);
}

/* A message moved from a Maildir tmp/ into cur/ (or new/) is complete. */
static int is_delivery(const char *from, const char *to)
{
    return from && to && parent_is(from, "tmp")
        && (parent_is(to, "cur") || parent_is(to, "new"))
        && !strchr(to, '\n');
}

static void note(int olddirfd, const char *oldpath, int newdirfd, const char *newpath)
{
    const char *log = getenv("MAILHUB_TBWATCH_LOG");
    char obuf[PATH_MAX], nbuf[PATH_MAX], line[PATH_MAX + 1];
    const char *from, *to;
    int fd, saved = errno;
    size_t n;

    if (!log || !*log || !oldpath || !newpath)
        return;
    from = full_path(olddirfd, oldpath, obuf, sizeof obuf);
    to = full_path(newdirfd, newpath, nbuf, sizeof nbuf);
    if (is_delivery(from, to)) {
        n = (size_t)snprintf(line, sizeof line, "%s\n", to);
        if (n < sizeof line) {
            /* one write to a file opened for appending: lines from several
             * threads or processes do not mix */
            fd = open(log, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0600);
            if (fd >= 0) {
                if (write(fd, line, n) < 0) { /* nothing to do: the watcher's scan finds it */ }
                close(fd);
            }
        }
    }
    errno = saved;
}

int rename(const char *oldpath, const char *newpath)
{
    static rename_fn real;
    int r;

    if (!real)
        real = (rename_fn)dlsym(RTLD_NEXT, "rename");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    r = real(oldpath, newpath);
    if (r == 0)
        note(AT_FDCWD, oldpath, AT_FDCWD, newpath);
    return r;
}

int renameat(int olddirfd, const char *oldpath, int newdirfd, const char *newpath)
{
    static renameat_fn real;
    int r;

    if (!real)
        real = (renameat_fn)dlsym(RTLD_NEXT, "renameat");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    r = real(olddirfd, oldpath, newdirfd, newpath);
    if (r == 0)
        note(olddirfd, oldpath, newdirfd, newpath);
    return r;
}

int renameat2(int olddirfd, const char *oldpath, int newdirfd, const char *newpath, unsigned int flags)
{
    static renameat2_fn real;
    int r;

    if (!real)
        real = (renameat2_fn)dlsym(RTLD_NEXT, "renameat2");
    if (!real) {
        errno = ENOSYS;
        return -1;
    }
    r = real(olddirfd, oldpath, newdirfd, newpath, flags);
    if (r == 0)
        note(olddirfd, oldpath, newdirfd, newpath);
    return r;
}

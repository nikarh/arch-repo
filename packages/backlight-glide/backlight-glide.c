// backlight-glide: the brightness keys of a laptop, like a Mac's. The screen glides to the new brightness instead of
// jumping, and a notification's number and bar follow it.
//
//   backlight-glide up|down
//
// A press connects to the glide's socket in $XDG_RUNTIME_DIR, hands it the press and waits for it to be taken. When
// no glide runs, the press becomes one: it takes a lock, listens on the socket, and forks into the background. The
// glide does everything in one process, talking to logind (which lets the session set its backlight, no permissions
// needed) and to the notifications over D-Bus, and exits after a while without presses.
//
// Levels (0-1000) are even to the eye: the level is the cube root of the backlight's value, as lightness is of
// luminance, so a step near the bottom changes the backlight far less than one near the top. 0 is the dimmest that is
// still lit (a backlight value of 1), never off.
//
// A tap is one of 16 steps, as on a Mac. A held key is repeated by the laptop's firmware, not by the compositor, and
// the firmware sends each press with its release at once: nothing says that a key is still held, or when it is let
// go. The first repeat comes 500 ms after the press, then one every 250 ms. So each press glides to its target in
// exactly the time until the next repeat would come: a tap over 500 ms, leaving fast and slowing down (still moving
// when the first repeat would come), a repeat over 250 ms at a speed that grows as the key is held, from one end to the other about 1.4 s after the press. A press is a
// repeat only in the firmware's rhythm, so quick taps are a step each. The screen
// starts moving at once and doesn't stop while the key is held; after letting go it goes on to the last target, at
// most 250 ms of the glide.
//
// Races between processes: only the holder of the lock listens on the socket, and it removes the socket before it
// closes it and lets the lock go, so a press either reaches a glide that takes it (and answers) or retries.

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <systemd/sd-bus.h>
#include <time.h>
#include <unistd.h>

#define LEVELS 1000.0
#define TAP (LEVELS / 16.0)
// Held, it speeds up: 1200 levels a second once the firmware's rhythm shows the key is held, 1500 more each second
// after, from one end to the other about 1.4 s after the press
#define SPEED (LEVELS * 1.2)
#define ACCELERATION (LEVELS * 1.5)
#define SPEED_MAX (LEVELS * 2.5)
#define TAP_LEFT 0.3        // how fast a tap still moves when the first repeat would come, of its average speed
#define DELAY 0.5           // when the firmware repeats a held key the first time, in s
#define REPEAT 0.25         // and then how often
// The firmware's repeats come in a rhythm a person's taps don't: the first exactly DELAY after the press, the next
// ones exactly REPEAT apart. A press counts as one only within these windows (process start-up jitter included);
// any other press is a tap, however soon it comes
// Quick taps in a row (each within QUICK of the last) mean going further: each takes half a step more than the
// one before, up to QUICK_MAX steps
#define QUICK 0.4
#define QUICK_GROWTH 0.5
#define QUICK_MAX 3.0
#define FIRST_MIN 0.42
#define FIRST_MAX 0.62
#define NEXT_MIN 0.19
#define NEXT_MAX 0.32
#define FRAME (1.0 / 60.0)  // s
#ifndef IDLE
#define IDLE 30.0  // s without presses before the glide exits (tests build it shorter)
#endif
enum {
    ANSWER_TIMEOUT_MS = 1000,
    ATTEMPTS = 200,        // a press retries this often, 5 ms apart, while a glide starts or exits
    NOTIFY_ID = 1,         // the same as the volume's notification, so that one replaces the other
    BUS_TIMEOUT_US = 250000,
    PRESS_UP = 'u',
    PRESS_DOWN = 'd',
    TAKEN = 'k',
};

struct paths {
    char socket[sizeof(((struct sockaddr_un *)NULL)->sun_path)];
    char lock[PATH_MAX];
};

struct glide {
    char device[NAME_MAX + 1];
    char brightness[PATH_MAX];
    long top;  // max_brightness, > 1
    long raw;  // the value last set or read
    double level, last_press;
    double held_since;  // the press that began the hold
    int repeats;        // the firmware's repeats of it so far
    int quick;          // quick taps in a row before this one
    char last_key;
    // A glide: from level `from` at `start` to `target` at `deadline`, eased out after a tap, steady while held
    double from, start, target, deadline;
    bool steady;  // a repeat: moves steadily; a tap is eased out
    bool moving;
    bool known;  // a reading of the backlight came; until then a press has nothing to move from
    int shown;  // the percentage last notified, -1 for none
    sd_bus *system;
    sd_bus *session;
};

static double now(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t) != 0) {
        return 0.0;
    }
    return (double)t.tv_sec + ((double)t.tv_nsec / 1e9);
}

static void pause_ms(long ms) {
    struct timespec t = {.tv_sec = ms / 1000, .tv_nsec = (ms % 1000) * 1000000L};
    while (nanosleep(&t, &t) != 0 && errno == EINTR) {
    }
}

// Reads a whole number from a file of sysfs; false if it can't
static bool read_long(const char *path, long *out) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    char text[32];
    ssize_t n = read(fd, text, sizeof(text) - 1);
    (void)close(fd);
    if (n <= 0) {
        return false;
    }
    text[n] = '\0';

    char *end = NULL;
    errno = 0;
    long value = strtol(text, &end, 10);
    if (errno != 0 || end == text || (*end != '\0' && *end != '\n')) {
        return false;
    }
    *out = value;
    return true;
}

static bool read_text(const char *path, char *out, size_t size) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    ssize_t n = read(fd, out, size - 1);
    (void)close(fd);
    if (n < 0) {
        return false;
    }
    out[n] = '\0';
    out[strcspn(out, "\n")] = '\0';
    return true;
}

#ifdef TESTING
// Tests build this with -DTESTING: the backlights are in the folder BACKLIGHT_GLIDE_SYSFS, the brightness is written
// there directly instead of through logind, and nothing is notified
static const char *backlights(void) {
    const char *dir = getenv("BACKLIGHT_GLIDE_SYSFS");
    return dir != NULL ? dir : "/nonexistent";
}
#else
static const char *backlights(void) {
    return "/sys/class/backlight";
}
#endif

// The laptop's backlight: the one of the panel itself (raw) before the firmware's or a vendor's
static bool find_backlight(struct glide *g) {
    static const char *const order[] = {"raw", "platform", "firmware"};
    const char *base = backlights();
    DIR *dir = opendir(base);
    if (dir == NULL) {
        return false;
    }
    size_t best = SIZE_MAX;
    const struct dirent *entry = NULL;
    while ((entry = readdir(dir)) != NULL) {
        if (entry->d_name[0] == '.') {
            continue;
        }
        char path[PATH_MAX];
        char type[32];
        int len = snprintf(path, sizeof(path), "%s/%s/type", base, entry->d_name);
        if (len < 0 || (size_t)len >= sizeof(path) || !read_text(path, type, sizeof(type))) {
            continue;
        }
        size_t rank = sizeof(order) / sizeof(order[0]);
        for (size_t i = 0; i < sizeof(order) / sizeof(order[0]); i++) {
            if (strcmp(type, order[i]) == 0) {
                rank = i;
                break;
            }
        }
        if (best == SIZE_MAX || rank < best) {
            size_t name = strlen(entry->d_name);
            if (name >= sizeof(g->device)) {
                continue;
            }
            memcpy(g->device, entry->d_name, name + 1);
            best = rank;
        }
    }
    (void)closedir(dir);
    if (best == SIZE_MAX) {
        return false;
    }

    char path[PATH_MAX];
    int len = snprintf(path, sizeof(path), "%s/%s/max_brightness", base, g->device);
    if (len < 0 || (size_t)len >= sizeof(path) || !read_long(path, &g->top) || g->top < 2) {
        return false;
    }
    len = snprintf(path, sizeof(path), "%s/%s/brightness", base, g->device);
    if (len < 0 || (size_t)len >= sizeof(g->brightness)) {
        return false;
    }
    memcpy(g->brightness, path, (size_t)len + 1);
    return true;
}

static double level_of(const struct glide *g, long raw) {
    if (raw < 1) {
        raw = 1;
    }
    if (raw > g->top) {
        raw = g->top;
    }
    return LEVELS * cbrt((double)(raw - 1) / (double)(g->top - 1));
}

static long raw_of(const struct glide *g, double level) {
    double share = level / LEVELS;
    return 1 + lround((double)(g->top - 1) * share * share * share);
}

// A connection to a bus, opened when first needed and again after it failed
static sd_bus *bus(sd_bus **slot, bool system) {
    if (*slot == NULL) {
        sd_bus *opened = NULL;
        int r = system ? sd_bus_open_system(&opened) : sd_bus_open_user(&opened);
        if (r < 0) {
            (void)fprintf(stderr, "backlight-glide: can't connect to the %s bus: %s\n", system ? "system" : "session",
                    strerror(-r));
            return NULL;
        }
        (void)sd_bus_set_method_call_timeout(opened, BUS_TIMEOUT_US);
        *slot = opened;
    }
    return *slot;
}

static void bus_failed(sd_bus **slot, const char *what, int r, const sd_bus_error *error) {
    (void)fprintf(stderr, "backlight-glide: %s: %s\n", what,
            error != NULL && error->message != NULL ? error->message : strerror(-r));
    *slot = sd_bus_flush_close_unref(*slot);
}

// Drops what the bus sent that no call waits for, so that it doesn't pile up
static void drain(sd_bus *b) {
    while (sd_bus_process(b, NULL) > 0) {
    }
}

static void set_backlight(struct glide *g, long raw) {
#ifdef TESTING
    // Written whole and renamed over it, so that a reader never sees it half written, as with sysfs
    char next[PATH_MAX + 8];
    int len = snprintf(next, sizeof(next), "%s.new", g->brightness);
    FILE *file = len > 0 && (size_t)len < sizeof(next) ? fopen(next, "we") : NULL;
    if (file != NULL) {
        bool written = fprintf(file, "%ld\n", raw) > 0;
        if (fclose(file) == 0 && written) {
            (void)rename(next, g->brightness);
        }
    }
#else
    sd_bus *b = bus(&g->system, true);
    if (b == NULL) {
        return;
    }
    sd_bus_error error = SD_BUS_ERROR_NULL;
    int r = sd_bus_call_method(b, "org.freedesktop.login1", "/org/freedesktop/login1/session/auto",
                               "org.freedesktop.login1.Session", "SetBrightness", &error, NULL, "ssu", "backlight",
                               g->device, (uint32_t)raw);
    if (r < 0) {
        bus_failed(&g->system, "logind can't set the backlight", r, &error);
    } else {
        drain(b);
    }
    sd_bus_error_free(&error);
#endif
}

static void show(struct glide *g, bool again) {
    int percent = (int)lround(g->level / 10.0);
    if (percent == g->shown && !again) {
        return;
    }
    g->shown = percent;
#ifndef TESTING
    sd_bus *b = bus(&g->session, false);
    if (b == NULL) {
        return;
    }
    const char *icon = "display-brightness-high-symbolic";
    if (g->level < 340.0) {
        icon = "display-brightness-low-symbolic";
    } else if (g->level < 670.0) {
        icon = "display-brightness-medium-symbolic";
    }
    char summary[32];
    (void)snprintf(summary, sizeof(summary), "Brightness %d%%", percent);

    sd_bus_error error = SD_BUS_ERROR_NULL;
    int r = sd_bus_call_method(b, "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                               "org.freedesktop.Notifications", "Notify", &error, NULL, "susssasa{sv}i",
                               "backlight-glide", (uint32_t)NOTIFY_ID, icon, summary, "", 0, 0, (int32_t)1000);
    if (r < 0) {
        bus_failed(&g->session, "can't show the notification", r, &error);
    } else {
        drain(b);
    }
    sd_bus_error_free(&error);
#endif
}

static void press(struct glide *g, char key, double t) {
    double since = t - g->last_press;
    g->last_press = t;
    bool same = key == g->last_key;
    g->last_key = key;
    if (same && g->repeats == 0 && since >= FIRST_MIN && since <= FIRST_MAX) {
        g->repeats = 1;
    } else if (same && g->repeats > 0 && since >= NEXT_MIN && since <= NEXT_MAX) {
        g->repeats++;
    } else {
        g->quick = same && g->repeats == 0 && since < QUICK ? g->quick + 1 : 0;
        g->repeats = 0;
        g->held_since = t;
    }
    bool repeat = g->repeats > 0;
    if (!g->moving) {
        // Someone else may have set it since. A reading that fails, or isn't a number, is skipped: the glide goes on
        // from the last level it knows, and with none yet the press does nothing. One out of range is clamped
        long raw = 0;
        if (read_long(g->brightness, &raw)) {
            g->raw = raw;
            g->level = g->target = level_of(g, raw);
            g->known = true;
        } else if (!g->known) {
            (void)fprintf(stderr, "backlight-glide: can't read %s\n", g->brightness);
            return;
        }
    }
    // The first repeat could still be a second tap half a second later, so it moves a tap's step (steadily, so a
    // held key doesn't slow down); from the second the key is surely held, and it speeds up
    double speed = fmin(SPEED_MAX, SPEED + (ACCELERATION * fmax(0.0, t - g->held_since - DELAY - REPEAT)));
    double step = TAP * fmin(QUICK_MAX, 1.0 + (QUICK_GROWTH * g->quick));
    if (g->repeats > 1) {
        step = speed * REPEAT;
    } else if (g->repeats == 1) {
        step = TAP;
    }
    g->target = fmin(LEVELS, fmax(0.0, g->target + (key == PRESS_UP ? step : -step)));
    g->from = g->level;
    g->start = t;
    g->deadline = t + (repeat ? REPEAT : DELAY);
    g->steady = repeat;
    g->moving = fabs(g->target - g->level) > 1e-6;
    if (!g->moving) {
        show(g, true);  // already at the end
    }
}

// How far a glide has come at u (0 to 1) of its time. A tap leaves fast, like a Mac's, and slows down, but is still
// moving when the first repeat would come (TAP_LEFT), so that a held key speeds up from there instead of starting
// again. While held, the screen moves steadily.
static double progress(bool steady, double u) {
    if (steady) {
        return u;
    }
    return (TAP_LEFT * u) + ((1.0 - TAP_LEFT) * (1.0 - ((1.0 - u) * (1.0 - u))));
}

static void frame(struct glide *g, double t) {
    double u = (t - g->start) / (g->deadline - g->start);
    if (u >= 1.0) {
        g->level = g->target;
        g->moving = false;
    } else {
        g->level = g->from + ((g->target - g->from) * progress(g->steady, fmax(0.0, u)));
    }
    long raw = raw_of(g, g->level);
    if (raw != g->raw) {
        g->raw = raw;
        set_backlight(g, raw);
    }
    show(g, false);
}

static int ms_until(double t) {
    double ms = ceil((t - now()) * 1000.0);
    if (ms <= 0.0) {
        return 0;
    }
    if (ms > 60000.0) {
        return 60000;
    }
    return (int)ms;
}

// Takes one press from a connection and answers that it was taken
static void take(struct glide *g, int listener, double *then) {
    int fd = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
    if (fd < 0) {
        return;
    }
    struct timeval wait = {.tv_sec = 0, .tv_usec = 200000};
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &wait, sizeof(wait));
    char key = 0;
    if (recv(fd, &key, 1, 0) == 1 && (key == PRESS_UP || key == PRESS_DOWN)) {
        double t = now();
        if (!g->moving) {
            *then = t;  // the first frame of a glide is a frame long, not the time asleep
        }
        press(g, key, t);
        const char taken = TAKEN;
        (void)send(fd, &taken, 1, MSG_NOSIGNAL);
    }
    (void)close(fd);
}

static int run(struct glide *g, const struct paths *paths, int listener, char key) {
    double then = now();
    press(g, key, then);
    for (;;) {
        int timeout = g->moving ? ms_until(then + FRAME) : ms_until(g->last_press + IDLE);
        if (!g->moving && timeout == 0) {
            break;
        }
        struct pollfd fds = {.fd = listener, .events = POLLIN, .revents = 0};
        int ready = poll(&fds, 1, timeout);
        if (ready < 0 && errno != EINTR) {
            perror("backlight-glide: poll");
            break;
        }
        if (ready > 0 && ((unsigned)fds.revents & (unsigned)POLLIN) != 0) {
            take(g, listener, &then);
        }
        double t = now();
        if (g->moving && t - then >= FRAME * 0.9) {
            frame(g, t);
            then = t;
        }
    }
    // Nobody reaches the socket once it is gone; a press that connected before gets no answer and retries
    (void)unlink(paths->socket);
    (void)close(listener);
    g->system = sd_bus_flush_close_unref(g->system);
    g->session = sd_bus_flush_close_unref(g->session);
    return 0;
}

// Becomes the glide: listens on the socket, then forks into the background. The caller holds the lock; the forked
// glide holds it too (the same open file), until it exits.
static int start(const struct paths *paths, char key) {
    struct glide g = {.shown = -1, .moving = false, .system = NULL, .session = NULL};
    if (!find_backlight(&g)) {
        (void)fprintf(stderr, "backlight-glide: no backlight in /sys/class/backlight\n");
        return 1;
    }

    (void)unlink(paths->socket);  // left by a glide that died
    int listener = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (listener < 0) {
        perror("backlight-glide: socket");
        return 1;
    }
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    memcpy(address.sun_path, paths->socket, sizeof(address.sun_path));
    if (bind(listener, (const struct sockaddr *)&address, sizeof(address)) != 0 || listen(listener, 16) != 0) {
        perror("backlight-glide: listen");
        (void)close(listener);
        return 1;
    }

    pid_t pid = fork();
    if (pid < 0) {
        perror("backlight-glide: fork");
        (void)unlink(paths->socket);
        (void)close(listener);
        return 1;
    }
    if (pid > 0) {
        // The child has the socket and the lock; presses wait in its backlog until it takes them
        (void)close(listener);
        return 0;
    }

    (void)setsid();
    if (chdir("/") != 0) {
        perror("backlight-glide: chdir");
    }
    int null = open("/dev/null", O_RDWR | O_CLOEXEC);
    if (null >= 0) {
        (void)dup2(null, STDIN_FILENO);
        (void)dup2(null, STDOUT_FILENO);
        (void)close(null);
    }
    // main() closes lock_fd when this returns, the last thing before exiting
    return run(&g, paths, listener, key);
}

enum handed { HANDED, NO_GLIDE, FAILED };

static enum handed hand_over(const struct paths *paths, char key) {
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        return FAILED;
    }
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    memcpy(address.sun_path, paths->socket, sizeof(address.sun_path));
    if (connect(fd, (const struct sockaddr *)&address, sizeof(address)) != 0) {
        (void)close(fd);
        return NO_GLIDE;
    }
    struct timeval wait = {.tv_sec = ANSWER_TIMEOUT_MS / 1000, .tv_usec = (suseconds_t)(ANSWER_TIMEOUT_MS % 1000) * 1000};
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &wait, sizeof(wait));
    char answer = 0;
    enum handed result = NO_GLIDE;
    if (send(fd, &key, 1, MSG_NOSIGNAL) == 1 && recv(fd, &answer, 1, 0) == 1 && answer == TAKEN) {
        result = HANDED;
    }
    (void)close(fd);
    return result;
}

static bool make_paths(struct paths *paths) {
    const char *dir = getenv("XDG_RUNTIME_DIR");
    if (dir == NULL || dir[0] != '/') {
        (void)fprintf(stderr, "backlight-glide: XDG_RUNTIME_DIR is not set\n");
        return false;
    }
    int a = snprintf(paths->socket, sizeof(paths->socket), "%s/backlight-glide.sock", dir);
    int b = snprintf(paths->lock, sizeof(paths->lock), "%s/backlight-glide.lock", dir);
    if (a < 0 || (size_t)a >= sizeof(paths->socket) || b < 0 || (size_t)b >= sizeof(paths->lock)) {
        (void)fprintf(stderr, "backlight-glide: XDG_RUNTIME_DIR is too long\n");
        return false;
    }
    return true;
}

int main(int argc, char **argv) {
    if (argc != 2 || (strcmp(argv[1], "up") != 0 && strcmp(argv[1], "down") != 0)) {
        (void)fprintf(stderr, "usage: backlight-glide up|down\n");
        return 2;
    }
    char key = strcmp(argv[1], "up") == 0 ? PRESS_UP : PRESS_DOWN;
    (void)signal(SIGPIPE, SIG_IGN);

    struct paths paths;
    if (!make_paths(&paths)) {
        return 1;
    }

    for (int attempt = 0; attempt < ATTEMPTS; attempt++) {
        if (hand_over(&paths, key) == HANDED) {
            return 0;
        }
        int lock_fd = open(paths.lock, O_RDWR | O_CREAT | O_CLOEXEC, 0600);
        if (lock_fd < 0) {
            perror("backlight-glide: lock");
            return 1;
        }
        if (flock(lock_fd, LOCK_EX | LOCK_NB) == 0) {
            int status = start(&paths, key);
            (void)close(lock_fd);
            return status;
        }
        // A glide is starting, or exiting
        (void)close(lock_fd);
        pause_ms(5);
    }
    (void)fprintf(stderr, "backlight-glide: no glide took the press\n");
    return 1;
}

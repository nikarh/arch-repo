// volume-glide: the volume keys, like a Mac's. A tap is one of 16 steps; a held key moves the volume smoothly until it
// is let go, and a notification's number follows it (no bar). Mute and the microphone's mute too.
//
//   volume-glide press up|down     bindsym --no-repeat XF86AudioRaiseVolume exec volume-glide press up
//   volume-glide release up|down   bindsym --release XF86AudioRaiseVolume exec volume-glide release up
//   volume-glide mute|mic-mute
//
// The compositor doesn't repeat a held key: it sends the press and the release, and the glide does the rest. So a
// held key costs two programs started, not one for each repeat. A press connects to the glide's socket in
// $XDG_RUNTIME_DIR, hands it the key and waits for it to be taken. When no glide runs, the press becomes one: it takes
// a lock, listens on the socket, and forks into the background. The glide talks to the sound server (PipeWire, or
// PulseAudio) through libpulse and to the notifications over D-Bus, all in one process with one thread, and exits
// after a while without presses, or when the sound server goes away.
//
// The volume is the sound server's (as in pamixer and pavucontrol), whose percent is already even to the ear. It stays
// within 0-100%, the balance between channels is kept, and changing it doesn't unmute.
//
// Held, it goes from one end to the other in SWEEP seconds, or in VOLUME_GLIDE_SWEEP (0.1-5).
//
// Icons: those of the icon theme (audio-volume-*, audio-input-microphone-*), or with VOLUME_GLIDE_ICONS a folder of
// volume-muted.svg, volume-silent.svg (0%), volume-0.svg (below 10%) and volume-1.svg to volume-3.svg (by thirds).
//
// Races between processes: only the holder of the lock listens on the socket, and it removes the socket before it
// closes it and lets the lock go, so a press either reaches a glide that takes it (and answers) or retries.

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <poll.h>
#include <pulse/pulseaudio.h>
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

#define TAP (100.0 / 16.0)  // percent
#define SWEEP 0.5           // s from one end to the other while held, unless VOLUME_GLIDE_SWEEP says otherwise
#define DELAY 0.2           // a key held this long starts moving on its own, as the compositor's repeat would
#ifndef LONGEST_HOLD
#define LONGEST_HOLD 10.0  // a hold whose release never came ends after this, in s (tests build it shorter)
#endif
#define FRAME (1.0 / 60.0)  // s
#ifndef IDLE
#define IDLE 30.0  // s without presses before the glide exits (tests build it shorter)
#endif

enum {
    ANSWER_TIMEOUT_MS = 1000,
    ATTEMPTS = 200,  // a press retries this often, 5 ms apart, while a glide starts or exits
    NOTIFY_ID = 1,   // the same as the brightness' notification, so that one replaces the other
    BUS_TIMEOUT_US = 250000,
    CONNECT_TIMEOUT_MS = 3000,  // for the sound server to answer when the glide starts
    PRESS_UP = 'U',
    PRESS_DOWN = 'D',
    RELEASE_UP = 'u',
    RELEASE_DOWN = 'd',
    MUTE = 'm',
    MIC_MUTE = 'M',
    TAKEN = 'k',
};

struct paths {
    char socket[sizeof(((struct sockaddr_un *)NULL)->sun_path)];
    char lock[PATH_MAX];
};

struct device {
    pa_cvolume volume;  // as the sound server last said, or as last set
    bool muted;
    bool known;
};

struct glide {
    pa_mainloop *loop;
    pa_mainloop_api *api;
    pa_context *pulse;
    sd_bus *session;
    const char *icons;  // VOLUME_GLIDE_ICONS, or NULL
    int listener;
    pa_io_event *accepting;
    pa_time_event *ticking;  // frames while a key is held, and the idle timeout otherwise
    struct device sink, source;
    double speed;     // percent a second while held
    double level;     // percent, while a key is held
    double ceiling;   // the most it goes to: 100%, or more when it was already more (set elsewhere)
    int direction;    // of the held key: 1 up, -1 down, 0 none
    double pressed;   // when it was pressed
    double then;      // the last frame
    double last_key;  // when a key last came
    int shown;        // the percent last notified, -1 for none
    bool failed;      // the sound server went away
#ifdef TESTING
    const char *state;  // VOLUME_GLIDE_STATE: a file with "volume muted mic-volume mic-muted", in percent and 0/1
#endif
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

static int percent_of(const pa_cvolume *volume) {
    pa_volume_t loudest = pa_cvolume_max(volume);
    return (int)lround((double)loudest * 100.0 / (double)PA_VOLUME_NORM);
}

static pa_volume_t volume_of(double percent) {
    return (pa_volume_t)lround(percent * (double)PA_VOLUME_NORM / 100.0);
}

// --- Notifications

static sd_bus *session_bus(struct glide *g) {
    if (g->session == NULL) {
        sd_bus *opened = NULL;
        int r = sd_bus_open_user(&opened);
        if (r < 0) {
            (void)fprintf(stderr, "volume-glide: can't connect to the session bus: %s\n", strerror(-r));
            return NULL;
        }
        (void)sd_bus_set_method_call_timeout(opened, BUS_TIMEOUT_US);
        g->session = opened;
    }
    return g->session;
}

static void notify(struct glide *g, const char *icon, const char *summary) {
#ifdef TESTING
    (void)g;
    (void)icon;
    (void)summary;
#else
    sd_bus *b = session_bus(g);
    if (b == NULL) {
        return;
    }
    sd_bus_error error = SD_BUS_ERROR_NULL;
    int r = sd_bus_call_method(b, "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                               "org.freedesktop.Notifications", "Notify", &error, NULL, "susssasa{sv}i",
                               "volume-glide", (uint32_t)NOTIFY_ID, icon, summary, "", 0, 0, (int32_t)1000);
    if (r < 0) {
        (void)fprintf(stderr, "volume-glide: can't show the notification: %s\n",
                      error.message != NULL ? error.message : strerror(-r));
        g->session = sd_bus_flush_close_unref(g->session);
    } else {
        while (sd_bus_process(b, NULL) > 0) {
        }
    }
    sd_bus_error_free(&error);
#endif
}

// The speaker of the icons in VOLUME_GLIDE_ICONS, lit by thirds, or the theme's
static void volume_icon(const struct glide *g, int percent, bool muted, char *out, size_t size) {
    const char *name = "audio-volume-high";
    if (g->icons == NULL) {
        if (muted || percent == 0) {
            name = "audio-volume-muted";
        } else if (percent < 35) {
            name = "audio-volume-low";
        } else if (percent < 70) {
            name = "audio-volume-medium";
        }
        (void)snprintf(out, size, "%s", name);
        return;
    }
    char lit[16];
    if (muted) {
        name = "volume-muted";
    } else if (percent == 0) {
        name = "volume-silent";
    } else if (percent < 10) {
        name = "volume-0";
    } else if (percent > 100) {
        // Above 100% from amber to red, as Waybar's icon: by tens, the last one above 140%
        int step = ((percent - 101) / 10) + 1;
        (void)snprintf(lit, sizeof(lit), "volume-boost-%d", step > 5 ? 5 : step);
        name = lit;
    } else {
        // A wave for each third, as Waybar's icon
        int third = percent * 3 / 100;
        (void)snprintf(lit, sizeof(lit), "volume-%d", (third > 2 ? 2 : third) + 1);
        name = lit;
    }
    int len = snprintf(out, size, "%s/%s.svg", g->icons, name);
    if (len < 0 || (size_t)len >= size) {
        out[0] = '\0';
    }
}

static void show_volume(struct glide *g, int percent, bool again) {
    if (percent == g->shown && !again) {
        return;
    }
    g->shown = percent;
    char icon[PATH_MAX];
    volume_icon(g, percent, g->sink.muted, icon, sizeof(icon));
    char summary[48];
    (void)snprintf(summary, sizeof(summary), "Volume %d%%%s", percent, g->sink.muted ? " (muted)" : "");
    notify(g, icon, summary);
}

// --- The sound server

#ifdef TESTING
// Tests build this with -DTESTING: the sink and the source are a file, VOLUME_GLIDE_STATE, and nothing is notified
// Written whole and renamed over it, so that a reader never sees it half written
static void save_state(struct glide *g) {
    char next[PATH_MAX + 8];
    int len = snprintf(next, sizeof(next), "%s.new", g->state);
    FILE *file = len > 0 && (size_t)len < sizeof(next) ? fopen(next, "we") : NULL;
    if (file == NULL) {
        return;
    }
    bool written = fprintf(file, "%d %d %d %d\n", percent_of(&g->sink.volume), g->sink.muted ? 1 : 0,
                           percent_of(&g->source.volume), g->source.muted ? 1 : 0) > 0;
    if (fclose(file) == 0 && written) {
        (void)rename(next, g->state);
    }
}

static bool start_sound(struct glide *g) {
    g->state = getenv("VOLUME_GLIDE_STATE");
    FILE *file = g->state != NULL ? fopen(g->state, "re") : NULL;
    if (file == NULL) {
        return false;
    }
    int volume = 0;
    int muted = 0;
    int mic = 0;
    int mic_muted = 0;
    bool read = fscanf(file, "%d %d %d %d", &volume, &muted, &mic, &mic_muted) == 4;
    (void)fclose(file);
    if (!read || volume < 0 || volume > 1000 || mic < 0 || mic > 1000) {
        return false;
    }
    (void)pa_cvolume_set(&g->sink.volume, 2, volume_of(volume));
    (void)pa_cvolume_set(&g->source.volume, 1, volume_of(mic));
    g->sink.muted = muted != 0;
    g->source.muted = mic_muted != 0;
    g->sink.known = g->source.known = true;
    return true;
}

static void set_volume(struct glide *g, double percent) {
    (void)pa_cvolume_scale(&g->sink.volume, volume_of(percent));
    save_state(g);
}

// What another program may have changed, as the sound server's events do outside tests
static void refresh(struct glide *g) {
    (void)start_sound(g);
}

static void set_mute(struct glide *g, bool source, bool muted) {
    (source ? &g->source : &g->sink)->muted = muted;
    save_state(g);
}

static void stop_sound(struct glide *g) {
    (void)g;
}
#else
static void on_sink(pa_context *c, const pa_sink_info *info, int eol, void *data) {
    (void)c;
    struct glide *g = (struct glide *)data;
    if (eol != 0 || info == NULL) {
        return;
    }
    if (g->direction == 0) {  // while a key is held, the glide sets the volume
        g->sink.volume = info->volume;
    }
    g->sink.muted = info->mute != 0;
    g->sink.known = true;
}

static void on_source(pa_context *c, const pa_source_info *info, int eol, void *data) {
    (void)c;
    struct glide *g = (struct glide *)data;
    if (eol != 0 || info == NULL) {
        return;
    }
    g->source.volume = info->volume;
    g->source.muted = info->mute != 0;
    g->source.known = true;
}

static void forget(pa_operation *operation) {
    if (operation != NULL) {
        pa_operation_unref(operation);
    }
}

static void ask_sink(struct glide *g) {
    forget(pa_context_get_sink_info_by_name(g->pulse, "@DEFAULT_SINK@", on_sink, g));
}

static void ask_source(struct glide *g) {
    forget(pa_context_get_source_info_by_name(g->pulse, "@DEFAULT_SOURCE@", on_source, g));
}

// Changes from elsewhere (another program, another default device) come in here
static void on_change(pa_context *c, pa_subscription_event_type_t type, uint32_t index, void *data) {
    (void)c;
    (void)index;
    struct glide *g = (struct glide *)data;
    unsigned facility = (unsigned)type & (unsigned)PA_SUBSCRIPTION_EVENT_FACILITY_MASK;
    if (facility == PA_SUBSCRIPTION_EVENT_SINK || facility == PA_SUBSCRIPTION_EVENT_SERVER) {
        ask_sink(g);
    }
    if (facility == PA_SUBSCRIPTION_EVENT_SOURCE || facility == PA_SUBSCRIPTION_EVENT_SERVER) {
        ask_source(g);
    }
}

static void on_state(pa_context *c, void *data) {
    struct glide *g = (struct glide *)data;
    pa_context_state_t state = pa_context_get_state(c);
    if (state == PA_CONTEXT_READY) {
        pa_context_set_subscribe_callback(c, on_change, g);
        unsigned mask = (unsigned)PA_SUBSCRIPTION_MASK_SINK | (unsigned)PA_SUBSCRIPTION_MASK_SOURCE |
                        (unsigned)PA_SUBSCRIPTION_MASK_SERVER;
        // libpulse's masks are flags, made to be combined, which its enum doesn't list
        forget(pa_context_subscribe(c, (pa_subscription_mask_t)mask, NULL, NULL));  // NOLINT(clang-analyzer-optin.core.EnumCastOutOfRange)
        ask_sink(g);
        ask_source(g);
    } else if (state == PA_CONTEXT_FAILED || state == PA_CONTEXT_TERMINATED) {
        g->failed = true;
        g->api->quit(g->api, 1);
    }
}

// Connects, and waits until the sound server has said what the default sink and source are
static bool start_sound(struct glide *g) {
    g->pulse = pa_context_new(g->api, "volume-glide");
    if (g->pulse == NULL) {
        return false;
    }
    pa_context_set_state_callback(g->pulse, on_state, g);
    if (pa_context_connect(g->pulse, NULL, PA_CONTEXT_NOAUTOSPAWN, NULL) < 0) {
        (void)fprintf(stderr, "volume-glide: no sound server: %s\n", pa_strerror(pa_context_errno(g->pulse)));
        return false;
    }
    double until = now() + ((double)CONNECT_TIMEOUT_MS / 1000.0);
    while (!g->failed && !(g->sink.known && g->source.known) && now() < until) {
        // One turn of the loop, waiting at most 50 ms
        if (pa_mainloop_prepare(g->loop, 50000) < 0 || pa_mainloop_poll(g->loop) < 0 ||
            pa_mainloop_dispatch(g->loop) < 0) {
            return false;
        }
    }
    if (g->failed || !g->sink.known) {
        return false;
    }
    return true;
}

static void set_volume(struct glide *g, double percent) {
    (void)pa_cvolume_scale(&g->sink.volume, volume_of(percent));
    forget(pa_context_set_sink_volume_by_name(g->pulse, "@DEFAULT_SINK@", &g->sink.volume, NULL, NULL));
}

static void set_mute(struct glide *g, bool source, bool muted) {
    if (source) {
        g->source.muted = muted;
        forget(pa_context_set_source_mute_by_name(g->pulse, "@DEFAULT_SOURCE@", muted ? 1 : 0, NULL, NULL));
    } else {
        g->sink.muted = muted;
        forget(pa_context_set_sink_mute_by_name(g->pulse, "@DEFAULT_SINK@", muted ? 1 : 0, NULL, NULL));
    }
}

// The sound server's events keep the sink and the source up to date
static void refresh(struct glide *g) {
    (void)g;
}

static void stop_sound(struct glide *g) {
    if (g->pulse != NULL) {
        pa_context_set_state_callback(g->pulse, NULL, NULL);
        pa_context_set_subscribe_callback(g->pulse, NULL, NULL);
        pa_context_disconnect(g->pulse);
        pa_context_unref(g->pulse);
        g->pulse = NULL;
    }
}
#endif

// --- Keys

static void tick_at(struct glide *g, double t);

// again: show it even if the number didn't change (a press at the end)
static void move_to(struct glide *g, double percent, bool again) {
    g->level = fmin(g->ceiling, fmax(0.0, percent));
    set_volume(g, g->level);
    show_volume(g, (int)lround(g->level), again);
}

static void press(struct glide *g, int direction, double t) {
    // A compositor that repeats the press anyway: the key is still held
    if (g->direction == direction && t - g->pressed < LONGEST_HOLD) {
        return;
    }
    // A tap moves a step at once; held, it goes on moving after DELAY
    if (g->direction == 0) {
        refresh(g);
    }
    g->direction = direction;
    g->pressed = t;
    g->then = t + DELAY;
    int percent = percent_of(&g->sink.volume);
    // Up from more than 100% (set elsewhere) stays where it is, rather than coming down to 100%
    g->ceiling = fmax(100.0, (double)percent);
    move_to(g, (double)percent + ((double)direction * TAP), true);
    tick_at(g, t + DELAY);
}

static void release(struct glide *g, int direction) {
    if (g->direction == direction) {
        g->direction = 0;
    }
}

static void mute(struct glide *g) {
    refresh(g);
    bool muted = true;
    if (g->sink.muted) {
        muted = false;
    }
    set_mute(g, false, muted);
    int percent = percent_of(&g->sink.volume);
    char icon[PATH_MAX];
    volume_icon(g, percent, g->sink.muted, icon, sizeof(icon));
    char summary[48];
    if (g->sink.muted) {
        (void)snprintf(summary, sizeof(summary), "Audio muted");
    } else {
        (void)snprintf(summary, sizeof(summary), "Audio unmuted (%d%%)", percent);
    }
    notify(g, icon, summary);
    g->shown = -1;
}

static void mic_mute(struct glide *g) {
    refresh(g);
    bool muted = true;
    if (g->source.muted) {
        muted = false;
    }
    set_mute(g, true, muted);
    int percent = percent_of(&g->source.volume);
    const char *icon = "audio-input-microphone-high";
    if (g->source.muted || percent == 0) {
        icon = "audio-input-microphone-muted";
    } else if (percent < 35) {
        icon = "audio-input-microphone-low";
    } else if (percent < 70) {
        icon = "audio-input-microphone-medium";
    }
    char summary[48];
    if (g->source.muted) {
        (void)snprintf(summary, sizeof(summary), "Microphone muted");
    } else {
        (void)snprintf(summary, sizeof(summary), "Microphone unmuted (%d%%)", percent);
    }
    notify(g, icon, summary);
    g->shown = -1;
}

static bool handle(struct glide *g, char key) {
    double t = now();
    g->last_key = t;
    switch (key) {
    case PRESS_UP:
        press(g, 1, t);
        return true;
    case PRESS_DOWN:
        press(g, -1, t);
        return true;
    case RELEASE_UP:
        release(g, 1);
        return true;
    case RELEASE_DOWN:
        release(g, -1);
        return true;
    case MUTE:
        mute(g);
        return true;
    case MIC_MUTE:
        mic_mute(g);
        return true;
    default:
        return false;
    }
}

// --- The loop: libpulse's main loop, with the socket and one timer in it

static void on_tick(pa_mainloop_api *api, pa_time_event *event, const struct timeval *tv, void *data) {
    (void)api;
    (void)event;
    (void)tv;
    struct glide *g = (struct glide *)data;
    double t = now();
    if (g->direction == 0) {
        if (t >= g->last_key + IDLE) {
            g->api->quit(g->api, 0);
        } else {
            tick_at(g, g->last_key + IDLE);
        }
        return;
    }
    if (t - g->pressed > LONGEST_HOLD) {
        g->direction = 0;  // its release got lost
        tick_at(g, g->last_key + IDLE);
        return;
    }
    if (t >= g->pressed + DELAY) {
        move_to(g, g->level + ((double)g->direction * g->speed * fmax(0.0, t - g->then)), false);
        g->then = t;
    }
    tick_at(g, t + FRAME);
}

// The main loop's timers are on the wall clock; only the time from now counts here
static void tick_at(struct glide *g, double t) {
    struct timeval tv;
    (void)pa_gettimeofday(&tv);
    (void)pa_timeval_add(&tv, (pa_usec_t)llround(fmax(0.0, t - now()) * 1e6));
    if (g->ticking == NULL) {
        g->ticking = g->api->time_new(g->api, &tv, on_tick, g);
    } else {
        g->api->time_restart(g->ticking, &tv);
    }
}

// Takes one key from a connection and answers that it was taken
static void on_connection(pa_mainloop_api *api, pa_io_event *event, int listener, pa_io_event_flags_t flags,
                          void *data) {
    (void)api;
    (void)event;
    (void)flags;
    struct glide *g = (struct glide *)data;
    int fd = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
    if (fd < 0) {
        return;
    }
    struct timeval wait = {.tv_sec = 0, .tv_usec = 200000};
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &wait, sizeof(wait));
    char key = 0;
    if (recv(fd, &key, 1, 0) == 1 && handle(g, key)) {
        const char taken = TAKEN;
        (void)send(fd, &taken, 1, MSG_NOSIGNAL);
        if (g->direction == 0) {
            tick_at(g, g->last_key + IDLE);
        }
    }
    (void)close(fd);
}

static int run(struct glide *g, const struct paths *paths, char key) {
    int status = 1;
    if (start_sound(g)) {
        g->accepting = g->api->io_new(g->api, g->listener, PA_IO_EVENT_INPUT, on_connection, g);
        (void)handle(g, key);
        if (g->direction == 0) {
            tick_at(g, g->last_key + IDLE);
        }
        int result = 0;
        (void)pa_mainloop_run(g->loop, &result);
        status = g->failed ? 1 : 0;
    } else {
        (void)fprintf(stderr, "volume-glide: the sound server didn't answer\n");
    }
    // Nobody reaches the socket once it is gone; a key that connected before gets no answer and retries
    (void)unlink(paths->socket);
    if (g->accepting != NULL) {
        g->api->io_free(g->accepting);
    }
    if (g->ticking != NULL) {
        g->api->time_free(g->ticking);
    }
    (void)close(g->listener);
    stop_sound(g);
    pa_mainloop_free(g->loop);
    g->session = sd_bus_flush_close_unref(g->session);
    return status;
}

// Becomes the glide: listens on the socket, then forks into the background. The caller holds the lock; the forked
// glide holds it too (the same open file), until it exits.
static int start(const struct paths *paths, char key) {
    (void)unlink(paths->socket);  // left by a glide that died
    int listener = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (listener < 0) {
        perror("volume-glide: socket");
        return 1;
    }
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    memcpy(address.sun_path, paths->socket, sizeof(address.sun_path));
    if (bind(listener, (const struct sockaddr *)&address, sizeof(address)) != 0 || listen(listener, 16) != 0) {
        perror("volume-glide: listen");
        (void)close(listener);
        return 1;
    }

    pid_t pid = fork();
    if (pid < 0) {
        perror("volume-glide: fork");
        (void)unlink(paths->socket);
        (void)close(listener);
        return 1;
    }
    if (pid > 0) {
        // The child has the socket and the lock; keys wait in its backlog until it takes them
        (void)close(listener);
        return 0;
    }

    (void)setsid();
    if (chdir("/") != 0) {
        perror("volume-glide: chdir");
    }
    int null = open("/dev/null", O_RDWR | O_CLOEXEC);
    if (null >= 0) {
        (void)dup2(null, STDIN_FILENO);
        (void)dup2(null, STDOUT_FILENO);
        (void)close(null);
    }

    struct glide g = {.listener = listener, .shown = -1, .icons = getenv("VOLUME_GLIDE_ICONS"), .speed = 100.0 / SWEEP};
    const char *sweep = getenv("VOLUME_GLIDE_SWEEP");
    if (sweep != NULL) {
        char *end = NULL;
        double seconds = strtod(sweep, &end);
        if (end != sweep && *end == '\0' && seconds >= 0.1 && seconds <= 5.0) {
            g.speed = 100.0 / seconds;
        }
    }
    if (g.icons != NULL && g.icons[0] != '/') {
        g.icons = NULL;
    }
    g.loop = pa_mainloop_new();
    if (g.loop == NULL) {
        (void)unlink(paths->socket);
        (void)close(listener);
        return 1;
    }
    g.api = pa_mainloop_get_api(g.loop);
    // main() closes the lock when this returns, the last thing before exiting
    return run(&g, paths, key);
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
    struct timeval wait = {
        .tv_sec = ANSWER_TIMEOUT_MS / 1000,
        .tv_usec = (suseconds_t)(ANSWER_TIMEOUT_MS % 1000) * 1000,
    };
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
        (void)fprintf(stderr, "volume-glide: XDG_RUNTIME_DIR is not set\n");
        return false;
    }
    int a = snprintf(paths->socket, sizeof(paths->socket), "%s/volume-glide.sock", dir);
    int b = snprintf(paths->lock, sizeof(paths->lock), "%s/volume-glide.lock", dir);
    if (a < 0 || (size_t)a >= sizeof(paths->socket) || b < 0 || (size_t)b >= sizeof(paths->lock)) {
        (void)fprintf(stderr, "volume-glide: XDG_RUNTIME_DIR is too long\n");
        return false;
    }
    return true;
}

// The key a command line means, or 0
static char key_of(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "mute") == 0) {
        return MUTE;
    }
    if (argc == 2 && strcmp(argv[1], "mic-mute") == 0) {
        return MIC_MUTE;
    }
    if (argc != 3) {
        return 0;
    }
    bool up = strcmp(argv[2], "up") == 0;
    if (!up && strcmp(argv[2], "down") != 0) {
        return 0;
    }
    if (strcmp(argv[1], "press") == 0) {
        return up ? PRESS_UP : PRESS_DOWN;
    }
    if (strcmp(argv[1], "release") == 0) {
        return up ? RELEASE_UP : RELEASE_DOWN;
    }
    return 0;
}

int main(int argc, char **argv) {
    char key = key_of(argc, argv);
    if (key == 0) {
        (void)fprintf(stderr, "usage: volume-glide press|release up|down, volume-glide mute|mic-mute\n");
        return 2;
    }
    (void)signal(SIGPIPE, SIG_IGN);

    struct paths paths;
    if (!make_paths(&paths)) {
        return 1;
    }
    // A release with no glide running has nothing to stop
    bool release_only = false;
    if (key == RELEASE_UP || key == RELEASE_DOWN) {
        release_only = true;
    }

    for (int attempt = 0; attempt < ATTEMPTS; attempt++) {
        if (hand_over(&paths, key) == HANDED) {
            return 0;
        }
        int lock_fd = open(paths.lock, O_RDWR | O_CREAT | O_CLOEXEC, 0600);
        if (lock_fd < 0) {
            perror("volume-glide: lock");
            return 1;
        }
        if (flock(lock_fd, LOCK_EX | LOCK_NB) == 0) {
            int status = release_only ? 0 : start(&paths, key);
            (void)close(lock_fd);
            return status;
        }
        // A glide is starting, or exiting
        (void)close(lock_fd);
        pause_ms(5);
    }
    (void)fprintf(stderr, "volume-glide: no glide took the key\n");
    return 1;
}

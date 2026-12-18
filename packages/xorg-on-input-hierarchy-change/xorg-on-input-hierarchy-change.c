#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>
#include <stdbool.h>
#include <sys/wait.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

enum { DEBOUNCE_MS = 64 };

static void run_command(char **argv) {
    pid_t pid = fork();
    if (pid < 0) {
        perror("fork");
        return;
    }
    if (pid == 0) {
        // Running the command given on the command line is what this program is for
        execvp(argv[0], argv); // NOLINT(clang-analyzer-optin.taint.GenericTaint)
        perror("execvp");
        // _exit, not exit: the child must not flush the parent's stdio buffers a second time
        _exit(1);
    }
    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            perror("waitpid");
            break;
        }
    }
}

static bool is_hierarchy_event(XEvent *xev, int xi_opcode) {
    if (xev->type == GenericEvent && xev->xgeneric.extension == xi_opcode) {
        // evtype is set without the data; the data is fetched only to be released at once
        bool hierarchy = xev->xcookie.evtype == XI_HierarchyChanged;
        if (XGetEventData(xev->xgeneric.display, &xev->xcookie)) {
            XFreeEventData(xev->xgeneric.display, &xev->xcookie);
        }
        return hierarchy;
    }
    return false;
}

static void sleep_ms(long ms) {
    struct timespec left = {.tv_sec = ms / 1000, .tv_nsec = (ms % 1000) * 1000000L};
    while (nanosleep(&left, &left) < 0 && errno == EINTR) {
    }
}

int main(int argc, char **argv) {
    if (argc < 2) {
        (void)fprintf(stderr, "Usage: %s <command> [args...]\n", argc > 0 ? argv[0] : "xorg-on-input-hierarchy-change");
        return 1;
    }

    Display *dpy = XOpenDisplay(NULL);
    if (!dpy) {
        (void)fprintf(stderr, "Failed to open X display\n");
        return 1;
    }

    int xi_opcode = 0;
    int event = 0;
    int error = 0;
    if (!XQueryExtension(dpy, "XInputExtension", &xi_opcode, &event, &error)) {
        (void)fprintf(stderr, "X Input extension not available.\n");
        (void)XCloseDisplay(dpy);
        return 1;
    }

    int major = 2;
    int minor = 2;
    if (XIQueryVersion(dpy, &major, &minor) != Success) {
        (void)fprintf(stderr, "XI2 not supported. Server supports %d.%d\n", major, minor);
        (void)XCloseDisplay(dpy);
        return 1;
    }

    Window root = DefaultRootWindow(dpy);

    XIEventMask evmask;
    unsigned char mask[XIMaskLen(XI_LASTEVENT)] = {0};
    evmask.deviceid = XIAllDevices;
    evmask.mask_len = sizeof(mask);
    evmask.mask = mask;
    XISetMask(mask, XI_HierarchyChanged);

    if (XISelectEvents(dpy, root, &evmask, 1) != Success) {
        (void)fprintf(stderr, "Failed to select XI_HierarchyChanged events\n");
        (void)XCloseDisplay(dpy);
        return 1;
    }
    (void)XFlush(dpy);

    (void)printf("Listening for XI_HierarchyChanged events...\n");
    (void)printf("Will run:");
    for (int i = 1; i < argc; i++) {
        (void)printf(" %s", argv[i]);
    }
    (void)printf("\n");

    while (true) {
        XEvent xev;

        // Blocking wait for an event
        (void)XNextEvent(dpy, &xev);
        (void)fprintf(stderr, "Received event, type: %d\n", xev.type);
        if (!is_hierarchy_event(&xev, xi_opcode)) {
            continue;
        }

        (void)fprintf(stderr, "Debouncing for %d ms\n", DEBOUNCE_MS);
        // Sleep for debounce timeout
        sleep_ms(DEBOUNCE_MS);

        int drained = 0;
        // Drain all pending events from the queue
        while (XPending(dpy) > 0) {
            (void)XNextEvent(dpy, &xev);
            drained++;
            // Just discard - we already know we need to run the command
        }

        (void)fprintf(stderr, "Drained %d events\n", drained);
        (void)fprintf(stderr, "Executing command\n");

        // Run the command
        run_command(&argv[1]);
    }
}

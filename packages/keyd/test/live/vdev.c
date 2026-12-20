/*
 * Creates input devices through /dev/uinput and drives them, from a script
 * given as arguments (root only). Devices are numbered from 0 in the order
 * they are created.
 *
 *   kbd <vid:pid>               a keyboard (every key up to KEY_MICMUTE)
 *   mouse <vid:pid>             a mouse: REL_X/Y, REL_WHEEL, BTN_LEFT/RIGHT
 *   abs <vid:pid> <min> <max>   a tablet-like device: ABS_X/Y with that range
 *   many <n>                    n keyboards, ids 1209:1000 upwards
 *   sleep <ms>
 *   press|release|tap <dev> <key>      key: a..z, capslock, esc, leftctrl, ...
 *   click <dev> <n>             n clicks of BTN_LEFT, 2 ms apart
 *   wheel <dev> <value> <n>     n REL_WHEEL events of that value, 2 ms apart
 *   absx <dev> <value>          one ABS_X event
 *   destroy <dev>
 *   led <path> <0|1>            write EV_LED LED_CAPSL to an event node (as a
 *                               compositor does to keyd's virtual keyboard)
 *   signal <pid> <STOP|CONT>    stop or resume a process (keyd)
 *   hold                        wait until stdin is closed
 */
#include <fcntl.h>
#include <signal.h>
#include <linux/uinput.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define MAX_DEVS 128

static int devs[MAX_DEVS];
static int ndevs;

static void die(const char *what)
{
	perror(what);
	exit(1);
}

static void ioc(int fd, unsigned long req, long arg, const char *what)
{
	if (ioctl(fd, req, arg) < 0)
		die(what);
}

static void parse_id(const char *s, struct uinput_setup *us)
{
	unsigned vid, pid;
	if (sscanf(s, "%x:%x", &vid, &pid) != 2) {
		fprintf(stderr, "bad id %s\n", s);
		exit(2);
	}
	us->id.bustype = BUS_USB;
	us->id.vendor = vid;
	us->id.product = pid;
}

static int create(const char *kind, const char *id, int min, int max)
{
	struct uinput_setup us = {0};
	int fd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
	int i;

	if (fd < 0)
		die("/dev/uinput");
	if (ndevs == MAX_DEVS) {
		fprintf(stderr, "too many devices\n");
		exit(2);
	}

	parse_id(id, &us);
	snprintf(us.name, sizeof us.name, "keyd-test %s %s", kind, id);

	if (!strcmp(kind, "kbd")) {
		ioc(fd, UI_SET_EVBIT, EV_KEY, "EV_KEY");
		ioc(fd, UI_SET_EVBIT, EV_LED, "EV_LED");
		ioc(fd, UI_SET_LEDBIT, LED_CAPSL, "LED_CAPSL");
		for (i = 1; i <= KEY_MICMUTE; i++)
			ioctl(fd, UI_SET_KEYBIT, i);
	} else if (!strcmp(kind, "mouse")) {
		ioc(fd, UI_SET_EVBIT, EV_KEY, "EV_KEY");
		ioc(fd, UI_SET_KEYBIT, BTN_LEFT, "BTN_LEFT");
		ioc(fd, UI_SET_KEYBIT, BTN_RIGHT, "BTN_RIGHT");
		ioc(fd, UI_SET_EVBIT, EV_REL, "EV_REL");
		ioc(fd, UI_SET_RELBIT, REL_X, "REL_X");
		ioc(fd, UI_SET_RELBIT, REL_Y, "REL_Y");
		ioc(fd, UI_SET_RELBIT, REL_WHEEL, "REL_WHEEL");
	} else if (!strcmp(kind, "abs")) {
		struct uinput_abs_setup a = {0};
		ioc(fd, UI_SET_EVBIT, EV_KEY, "EV_KEY");
		ioc(fd, UI_SET_KEYBIT, BTN_TOUCH, "BTN_TOUCH");
		ioc(fd, UI_SET_EVBIT, EV_ABS, "EV_ABS");
		ioc(fd, UI_SET_ABSBIT, ABS_X, "ABS_X");
		ioc(fd, UI_SET_ABSBIT, ABS_Y, "ABS_Y");
		a.absinfo.minimum = min;
		a.absinfo.maximum = max;
		a.code = ABS_X;
		ioc(fd, UI_ABS_SETUP, (long)&a, "UI_ABS_SETUP");
		a.code = ABS_Y;
		ioc(fd, UI_ABS_SETUP, (long)&a, "UI_ABS_SETUP");
	}

	ioc(fd, UI_DEV_SETUP, (long)&us, "UI_DEV_SETUP");
	ioc(fd, UI_DEV_CREATE, 0, "UI_DEV_CREATE");
	devs[ndevs] = fd;
	return ndevs++;
}

static void emit(int dev, int type, int code, int value)
{
	struct input_event ev[2] = {
		{ .type = type, .code = code, .value = value },
		{ .type = EV_SYN, .code = SYN_REPORT, .value = 0 },
	};
	if (write(devs[dev], ev, sizeof ev) != sizeof ev)
		die("write event");
}

static const struct { const char *name; int code; } keys[] = {
	{ "a", KEY_A }, { "b", KEY_B }, { "c", KEY_C }, { "d", KEY_D },
	{ "e", KEY_E }, { "f", KEY_F }, { "g", KEY_G }, { "h", KEY_H },
	{ "x", KEY_X }, { "capslock", KEY_CAPSLOCK }, { "esc", KEY_ESC },
	{ "leftctrl", KEY_LEFTCTRL }, { "leftshift", KEY_LEFTSHIFT },
	{ "leftmeta", KEY_LEFTMETA }, { "space", KEY_SPACE },
};

static int key(const char *name)
{
	for (size_t i = 0; i < sizeof keys / sizeof keys[0]; i++)
		if (!strcmp(keys[i].name, name))
			return keys[i].code;
	fprintf(stderr, "unknown key %s\n", name);
	exit(2);
}

static void msleep(long ms)
{
	struct timespec ts = { ms / 1000, (ms % 1000) * 1000000 };
	nanosleep(&ts, NULL);
}

static void led(const char *path, int on)
{
	struct input_event ev[2] = {
		{ .type = EV_LED, .code = LED_CAPSL, .value = on },
		{ .type = EV_SYN, .code = SYN_REPORT, .value = 0 },
	};
	int fd = open(path, O_WRONLY);
	if (fd < 0)
		die(path);
	if (write(fd, ev, sizeof ev) != sizeof ev)
		die("write LED");
	close(fd);
}

int main(int argc, char **argv)
{
	int i = 1;
	setvbuf(stdout, NULL, _IONBF, 0);

#define ARG() (i < argc ? argv[i++] : (fprintf(stderr, "missing argument\n"), exit(2), ""))
	while (i < argc) {
		const char *op = ARG();

		if (!strcmp(op, "kbd") || !strcmp(op, "mouse")) {
			printf("%d\n", create(op, ARG(), 0, 0));
		} else if (!strcmp(op, "abs")) {
			const char *id = ARG();
			int min = atoi(ARG());
			int max = atoi(ARG());
			printf("%d\n", create("abs", id, min, max));
		} else if (!strcmp(op, "many")) {
			int n = atoi(ARG());
			char id[16];
			for (int k = 0; k < n; k++) {
				snprintf(id, sizeof id, "1209:%04x", 0x1000 + k);
				create("kbd", id, 0, 0);
			}
		} else if (!strcmp(op, "sleep")) {
			msleep(atol(ARG()));
		} else if (!strcmp(op, "press") || !strcmp(op, "release") || !strcmp(op, "tap")) {
			int dev = atoi(ARG());
			int code = key(ARG());
			if (strcmp(op, "release"))
				emit(dev, EV_KEY, code, 1);
			if (strcmp(op, "press"))
				emit(dev, EV_KEY, code, 0);
		} else if (!strcmp(op, "click")) {
			int dev = atoi(ARG());
			int n = atoi(ARG());
			for (int k = 0; k < n; k++) {
				emit(dev, EV_KEY, BTN_LEFT, 1);
				emit(dev, EV_KEY, BTN_LEFT, 0);
				usleep(2000);	/* a burst overflows evdev's buffer: SYN_DROPPED */
			}
		} else if (!strcmp(op, "wheel")) {
			int dev = atoi(ARG());
			int value = atoi(ARG());
			int n = atoi(ARG());
			for (int k = 0; k < n; k++) {
				emit(dev, EV_REL, REL_WHEEL, value);
				usleep(2000);	/* a free-spinning wheel, 500 notches/s */
			}
		} else if (!strcmp(op, "absx")) {
			int dev = atoi(ARG());
			emit(dev, EV_ABS, ABS_X, atoi(ARG()));
		} else if (!strcmp(op, "destroy")) {
			int dev = atoi(ARG());
			ioc(devs[dev], UI_DEV_DESTROY, 0, "UI_DEV_DESTROY");
			close(devs[dev]);
		} else if (!strcmp(op, "led")) {
			const char *path = ARG();
			led(path, atoi(ARG()));
		} else if (!strcmp(op, "signal")) {
			int pid = atoi(ARG());
			const char *sig = ARG();
			if (kill(pid, !strcmp(sig, "STOP") ? SIGSTOP : SIGCONT) < 0) {
				perror("kill");
				return 1;
			}
		} else if (!strcmp(op, "hold")) {
			char buf[64];
			while (read(0, buf, sizeof buf) > 0)
				;
		} else {
			fprintf(stderr, "unknown op %s\n", op);
			return 2;
		}
	}

	return 0;
}

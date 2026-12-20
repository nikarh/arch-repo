/*
 * Function-level reproducers: each mode feeds one input to keyd's own code, the
 * way the daemon would receive it, and returns. Built against an unpatched and
 * a patched tree with ASan and UBSan (see ../run.sh); the outcome (a sanitizer
 * report, an assert, a signal, a hang, exit 3 for a check of our own) is the
 * result. No root, no devices: what needs those is in ../live.
 *
 * daemon.c is included so its static functions (handle_client, event_handler)
 * can be called as the event loop calls them.
 */
#include "daemon.c"
#include "ini.h"

static struct config cfg;

static uint8_t code_of(const char *name)
{
	for (int i = 0; i < 256; i++)
		if (keycode_table[i].name && !strcmp(keycode_table[i].name, name))
			return i;
	fprintf(stderr, "unknown key %s\n", name);
	exit(2);
}

static void out_key(uint8_t code, uint8_t pressed) { (void)code; (void)pressed; }
static void out_layer(const struct keyboard *k, const struct layer *l, uint8_t a) { (void)k; (void)l; (void)a; }

static struct keyboard *load(const char *path)
{
	static struct output out = { .send_key = out_key, .on_layer_change = out_layer };

	if (config_parse(&cfg, path) < 0) {
		printf("config_parse failed\n");
		exit(0);
	}

	return new_keyboard(&cfg, &out);
}

static void key(struct keyboard *kbd, uint8_t code, int pressed, long t)
{
	struct key_event ev = { .code = code, .pressed = pressed, .timestamp = t };
	kbd_process_events(kbd, &ev, 1);
}

/* The daemon's side of one socket connection, as event_handler() runs it after accept(). */
static void client(int type, const void *data, size_t sz, int mode)
{
	int sv[2];
	struct ipc_message msg = {0};

	socketpair(AF_UNIX, SOCK_STREAM, 0, sv);
	msg.type = type;
	msg.sz = sz;
	memcpy(msg.data, data, sz);

	switch (mode) {
	case 0: /* well-behaved: send, then read the reply */
		write(sv[1], &msg, sizeof msg);
		break;
	case 1: /* send, then hang up without reading the reply */
		write(sv[1], &msg, sizeof msg);
		close(sv[1]);
		break;
	case 2: /* 4 bytes of a message, then hang up */
		write(sv[1], &msg, 4);
		close(sv[1]);
		break;
	case 3: /* connect and send nothing, keep the connection open */
		break;
	}

	handle_client(sv[0]);
	printf("handle_client returned\n");
}

int main(int argc, char **argv)
{
	const char *mode = argv[1];

	signal(SIGPIPE, SIG_IGN); /* as keyd.c does */
	setvbuf(stdout, NULL, _IONBF, 0);

	if (!strcmp(mode, "config")) {
		/* config_parse() on a file, as reload() does */
		printf("config_parse=%d\n", config_parse(&cfg, argv[2]));
	} else if (!strcmp(mode, "config-tty")) {
		/* the same, with colours on, as when stdout is a terminal */
		suppress_colours = 0;
		printf("config_parse=%d\n", config_parse(&cfg, argv[2]));
	} else if (!strcmp(mode, "press")) {
		/* load a config, then press and release each key named */
		struct keyboard *kbd = load(argv[2]);
		long t = 1000;
		for (int i = 3; i < argc; i++) {
			uint8_t code = code_of(argv[i]);
			key(kbd, code, 1, t++);
			key(kbd, code, 0, t++);
		}
	} else if (!strcmp(mode, "bind")) {
		/* `keyd bind <expr>`: IPC_BIND runs kbd_eval() on the client's text */
		struct keyboard *kbd = load(argv[2]);
		int r = kbd_eval(kbd, argv[3]);
		printf("kbd_eval=%d\n", r);
		if (!r) {
			/* use the binding: press every key once */
			long t = 1000;
			for (int c = 1; c < 120; c++) {
				key(kbd, c, 1, t++);
				key(kbd, c, 0, t++);
			}
		}
	} else if (!strcmp(mode, "ini-name")) {
		/* a section header of 300 characters */
		char buf[512];
		struct ini *ini;
		memset(buf, 0, sizeof buf);
		buf[0] = '[';
		memset(buf + 1, 'a', 300);
		buf[301] = ']';
		buf[302] = '\n';
		ini = ini_parse_string(buf, NULL);
		if (ini && ini->nr_sections && strnlen(ini->sections[0].name, sizeof ini->sections[0].name) == sizeof ini->sections[0].name) {
			printf("section name is not NUL-terminated\n");
			return 3;
		}
		printf("ok\n");
	} else if (!strcmp(mode, "keyseq")) {
		/* parse_key_sequence() on "C-" in a buffer of exactly its size */
		char *s = malloc(3);
		uint8_t code, mods;
		memcpy(s, "C-", 3);
		printf("parse_key_sequence=%d\n", parse_key_sequence(s, &code, &mods));
		free(s);
	} else if (!strcmp(mode, "ipc-input")) {
		client(IPC_INPUT, argv[2], strlen(argv[2]), 0);
	} else if (!strcmp(mode, "ipc-macro")) {
		client(IPC_MACRO, argv[2], strlen(argv[2]), 0);
	} else if (!strcmp(mode, "ipc-hangup")) {
		client(IPC_INPUT, "a", 1, 1);
	} else if (!strcmp(mode, "ipc-short")) {
		client(IPC_INPUT, "a", 1, 2);
	} else if (!strcmp(mode, "ipc-silent")) {
		client(IPC_INPUT, "a", 1, 3);
	} else if (!strcmp(mode, "overload")) {
		/* hold an overloadt() key, click an unmanaged mouse 20 times: each click is
		   KEYD_EXTERNAL_MOUSE_BUTTON down and up (daemon.c, CAP_MOUSE branch) */
		struct keyboard *kbd = load(argv[2]);
		key(kbd, KEYD_CAPSLOCK, 1, 1000);
		for (int i = 0; i < 20; i++) {
			key(kbd, KEYD_EXTERNAL_MOUSE_BUTTON, 1, 1001 + i);
			key(kbd, KEYD_EXTERNAL_MOUSE_BUTTON, 0, 1001 + i);
		}
	} else if (!strcmp(mode, "chordhold")) {
		/* hold a chord within chord_hold_timeout, click 20 times */
		struct keyboard *kbd = load(argv[2]);
		key(kbd, KEYD_A, 1, 1000);
		key(kbd, KEYD_B, 1, 1001);
		for (int i = 0; i < 20; i++) {
			key(kbd, KEYD_EXTERNAL_MOUSE_BUTTON, 1, 1002 + i);
			key(kbd, KEYD_EXTERNAL_MOUSE_BUTTON, 0, 1002 + i);
		}
	} else if (!strcmp(mode, "chords")) {
		/* hold four chords at once */
		struct keyboard *kbd = load(argv[2]);
		uint8_t keys[] = { KEYD_A, KEYD_B, KEYD_C, KEYD_D, KEYD_E, KEYD_F, KEYD_G, KEYD_H };
		for (int i = 0; i < 8; i++)
			key(kbd, keys[i], 1, 1000 + i);
	} else if (!strcmp(mode, "macros")) {
		/* a key bound to a macro, struck 200 times within macro_timeout: each strike
		   schedules a wake-up, the table holds 128 */
		struct keyboard *kbd = load(argv[2]);
		for (int i = 0; i < 200; i++) {
			key(kbd, KEYD_A, 1, 1000);
			key(kbd, KEYD_A, 0, 1000);
		}
	} else if (!strcmp(mode, "abs")) {
		/* device_read_event() on an absolute axis: abs <value> <min> <max> */
		int p[2];
		struct device dev = {0};
		struct input_event ev = { .type = EV_ABS, .code = ABS_X, .value = atoi(argv[2]) };
		struct device_event *d;
		pipe(p);
		write(p[1], &ev, sizeof ev);
		dev.fd = p[0];
		dev._minx = atoi(argv[3]);
		dev._maxx = atoi(argv[4]);
		d = device_read_event(&dev);
		printf("x=%d\n", d ? d->x : 0);
	} else if (!strcmp(mode, "scroll")) {
		/* event_handler() on a wheel event of a managed mouse: scroll <value> */
		static struct device dev;
		struct device_event devev = { .type = DEV_MOUSE_SCROLL, .y = atoi(argv[3]) };
		struct event ev = { .type = EV_DEV_EVENT, .dev = &dev, .devev = &devev, .timestamp = 1000 };
		dev.data = load(argv[2]);
		active_kbd = dev.data;
		event_handler(&ev);
		printf("event_handler returned\n");
	} else if (!strcmp(mode, "timestamps")) {
		/* event_handler() before and after the millisecond clock passes 2^31:
		   the event loop stores get_time_ms() in ev.timestamp */
		struct event ev = { .type = EV_TIMEOUT };
		long before = 2147483000L, after = 2147484000L;
		ev.timestamp = before;
		event_handler(&ev);
		ev.timestamp = after;
		event_handler(&ev);
		printf("event_handler returned\n");
	} else {
		fprintf(stderr, "unknown mode %s\n", mode);
		return 2;
	}

	return 0;
}

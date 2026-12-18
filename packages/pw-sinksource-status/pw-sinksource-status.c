/*
 * pw-sinksource-status - PipeWire audio status tool
 *
 * Monitors default audio sink or source, outputs JSON for waybar or
 * i3status-rs. Replaces pa-input.sh / pa-output.sh shell scripts.
 *
 * Usage: pw-sinksource-status [--i3statusrs] [--debug] <sink|source>
 *
 * Single-threaded: everything runs in the callbacks of a pw_main_loop.
 */
#include <pipewire/extensions/metadata.h>
#include <pipewire/pipewire.h>
#include <spa/param/props.h>
#include <spa/pod/iter.h>
#include <spa/pod/parser.h>

#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum {
  NAME_SIZE = 512,     /* default device names from metadata */
  DISPLAY_SIZE = 1024, /* display name, plain and escaped */
  OUTPUT_SIZE = 2048,  /* one line of output */
};

/* ── name remapping ──────────────────────────────────────────────── */

struct name_map {
  char *key;
  char *value;
  struct name_map *next;
};

/* ── per-node tracking ───────────────────────────────────────────── */

struct state;

struct node_info {
  uint32_t id;
  char *name;        /* node.name  (metadata matching) */
  char *description; /* node.description (display) */
  char *media_class; /* media.class */
  bool muted;
  bool subscribed; /* param subscription active */
  struct pw_proxy *proxy;
  struct spa_hook node_listener;
  struct spa_hook proxy_listener;
  struct state *state;
  struct node_info *next;
};

/* ── global state ────────────────────────────────────────────────── */

struct state {
  struct pw_main_loop *loop;
  struct pw_context *context;
  struct pw_core *core;
  struct pw_registry *registry;
  struct spa_hook registry_listener;
  struct spa_hook core_listener;

  /* metadata */
  struct pw_proxy *metadata;
  struct spa_hook metadata_listener;

  /* default device names from metadata */
  char default_sink_name[NAME_SIZE];
  char default_source_name[NAME_SIZE];

  /* linked list of tracked nodes */
  struct node_info *nodes;

  /* config name remapping */
  struct name_map *sink_map;
  struct name_map *source_map;

  /* mode: true = source, false = sink */
  bool source_mode;

  /* output mode */
  bool i3statusrs;
  bool debug;

  /* roundtrip sync */
  int pending_seq;
  bool initial_sync_done;

  /* output dedup */
  char last_output[OUTPUT_SIZE];
};

/* ── forward declarations ────────────────────────────────────────── */

static void output_status(struct state *s);
static void subscribe_default_node(struct state *s);

/* ── helpers ─────────────────────────────────────────────────────── */

static const char *map_name(const struct name_map *map, const char *desc) {
  for (const struct name_map *m = map; m; m = m->next) {
    if (strcmp(m->key, desc) == 0) {
      return m->value;
    }
  }
  return desc;
}

static void free_map(struct name_map *m) {
  while (m) {
    struct name_map *next = m->next;
    free(m->key);
    free(m->value);
    free(m);
    m = next;
  }
}

static void free_node(struct node_info *n) {
  if (n->proxy) {
    pw_proxy_destroy(n->proxy);
  }
  free(n->name);
  free(n->description);
  free(n->media_class);
  free(n);
}

/* ── config parser ───────────────────────────────────────────────── */

/*
 * Config format (~/.config/pw-sinksource-status/config):
 *   [sink]
 *   "key with spaces" = "value"
 *   [source]
 *   "key" = "value"
 *
 * Supports \" escape inside quoted strings.
 */

static char *parse_quoted(const char **p) {
  if (**p != '"') {
    return NULL;
  }
  (*p)++; /* skip opening quote */

  size_t cap = 64;
  size_t len = 0;
  char *buf = (char *)malloc(cap);
  if (!buf) {
    return NULL;
  }

  while (**p && **p != '"') {
    if (**p == '\\' && *(*p + 1) == '"') {
      (*p)++; /* skip backslash */
    }
    if (len + 1 >= cap) {
      cap *= 2;
      char *tmp = (char *)realloc(buf, cap);
      if (!tmp) {
        free(buf);
        return NULL;
      }
      buf = tmp;
    }
    buf[len++] = **p;
    (*p)++;
  }
  if (**p == '"') {
    (*p)++;
  }
  buf[len] = '\0';
  return buf;
}

static const char *skip_blanks(const char *p) {
  while (*p == ' ' || *p == '\t') {
    p++;
  }
  return p;
}

/* Parses a line of "key" = "value" into a new entry, NULL if it is not one */
static struct name_map *parse_entry(const char *p) {
  char *key = parse_quoted(&p);
  if (!key) {
    return NULL;
  }

  /* skip whitespace and = */
  p = skip_blanks(p);
  if (*p != '=') {
    free(key);
    return NULL;
  }
  p = skip_blanks(p + 1);

  char *value = parse_quoted(&p);
  if (!value) {
    free(key);
    return NULL;
  }

  struct name_map *entry = (struct name_map *)calloc(1, sizeof(*entry));
  if (!entry) {
    free(key);
    free(value);
    return NULL;
  }
  entry->key = key;
  entry->value = value;
  return entry;
}

static void print_config(const struct state *s, const char *path) {
  (void)fprintf(stderr, "[config] loaded from %s\n", path);
  for (const struct name_map *m = s->sink_map; m; m = m->next) {
    (void)fprintf(stderr, "[config] sink: \"%s\" -> \"%s\"\n", m->key,
                  m->value);
  }
  for (const struct name_map *m = s->source_map; m; m = m->next) {
    (void)fprintf(stderr, "[config] source: \"%s\" -> \"%s\"\n", m->key,
                  m->value);
  }
}

static void load_config(struct state *s) {
  const char *home = getenv("HOME");
  if (!home) {
    return;
  }

  char path[512];
  int path_len = snprintf(path, sizeof(path),
                          "%s/.config/pw-sinksource-status/config", home);
  if (path_len < 0 || (size_t)path_len >= sizeof(path)) {
    return; /* HOME too long: no config, rather than another file */
  }

  FILE *f = fopen(path, "r");
  if (!f) {
    return;
  }

  struct name_map **current = NULL;
  char line[1024];

  while (fgets(line, sizeof(line), f)) {
    /* strip trailing newline */
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
      line[--len] = '\0';
    }

    /* skip blank lines and comments */
    const char *p = skip_blanks(line);
    if (*p == '\0' || *p == '#') {
      continue;
    }

    /* section header */
    if (*p == '[') {
      if (strncmp(p, "[sink]", 6) == 0) {
        current = &s->sink_map;
      } else if (strncmp(p, "[source]", 8) == 0) {
        current = &s->source_map;
      } else {
        current = NULL;
      }
      continue;
    }

    if (!current) {
      continue;
    }

    struct name_map *entry = parse_entry(p);
    if (entry) {
      entry->next = *current;
      *current = entry;
    }
  }
  (void)fclose(f); /* opened for reading: nothing is lost when this fails */

  if (s->debug) {
    print_config(s, path);
  }
}

/* ── JSON output ─────────────────────────────────────────────────── */

static void json_escape(const char *in, char *out, size_t out_size) {
  static const char hex[] = "0123456789abcdef";
  size_t j = 0;
  for (size_t i = 0; in[i] && j + 6 < out_size; i++) {
    unsigned char c = (unsigned char)in[i];
    if (c == '"') {
      out[j++] = '\\';
      out[j++] = '"';
    } else if (c == '\\') {
      out[j++] = '\\';
      out[j++] = '\\';
    } else if (c < 0x20) {
      /* \u00XX */
      out[j++] = '\\';
      out[j++] = 'u';
      out[j++] = '0';
      out[j++] = '0';
      out[j++] = hex[(unsigned)c >> 4U];
      out[j++] = hex[(unsigned)c & 0xFU];
    } else {
      out[j++] = in[i];
    }
  }
  out[j] = '\0';
}

static const char *default_name(const struct state *s) {
  return s->source_mode ? s->default_source_name : s->default_sink_name;
}

static bool has_media_class(const struct node_info *n, const char *mc) {
  if (n->media_class == NULL) {
    return false;
  }
  return strcmp(n->media_class, mc) == 0;
}

static bool has_name(const struct node_info *n, const char *name) {
  if (n->name == NULL) {
    return false;
  }
  return strcmp(n->name, name) == 0;
}

/*
 * The current default node, NULL if there is none. In source mode the default
 * source may point to a sink, then *is_monitor is set.
 */
static struct node_info *find_default_node(const struct state *s,
                                           bool *is_monitor) {
  const char *target_name = default_name(s);
  *is_monitor = false;
  if (!target_name[0]) {
    return NULL;
  }

  const char *own_class = s->source_mode ? "Audio/Source" : "Audio/Sink";
  for (struct node_info *n = s->nodes; n; n = n->next) {
    if (has_name(n, target_name) && has_media_class(n, own_class)) {
      return n;
    }
  }
  if (s->source_mode) {
    for (struct node_info *n = s->nodes; n; n = n->next) {
      if (has_name(n, target_name) && has_media_class(n, "Audio/Sink")) {
        *is_monitor = true;
        return n;
      }
    }
  }
  return NULL;
}

/* The state based on active streams */
static const char *find_state(const struct state *s,
                              const struct node_info *def) {
  if (!def) {
    return "idle";
  }
  const char *stream_class =
      s->source_mode ? "Stream/Input/Audio" : "Stream/Output/Audio";
  for (const struct node_info *n = s->nodes; n; n = n->next) {
    if (has_media_class(n, stream_class)) {
      return "critical";
    }
  }
  return "info";
}

static void output_status(struct state *s) {
  bool is_monitor = false;
  const struct node_info *def = find_default_node(s, &is_monitor);
  const char *state_str = find_state(s, def);

  /* get display name */
  const char *display = "";
  char monitor_buf[DISPLAY_SIZE];
  if (def && def->description) {
    const char *desc = def->description;
    if (is_monitor) {
      /* a description too long is shortened, as it would be in escaped_name */
      (void)snprintf(monitor_buf, sizeof(monitor_buf), "Monitor of %s", desc);
      desc = monitor_buf;
    }
    const struct name_map *map = s->source_mode ? s->source_map : s->sink_map;
    display = map_name(map, desc);
  }

  bool muted = false;
  if (def) {
    muted = def->muted;
  }

  char escaped_name[DISPLAY_SIZE];
  json_escape(display, escaped_name, sizeof(escaped_name));

  /* fits: the escaped name and icon are shorter than DISPLAY_SIZE + 64 */
  char buf[OUTPUT_SIZE];
  if (s->i3statusrs) {
    const char *icon = s->source_mode ? "microphone" : "headphones";
    (void)snprintf(buf, sizeof(buf),
                   "{\"text\":\"%s\",\"icon\":\"%s\",\"state\":\"%s\"}",
                   escaped_name, icon, state_str);
  } else {
    const char *icon = NULL;
    if (s->source_mode) {
      icon = muted ? "\xef\x84\xb1" : "\xef\x84\xb0"; /* U+F131 : U+F130 */
    } else {
      icon = muted ? "\xf3\xb0\x9f\x8e"
                   : "\xf3\xb0\x8b\x8b"; /* U+F07CE : U+F02CB */
    }

    char escaped_icon[64];
    json_escape(icon, escaped_icon, sizeof(escaped_icon));

    (void)snprintf(buf, sizeof(buf), "{\"text\":\"%s %s\",\"class\":\"%s\"}",
                   escaped_icon, escaped_name, state_str);
  }

  /* dedup: only emit if output changed */
  if (strcmp(buf, s->last_output) == 0) {
    return;
  }
  memcpy(s->last_output, buf, strlen(buf) + 1);

  /* a reader that has gone away ends the program with SIGPIPE */
  (void)puts(buf);
  (void)fflush(stdout);
}

/* ── node events ─────────────────────────────────────────────────── */

static bool is_current_default(const struct node_info *ni) {
  const char *target = default_name(ni->state);
  if (target[0] == '\0') {
    return false;
  }
  return has_name(ni, target);
}

static void node_event_info(void *data, const struct pw_node_info *info) {
  struct node_info *ni = (struct node_info *)data;
  struct state *s = ni->state;

  if ((info->change_mask & PW_NODE_CHANGE_MASK_PROPS) != 0 && info->props) {
    const char *desc = spa_dict_lookup(info->props, PW_KEY_NODE_DESCRIPTION);
    if (desc) {
      free(ni->description);
      ni->description = strdup(desc);
    }
    const char *name = spa_dict_lookup(info->props, PW_KEY_NODE_NAME);
    if (name) {
      free(ni->name);
      ni->name = strdup(name);
    }
  }

  /* only output if this is the current default node */
  if (s->initial_sync_done && is_current_default(ni)) {
    output_status(s);
  }
}

static void node_event_param(void *data, int seq, uint32_t id, uint32_t index,
                             uint32_t next, const struct spa_pod *param) {
  (void)seq;
  (void)index;
  (void)next;
  struct node_info *ni = (struct node_info *)data;
  struct state *s = ni->state;

  if (!param || id != SPA_PARAM_Props) {
    return;
  }

  /* look in the props object for SPA_PROP_mute */
  const struct spa_pod_prop *prop =
      spa_pod_find_prop(param, NULL, SPA_PROP_mute);
  if (!prop) {
    return;
  }

  bool muted = false;
  if (spa_pod_get_bool(&prop->value, &muted) < 0) {
    return; /* not a bool: says nothing about mute */
  }
  if (ni->muted != muted) {
    ni->muted = muted;
    if (s->debug) {
      (void)fprintf(stderr, "[node %u] mute -> %s\n", ni->id,
                    muted ? "true" : "false");
    }
    if (s->initial_sync_done) {
      output_status(s);
    }
  }
}

static const struct pw_node_events node_events = {
    PW_VERSION_NODE_EVENTS,
    .info = node_event_info,
    .param = node_event_param,
};

/* ── proxy events (for cleanup on destroy) ───────────────────────── */

static void proxy_destroy(void *data) {
  struct node_info *ni = (struct node_info *)data;
  spa_hook_remove(&ni->node_listener);
  spa_hook_remove(&ni->proxy_listener);
  ni->proxy = NULL;
}

static const struct pw_proxy_events proxy_events = {
    PW_VERSION_PROXY_EVENTS,
    .destroy = proxy_destroy,
};

/* ── subscribe to params on the current default node ─────────────── */

static void subscribe_default_node(struct state *s) {
  const char *target_name = default_name(s);
  if (target_name[0] == '\0') {
    return;
  }
  for (struct node_info *n = s->nodes; n; n = n->next) {
    if (!has_name(n, target_name) || n->subscribed || !n->proxy) {
      continue;
    }
    if (has_media_class(n, "Audio/Sink") ||
        (s->source_mode && has_media_class(n, "Audio/Source"))) {
      uint32_t params[] = {SPA_PARAM_Props};
      if (pw_node_subscribe_params((struct pw_node *)n->proxy, params, 1) <
          0) {
        (void)fprintf(stderr, "[subscribe] node %u (%s) failed\n", n->id,
                      n->name);
        continue;
      }
      n->subscribed = true;
      if (s->debug) {
        (void)fprintf(stderr, "[subscribe] node %u (%s)\n", n->id, n->name);
      }
    }
  }
}

/* ── registry events ─────────────────────────────────────────────── */

static bool is_tracked_class(const char *mc, bool source_mode) {
  if (!mc) {
    return false;
  }
  if (strcmp(mc, "Audio/Sink") == 0 || strcmp(mc, "Audio/Source") == 0) {
    return true;
  }
  /* only track the stream class relevant to our mode */
  if (source_mode) {
    return strcmp(mc, "Stream/Input/Audio") == 0;
  }
  return strcmp(mc, "Stream/Output/Audio") == 0;
}

static void bind_metadata(struct state *s, uint32_t id,
                          const struct spa_dict *props) {
  if (props) {
    const char *name = spa_dict_lookup(props, PW_KEY_METADATA_NAME);
    if (name && strcmp(name, "default") != 0) {
      return;
    }
  }
  s->metadata = (struct pw_proxy *)pw_registry_bind(
      s->registry, id, PW_TYPE_INTERFACE_Metadata, PW_VERSION_METADATA, 0);
  if (s->debug) {
    (void)fprintf(stderr, "[metadata] bound id=%u\n", id);
  }
}

static void add_node(struct state *s, uint32_t id, const char *mc,
                     const struct spa_dict *props) {
  struct node_info *ni = (struct node_info *)calloc(1, sizeof(*ni));
  if (!ni) {
    (void)fprintf(stderr, "[node +] id=%u: out of memory\n", id);
    return;
  }
  ni->id = id;
  ni->state = s;

  const char *name = spa_dict_lookup(props, PW_KEY_NODE_NAME);
  if (name) {
    ni->name = strdup(name);
  }

  const char *desc = spa_dict_lookup(props, PW_KEY_NODE_DESCRIPTION);
  if (desc) {
    ni->description = strdup(desc);
  }

  ni->media_class = strdup(mc);

  /* only bind proxy for sink/source nodes (need params for mute) */
  if (strcmp(mc, "Audio/Sink") == 0 || strcmp(mc, "Audio/Source") == 0) {
    ni->proxy = (struct pw_proxy *)pw_registry_bind(
        s->registry, id, PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, 0);
    if (ni->proxy) {
      pw_proxy_add_listener(ni->proxy, &ni->proxy_listener, &proxy_events, ni);
      (void)pw_node_add_listener((struct pw_node *)ni->proxy,
                                 &ni->node_listener, &node_events, ni);
    }
  }

  /* prepend to list */
  ni->next = s->nodes;
  s->nodes = ni;

  if (s->debug) {
    (void)fprintf(stderr, "[node +] id=%u class=%s name=%s desc=%s\n", id, mc,
                  name ? name : "(null)", desc ? desc : "(null)");
  }
}

static void registry_global(void *data, uint32_t id, uint32_t permissions,
                            const char *type, uint32_t version,
                            const struct spa_dict *props) {
  (void)permissions;
  (void)version;
  struct state *s = (struct state *)data;

  /* handle metadata object */
  if (strcmp(type, PW_TYPE_INTERFACE_Metadata) == 0 && !s->metadata) {
    bind_metadata(s, id, props);
    return;
  }

  /* handle nodes */
  if (strcmp(type, PW_TYPE_INTERFACE_Node) != 0 || !props) {
    return;
  }
  const char *mc = spa_dict_lookup(props, PW_KEY_MEDIA_CLASS);
  if (!is_tracked_class(mc, s->source_mode)) {
    return;
  }

  add_node(s, id, mc, props);

  if (s->initial_sync_done) {
    subscribe_default_node(s);
    output_status(s);
  }
}

static void registry_global_remove(void *data, uint32_t id) {
  struct state *s = (struct state *)data;
  struct node_info **pp = &s->nodes;

  while (*pp) {
    struct node_info *n = *pp;
    if (n->id == id) {
      *pp = n->next;
      if (s->debug) {
        (void)fprintf(stderr, "[node -] id=%u name=%s\n", id,
                      n->name ? n->name : "(null)");
      }
      free_node(n);
      if (s->initial_sync_done) {
        output_status(s);
      }
      return;
    }
    pp = &n->next;
  }
}

static const struct pw_registry_events registry_events = {
    PW_VERSION_REGISTRY_EVENTS,
    .global = registry_global,
    .global_remove = registry_global_remove,
};

/* ── metadata events ─────────────────────────────────────────────── */

/*
 * Metadata value for default.audio.sink is JSON like: {"name":"alsa_output..."}
 * Minimal parser: find "name":" then extract the value.
 */
static void extract_metadata_name(const char *json, char *out,
                                  size_t out_size) {
  out[0] = '\0';
  if (!json) {
    return;
  }

  const char *key = "\"name\":\"";
  /* found by hand: glibc's strstr is a macro that expands to itself, which
   * clang's -Wdisabled-macro-expansion reports */
  size_t key_len = strlen(key);
  const char *p = json;
  while (*p && strncmp(p, key, key_len) != 0) {
    p++;
  }
  if (!*p) {
    return;
  }
  p += key_len;

  size_t i = 0;
  while (*p && *p != '"' && i + 1 < out_size) {
    if (*p == '\\' && *(p + 1)) {
      p++;
    }
    out[i++] = *p++;
  }
  out[i] = '\0';
}

/* Sets a default device name from a metadata value, true if it changed */
static bool update_default_name(const struct state *s, const char *key,
                                char name[NAME_SIZE], const char *value) {
  char old[NAME_SIZE];
  memcpy(old, name, NAME_SIZE);
  extract_metadata_name(value, name, NAME_SIZE);
  bool changed = strcmp(old, name) != 0;
  if (s->debug && changed) {
    (void)fprintf(stderr, "[metadata] %s = %s\n", key, name);
  }
  return changed;
}

static int metadata_property(void *data, uint32_t subject, const char *key,
                             const char *type, const char *value) {
  (void)type;
  struct state *s = (struct state *)data;

  if (subject != 0 || !key) {
    return 0;
  }

  bool changed = false;

  if (strcmp(key, "default.audio.sink") == 0) {
    changed = update_default_name(s, key, s->default_sink_name, value);
  } else if (strcmp(key, "default.audio.source") == 0) {
    changed = update_default_name(s, key, s->default_source_name, value);
  }

  if (changed && s->initial_sync_done) {
    subscribe_default_node(s);
    output_status(s);
  }

  return 0;
}

static const struct pw_metadata_events metadata_events = {
    PW_VERSION_METADATA_EVENTS,
    .property = metadata_property,
};

/* ── core events (for roundtrip sync) ────────────────────────────── */

static void core_done(void *data, uint32_t id, int seq) {
  struct state *s = (struct state *)data;

  if (id != PW_ID_CORE || seq != s->pending_seq) {
    return;
  }

  if (!s->initial_sync_done) {
    s->initial_sync_done = true;
    if (s->debug) {
      (void)fprintf(stderr, "[core] initial sync done\n");
    }

    /* now add metadata listener if we have metadata */
    if (s->metadata) {
      (void)pw_metadata_add_listener((struct pw_metadata *)s->metadata,
                                     &s->metadata_listener, &metadata_events,
                                     s);
    }

    /* subscribe to default node params after a second roundtrip
     * so metadata events have been processed */
    s->pending_seq = pw_core_sync(s->core, PW_ID_CORE, 0);
  } else {
    /* second sync: metadata has been processed */
    subscribe_default_node(s);
    output_status(s);
  }
}

static const struct pw_core_events core_events = {
    PW_VERSION_CORE_EVENTS,
    .done = core_done,
};

/* ── main ────────────────────────────────────────────────────────── */

static _Noreturn void usage(const char *prog) {
  (void)fprintf(stderr, "Usage: %s [--i3statusrs] [--debug] <sink|source>\n",
                prog);
  exit(1);
}

static void parse_args(struct state *s, int argc, char *argv[]) {
  const char *prog = argc > 0 ? argv[0] : "pw-sinksource-status";
  bool got_mode = false;
  for (int i = 1; i < argc; i++) {
    if (strcmp(argv[i], "--i3statusrs") == 0) {
      s->i3statusrs = true;
    } else if (strcmp(argv[i], "--debug") == 0) {
      s->debug = true;
    } else if (strcmp(argv[i], "sink") == 0) {
      s->source_mode = false;
      got_mode = true;
    } else if (strcmp(argv[i], "source") == 0) {
      s->source_mode = true;
      got_mode = true;
    } else {
      usage(prog);
    }
  }
  if (!got_mode) {
    usage(prog);
  }
}

/* Connects to PipeWire and starts listening, false if it can't */
static bool connect_pipewire(struct state *s) {
  s->loop = pw_main_loop_new(NULL);
  if (!s->loop) {
    return false;
  }
  s->context = pw_context_new(pw_main_loop_get_loop(s->loop), NULL, 0);
  if (!s->context) {
    return false;
  }
  s->core = pw_context_connect(s->context, NULL, 0);
  if (!s->core) {
    return false;
  }

  (void)pw_core_add_listener(s->core, &s->core_listener, &core_events, s);

  s->registry = pw_core_get_registry(s->core, PW_VERSION_REGISTRY, 0);
  if (!s->registry) {
    return false;
  }
  (void)pw_registry_add_listener(s->registry, &s->registry_listener,
                                 &registry_events, s);

  /* trigger roundtrip to wait for initial globals */
  s->pending_seq = pw_core_sync(s->core, PW_ID_CORE, 0);
  return true;
}

/* Releases what connect_pipewire and load_config made, whatever got made */
static void cleanup(struct state *s) {
  while (s->nodes) {
    struct node_info *n = s->nodes;
    s->nodes = n->next;
    free_node(n);
  }

  if (s->metadata) {
    pw_proxy_destroy(s->metadata);
  }
  if (s->registry) {
    pw_proxy_destroy((struct pw_proxy *)s->registry);
  }
  if (s->core) {
    (void)pw_core_disconnect(s->core);
  }
  if (s->context) {
    pw_context_destroy(s->context);
  }
  if (s->loop) {
    pw_main_loop_destroy(s->loop);
  }
  pw_deinit();

  free_map(s->sink_map);
  free_map(s->source_map);
}

int main(int argc, char *argv[]) {
  struct state s = {0};

  parse_args(&s, argc, argv);
  load_config(&s);

  pw_init(&argc, &argv);

  if (!connect_pipewire(&s)) {
    (void)fprintf(stderr, "error: can't connect to PipeWire\n");
    cleanup(&s);
    return 1;
  }

  (void)pw_main_loop_run(s.loop);

  cleanup(&s);
  return 0;
}

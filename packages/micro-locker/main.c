#include <dbus/dbus.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define LOGIND_SERVICE "org.freedesktop.login1"
#define LOGIND_PATH "/org/freedesktop/login1"
#define LOGIND_MANAGER_INTERFACE "org.freedesktop.login1.Manager"
#define LOGIND_SESSION_INTERFACE "org.freedesktop.login1.Session"

static char *get_session_id(DBusConnection *conn) {
  dbus_uint32_t pid = (dbus_uint32_t)getpid();

  DBusMessage *message = dbus_message_new_method_call(
      LOGIND_SERVICE, LOGIND_PATH, LOGIND_MANAGER_INTERFACE, "GetSessionByPID");

  if (message == NULL) {
    (void)fprintf(stderr, "Couldn't allocate dbus message\n");
    exit(1);
  }

  if (!dbus_message_append_args(message, DBUS_TYPE_UINT32, &pid,
                                DBUS_TYPE_INVALID)) {
    (void)fprintf(stderr, "Couldn't append arguments to a dbus message\n");
    dbus_message_unref(message);
    exit(1);
  }

  DBusError error;
  dbus_error_init(&error);
  DBusMessage *reply =
      dbus_connection_send_with_reply_and_block(conn, message, -1, &error);

  dbus_message_unref(message);

  if (reply == NULL) {
    (void)fprintf(stderr, "Dbus call error. %s: %s\n", error.name,
                  error.message);
    dbus_error_free(&error);
    exit(1);
  }

  const char *path = NULL;
  if (!dbus_message_get_args(reply, &error, DBUS_TYPE_OBJECT_PATH, &path,
                             DBUS_TYPE_INVALID)) {
    (void)fprintf(stderr, "No session id\n");
    dbus_error_free(&error);
    dbus_message_unref(reply);
    exit(1);
  }

  // path points into reply, so it is copied before reply is released
  char *sessionId = strdup(path);
  dbus_message_unref(reply);
  if (sessionId == NULL) {
    (void)fprintf(stderr, "Out of memory\n");
    exit(1);
  }

  return sessionId;
}

// Adds a match rule for the signal member of the session interface on the session at path
static void add_session_match(DBusConnection *conn, const char *member,
                              const char *path) {
  char *rule = NULL;
  if (asprintf(&rule,
               "type='signal'"
               ",sender='" LOGIND_SERVICE "'"
               ",interface='" LOGIND_SESSION_INTERFACE "'"
               ",member='%s'"
               ",path='%s'",
               member, path) < 0) {
    (void)fprintf(stderr, "Out of memory\n");
    exit(1);
  }

  DBusError error;
  dbus_error_init(&error);
  dbus_bus_add_match(conn, rule, &error);
  free(rule);
  if (dbus_error_is_set(&error)) {
    (void)fprintf(stderr, "Couldn't add a dbus match. %s: %s\n", error.name,
                  error.message);
    dbus_error_free(&error);
    exit(1);
  }
}

static void run_env(const char *env) {
  const char *value = getenv(env);
  if (value != NULL) {
    (void)printf("Running command '%s'\n", value);
    // Running the command the user put in the environment is what this program is for
    int res = system(value); // NOLINT(bugprone-command-processor,cert-env33-c,clang-analyzer-optin.taint.GenericTaint)
    if (res != 0) {
      (void)printf("Command '%s' failed with code %d\n", value, res);
    }
  }
}

static void handle_prepare_for_sleep(DBusMessage *msg) {
  DBusError error;
  dbus_bool_t active = FALSE;
  dbus_error_init(&error);
  if (dbus_message_get_args(msg, &error, DBUS_TYPE_BOOLEAN, &active,
                            DBUS_TYPE_INVALID)) {
    if (active) {
      (void)printf("Got suspend message\n");
      run_env("ON_SUSPEND");
    } else {
      (void)printf("Got resume message\n");
      run_env("ON_RESUME");
    }
  }

  if (dbus_error_is_set(&error)) {
    (void)fprintf(stderr, "Unable to get PrepareForSleep arg. %s: %s\n",
                  error.name, error.message);
    dbus_error_free(&error);
  }
}

static void handle_message(DBusMessage *msg) {
  if (dbus_message_is_signal(msg, LOGIND_SESSION_INTERFACE, "Lock")) {
    (void)printf("Got lock message\n");
    run_env("ON_LOCK");
  } else if (dbus_message_is_signal(msg, LOGIND_SESSION_INTERFACE, "Unlock")) {
    (void)printf("Got unlock message\n");
    run_env("ON_UNLOCK");
  } else if (dbus_message_is_signal(msg, LOGIND_MANAGER_INTERFACE,
                                    "PrepareForSleep")) {
    handle_prepare_for_sleep(msg);
  }
}

int main(void) {
  DBusError err;
  dbus_error_init(&err);

  /* connect to the daemon bus */
  DBusConnection *conn = dbus_bus_get(DBUS_BUS_SYSTEM, &err);
  if (!conn) {
    (void)fprintf(stderr, "Failed to get a session DBus connection: %s\n",
                  err.message);
    dbus_error_free(&err);
    return 1;
  }

  char *sessionId = get_session_id(conn);
  add_session_match(conn, "Unlock", sessionId);
  add_session_match(conn, "Lock", sessionId);
  free(sessionId);

  dbus_bus_add_match(conn,
                     "type='signal'"
                     ",sender='" LOGIND_SERVICE "'"
                     ",interface='" LOGIND_MANAGER_INTERFACE "'"
                     ",member='PrepareForSleep'",
                     &err);
  if (dbus_error_is_set(&err)) {
    (void)fprintf(stderr, "Couldn't add a dbus match. %s: %s\n", err.name,
                  err.message);
    dbus_error_free(&err);
    return 1;
  }

  (void)printf("Starting dbus listener\n");
  // read_write returns false only once the connection is closed
  while (dbus_connection_read_write(conn, -1)) {
    DBusMessage *msg = dbus_connection_pop_message(conn);
    while (msg != NULL) {
      handle_message(msg);
      dbus_message_unref(msg);
      msg = dbus_connection_pop_message(conn);
    }
  }

  (void)fprintf(stderr, "Disconnected from DBus\n");
  dbus_connection_unref(conn);
  return 1;
}

/*
 * A client of keyd's socket that misbehaves, built against the tree's keyd.h
 * for its struct ipc_message.
 *
 *   ipcpoke <socket> ping            send an empty IPC_INPUT, wait up to 3 s for the reply
 *   ipcpoke <socket> short           send 4 bytes of a message, hang up
 *   ipcpoke <socket> silent <secs>   connect, send nothing, hang up after <secs>
 *   ipcpoke <socket> hangup          send a whole message, hang up before the reply
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>
#include "keyd.h"

int main(int argc, char **argv)
{
	struct sockaddr_un addr = { .sun_family = AF_UNIX };
	struct ipc_message msg = {0};
	int sd = socket(AF_UNIX, SOCK_STREAM, 0);
	const char *mode = argv[2];

	strncpy(addr.sun_path, argv[1], sizeof addr.sun_path - 1);
	if (connect(sd, (struct sockaddr *)&addr, sizeof addr) < 0) {
		perror("connect");
		return 1;
	}

	msg.type = IPC_INPUT;

	if (!strcmp(mode, "ping")) {
		struct timeval tv = { .tv_sec = 3 };
		size_t n = 0;
		setsockopt(sd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
		if (write(sd, &msg, sizeof msg) != sizeof msg)
			return 1;
		while (n < sizeof msg) {
			ssize_t r = read(sd, (char *)&msg + n, sizeof msg - n);
			if (r <= 0) {
				fprintf(stderr, "no reply\n");
				return 1;
			}
			n += r;
		}
		return 0;
	} else if (!strcmp(mode, "short")) {
		write(sd, &msg, 4);
	} else if (!strcmp(mode, "silent")) {
		sleep(atoi(argv[3]));
	} else if (!strcmp(mode, "hangup")) {
		msg.sz = 1;
		msg.data[0] = 'a';
		write(sd, &msg, sizeof msg);
	}

	close(sd);
	return 0;
}

/*
 * K29: vkbd_init() with the kernel side stubbed, so it runs unprivileged. Built
 * with -m32, where a pointer (4 bytes) is smaller than struct vkbd (8 bytes).
 */
#include <stdarg.h>
#include <stdio.h>
#include "keyd.h"

int open(const char *p, int f, ...) { (void)p; (void)f; return 100; }
int ioctl(int fd, unsigned long req, ...) { (void)fd; (void)req; return 0; }
ssize_t write(int fd, const void *b, size_t n) { (void)fd; (void)b; return n; }
const struct keycode_table_ent keycode_table[256];
void _keyd_log(int level, const char *fmt, ...) { (void)level; (void)fmt; }
void die(const char *fmt, ...) { (void)fmt; _exit(1); }
int log_level;

int main(void)
{
	struct vkbd *v = vkbd_init("test");
	printf("ok %p\n", (void *)v);
	return 0;
}

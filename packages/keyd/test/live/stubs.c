/*
 * Linked into the test daemons with -Wl,--wrap=mlockall,--wrap=sched_setscheduler.
 * keyd locks all its memory and runs SCHED_FIFO at startup. Under ASan, locking
 * would try to fault in the sanitizer's terabytes of shadow memory, and a test
 * that makes the daemon spin must not starve the VM: both become no-ops here.
 * keyd's own code is unchanged.
 */
#include <sched.h>

int __wrap_mlockall(int flags) { (void)flags; return 0; }
int __wrap_sched_setscheduler(int pid, int policy, const struct sched_param *sp) { (void)pid; (void)policy; (void)sp; return 0; }

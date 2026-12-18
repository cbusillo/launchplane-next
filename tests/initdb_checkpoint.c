#include <dlfcn.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

FILE *fopen(const char *path, const char *mode)
{
    FILE *(*open_file)(const char *, const char *) = dlsym(RTLD_NEXT, "fopen");
    const char *checkpoint = getenv("INITDB_CHECKPOINT");
    const char *basename = strrchr(path, '/');

    if (checkpoint && basename && mode[0] == 'w' && strcmp(basename + 1, checkpoint) == 0)
        raise(SIGSTOP);
    return open_file(path, mode);
}

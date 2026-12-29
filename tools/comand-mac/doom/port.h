// C and file APIs used by the single-player build of linuxdoom.
#ifndef DOOM_CE_PORT_H
#define DOOM_CE_PORT_H
#include "sdk.h"
#include <stdarg.h>

#define alloca __builtin_alloca
#define abs __builtin_abs
#define strcasecmp ce__stricmp
#define strncasecmp ce__strnicmp
#define strcmp ce_strcmp
#define strncmp ce_strncmp
#define strcpy ce_strcpy
#define strncpy ce_strncpy
#define strcat ce_strcat
#define atoi ce_atoi
#define realloc ce_realloc
int strcasecmp(const char *, const char *);
int strncasecmp(const char *, const char *, size_t);
int strcmp(const char *, const char *);
int strncmp(const char *, const char *, size_t);
char *strcpy(char *, const char *);
char *strncpy(char *, const char *, size_t);
char *strcat(char *, const char *);
int atoi(const char *);
void *realloc(void *, size_t);
static inline int toupper(int c) { return c >= 'a' && c <= 'z' ? c - 32 : c; }

typedef void FILE;
#define stderr NULL
#define stdout NULL
#define setbuf(...) ((void)0)
#define getchar() 0
#define mkdir(...) ((void)0)
#define getenv(name) ""
#define R_OK 4
#define SEEK_SET 0
#define SEEK_END 2
#define O_RDONLY 0
#define O_WRONLY 1
#define O_CREAT 2
#define O_TRUNC 4
struct stat { int st_size; };
int access(const char *name, int mode);
#define open(...) file_open(__VA_ARGS__)
#define close(fd) file_close(fd)
int file_open(const char *name, int flags, ...);
int file_close(int fd);
int fstat(int fd, struct stat *info);
int read(int fd, void *p, int size);
int write(int fd, const void *p, int size);
int lseek(int fd, int offset, int mode);

// No console, response files or user config in the CE port.
#define fopen(...) NULL
#define feof(...) 1
#define fscanf(...) (-1)
#define sscanf(...) (-1)
#define fseek(...) ((void)0)
#define ftell(...) 0
#define fread(...) ((void)0)
#define fclose(...) ((void)0)
#define fprintf(...) ((void)0)
#define printf(...) ((void)0)
int sprintf(char *out, const char *format, ...);
_Noreturn void exit(int code);
#endif

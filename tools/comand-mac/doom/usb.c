// CE companion for the SDK's disposable COMAND session. The VM maps the
// subprocessor's USB source selection to SDK_ACTION for this process only.
#include "sdk.h"

typedef struct {
    void *process, *thread;
    uint32_t pid, tid;
} ProcessInfo;

extern int ce_CreateProcessW(const wchar_t *, wchar_t *, void *, void *, int, unsigned,
                             void *, void *, void *, ProcessInfo *);
extern unsigned ce_GetLastError(void);
extern unsigned ce_WaitForSingleObject(void *, unsigned);
extern int ce_CloseHandle(void *);

int app_main(void) {
    while (!(sdk_keys() & SDK_ACTION)) sdk_sleep(200);
    wchar_t args[] = L"";
    ProcessInfo child;
    if (!ce_CreateProcessW(L"\\UH\\DOOM.EXE", args, NULL, NULL, 0, 0, NULL, NULL, NULL, &child))
        return ce_GetLastError();
    ce_CloseHandle(child.thread);
    ce_WaitForSingleObject(child.process, UINT32_MAX);
    ce_CloseHandle(child.process);
    return 0;
}

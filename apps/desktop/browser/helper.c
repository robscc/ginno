#include "include/capi/cef_app_capi.h"
#include "include/cef_api_hash.h"
#include <dlfcn.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
int main(int argc, char **argv) {
  char exe[4096], dir[4096], path[8192];
  uint32_t len = sizeof(exe);
  if (_NSGetExecutablePath(exe, &len) || !realpath(exe, dir))
    return 30;
  for (int i = 0; i < 4; i++) {
    char *p = strrchr(dir, '/');
    if (!p)
      return 31;
    *p = 0;
  }
  snprintf(
      path, sizeof(path),
      "%s/Chromium Embedded Framework.framework/Libraries/libcef_sandbox.dylib",
      dir);
  void *s = dlopen(path, RTLD_NOW | RTLD_LOCAL);
  if (!s) {
    fprintf(stderr, "sandbox load %s\n", dlerror());
    return 32;
  }
  void *(*init)(int, char **) = dlsym(s, "cef_sandbox_initialize");
  void (*fini)(void *) = dlsym(s, "cef_sandbox_destroy");
  if (!init || !fini)
    return 33;
  void *ctx = init(argc, argv);
  if (!ctx) {
    fprintf(stderr, "sandbox init failed\n");
    return 34;
  }
  snprintf(
      path, sizeof(path),
      "%s/Chromium Embedded Framework.framework/Chromium Embedded Framework",
      dir);
  void *lib = dlopen(path, RTLD_NOW | RTLD_GLOBAL);
  if (!lib) {
    fprintf(stderr, "cef load %s\n", dlerror());
    return 35;
  }
  const char *(*hash)(int, int) = dlsym(lib, "cef_api_hash");
  int (*exec)(const cef_main_args_t *, cef_app_t *, void *) =
      dlsym(lib, "cef_execute_process");
  if (!hash || !exec || !hash(CEF_API_VERSION, 0))
    return 36;
  cef_main_args_t args = {argc, argv};
  int ret = exec(&args, NULL, NULL);
  fini(ctx);
  return ret;
}

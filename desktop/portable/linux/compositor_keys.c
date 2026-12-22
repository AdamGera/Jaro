// Generated Wayland stubs wrap varargs. Keep the protocol and event loop policy in Rust.
#include <wayland-client.h>
#include "xx-hotkey-v1.h"
#include <errno.h>
#include <stdbool.h>
#include <poll.h>
#include <string.h>
#include <unistd.h>

extern void jaro_key_event(void *, unsigned);
extern int jaro_listen(int, const char **);
int main(int argc, const char **argv) { return jaro_listen(argc, argv); }

static struct wl_display *display;
static struct xx_hotkey_manager_v1 *manager;
static uint32_t global_id;
static void global(void *data, struct wl_registry *registry, uint32_t name, const char *iface, uint32_t version) {
    (void)data;
    if (!manager && version >= 1 && strcmp(iface, xx_hotkey_manager_v1_interface.name) == 0) {
        global_id = name;
        manager = wl_registry_bind(registry, name, &xx_hotkey_manager_v1_interface, 1);
    }
}
static void removed(void *data, struct wl_registry *registry, uint32_t name) {
    (void)data; (void)registry;
    if (name == global_id) manager = NULL;
}
static const struct wl_registry_listener registry_listener = {global, removed};
bool jaro_connect(void) {
    display = wl_display_connect(NULL);
    if (!display) return false;
    struct wl_registry *registry = wl_display_get_registry(display);
    if (!registry || wl_registry_add_listener(registry, &registry_listener, NULL) < 0 ||
        wl_display_roundtrip(display) < 0 || !manager) return false;
    xx_hotkey_manager_v1_set_app_id(manager, "local.jardaudio.desktop");
    return true;
}
static void bound(void *p, struct xx_hotkey_v1 *key) { (void)key; jaro_key_event(p, 0); }
static void denied(void *p, struct xx_hotkey_v1 *key, uint32_t reason, const char *message) {
    (void)key; (void)message; (void)reason;
    jaro_key_event(p, 1);
}
static void revoked(void *p, struct xx_hotkey_v1 *key, const char *message) {
    (void)key; (void)message;
    jaro_key_event(p, 2);
}
static void triggered(void *p, struct xx_hotkey_v1 *key, uint32_t serial, uint32_t time) {
    (void)key; (void)serial; (void)time;
    jaro_key_event(p, 3);
}
static void released(void *p, struct xx_hotkey_v1 *key, uint32_t serial, uint32_t time) {
    (void)key; (void)serial; (void)time;
    jaro_key_event(p, 4);
}
static const struct xx_hotkey_v1_listener listener = {bound, denied, revoked, triggered, released};
bool jaro_bind(void *p, uint32_t sym, uint32_t mods, const char *description) {
    struct xx_hotkey_v1 *key = xx_hotkey_manager_v1_create_hotkey(manager);
    if (!key || xx_hotkey_v1_add_listener(key, &listener, p) < 0) return false;
    xx_hotkey_v1_set_description(key, description);
    xx_hotkey_v1_set_key_trigger(key, sym, mods);
    xx_hotkey_v1_commit(key);
    return true;
}
bool jaro_dispatch(void) {
    if (!manager || wl_display_dispatch_pending(display) < 0 || wl_display_flush(display) < 0) return false;
    struct pollfd fds[] = {{wl_display_get_fd(display), POLLIN, 0}, {STDIN_FILENO, POLLIN, 0}};
    int rc;
    do rc = poll(fds, 2, -1); while (rc < 0 && errno == EINTR);
    return rc > 0 && !fds[1].revents && wl_display_dispatch(display) >= 0 && manager;
}

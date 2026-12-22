// Minimal isolated xx-hotkey-v1 server. Never touches the host keyboard.
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <wayland-server.h>
#include "server.h"

static struct wl_resource *primary;
static void app_id(struct wl_client *c, struct wl_resource *r, const char *app) {
    assert(strcmp(app, "local.jardaudio.desktop") == 0);
}
static void description(struct wl_client *c, struct wl_resource *r, const char *text) {
    assert(*text);
}
static void trigger(struct wl_client *c, struct wl_resource *r, uint32_t sym, uint32_t mods) {
    if (sym == 'd') {
        assert(mods == 7);
        primary = r;
    }
    if (sym == '1') assert(mods == 3);
    wl_resource_set_user_data(r, (void *)(uintptr_t)sym);
}
static void commit(struct wl_client *c, struct wl_resource *r) {
    if ((uintptr_t)wl_resource_get_user_data(r) == '2')
        xx_hotkey_v1_send_denied(r, 0, "Already taken");
    else
        xx_hotkey_v1_send_bound(r);
}
static const struct xx_hotkey_v1_interface key_impl = {
    .set_description=description, .set_key_trigger=trigger, .commit=commit
};
static void create(struct wl_client *c, struct wl_resource *m, uint32_t id) {
    struct wl_resource *key = wl_resource_create(c, &xx_hotkey_v1_interface, 1, id);
    wl_resource_set_implementation(key, &key_impl, NULL, NULL);
}
static const struct xx_hotkey_manager_v1_interface manager_impl = {.set_app_id=app_id, .create_hotkey=create};
static void bind_manager(struct wl_client *c, void *data, uint32_t version, uint32_t id) {
    struct wl_resource *m = wl_resource_create(c, &xx_hotkey_manager_v1_interface, 1, id);
    wl_resource_set_implementation(m, &manager_impl, NULL, NULL);
}
static int input(int fd, uint32_t mask, void *data) {
    int cmd = getchar();
    if (cmd == 'd') xx_hotkey_v1_send_triggered(primary, 1, 123);
    if (cmd == 'u') xx_hotkey_v1_send_released(primary, 2, 134);
    if (cmd == 'r') xx_hotkey_v1_send_revoked(primary, "withdrawn");
    if (cmd == EOF) wl_display_terminate(data);
    return 0;
}
int main(void) {
    struct wl_display *server = wl_display_create();
    setvbuf(stdin, NULL, _IONBF, 0);
    assert(wl_global_create(server, &xx_hotkey_manager_v1_interface, 1, NULL, bind_manager));
    assert(wl_display_add_socket(server, "test-keys") == 0);
    assert(wl_event_loop_add_fd(wl_display_get_event_loop(server), 0, WL_EVENT_READABLE, input, server));
    puts("ready");
    fflush(stdout);
    wl_display_run(server);
    return 0;
}

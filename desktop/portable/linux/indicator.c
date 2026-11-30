#include <gtk/gtk.h>
#include <gdk/x11/gdkx.h>
#include <X11/extensions/shape.h>
#include <gtk4-layer-shell.h>
#include <errno.h>
#include <fcntl.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#include "../dictation_meter.h"
#include "overlay_bounds.h"

static Meter meter;
static gint64 started;
static GMainLoop *loop;
static int announced_stage = -1;

static gboolean clear_capture_cards(gpointer data) {
    GtkWindow *window = data;
    GdkSurface *surface = gtk_native_get_surface(GTK_NATIVE(window));
    OverlayBounds anchor = {0};
    GdkRectangle monitor;
    if (!overlay_monitor(surface, &anchor, &monitor)) return G_SOURCE_CONTINUE;
    anchor.left = (monitor.width - METER_WIDTH) / 2;
    anchor.right = anchor.left + METER_WIDTH;

    g_autoptr(GDir) dir = g_dir_open(overlay_directory(), 0, NULL);
    g_autoptr(GArray) blockers = g_array_new(FALSE, FALSE, sizeof(OverlayBounds));
    const char *entry;
    while (dir && (entry = g_dir_read_name(dir))) {
        if (!g_str_has_prefix(entry, OVERLAY_PREFIX)) continue;
        g_autofree char *path = g_build_filename(overlay_directory(), entry, NULL);
        int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
        if (fd < 0) continue;
        OverlayBounds box;
        struct stat info;
        // A crashed helper may leave a file, but cannot keep the exclusive lock.
        gboolean live = !fstat(fd, &info) && S_ISREG(info.st_mode)
            && flock(fd, LOCK_SH | LOCK_NB) < 0 && errno == EWOULDBLOCK;
        if (live && read(fd, &box, sizeof(box)) == sizeof(box) &&
            !strncmp(anchor.output, box.output, sizeof(box.output)) &&
            anchor.left < box.right + OVERLAY_GAP && anchor.right + OVERLAY_GAP > box.left &&
            box.top >= 0 && box.bottom > box.top && box.bottom <= monitor.height)
            g_array_append_val(blockers, box);
        close(fd);
    }
    int margin = METER_MARGIN, previous;
    do {
        previous = margin;
        for (guint i = 0; i < blockers->len; i++) {
            OverlayBounds box = g_array_index(blockers, OverlayBounds, i);
            int below = box.bottom + OVERLAY_GAP;
            if (margin < below && margin + METER_HEIGHT + OVERLAY_GAP > box.top && below + METER_HEIGHT <= monitor.height)
                margin = below;
        }
    } while (margin != previous);

    if (GDK_IS_X11_DISPLAY(gdk_surface_get_display(surface))) {
        G_GNUC_BEGIN_IGNORE_DEPRECATIONS
        Display *display = gdk_x11_display_get_xdisplay(gdk_surface_get_display(surface));
        Window xid = gdk_x11_surface_get_xid(surface);
        G_GNUC_END_IGNORE_DEPRECATIONS
        int scale = gdk_surface_get_scale_factor(surface);
        int y = (monitor.y + margin) * scale;
        int x = (monitor.x + anchor.left) * scale;
        XWindowAttributes current;
        if (XGetWindowAttributes(display, xid, &current) && current.y != y) {
            XMoveWindow(display, xid, x, y);
            XFlush(display);
        }
    } else if (gtk_layer_get_margin(window, GTK_LAYER_SHELL_EDGE_TOP) != margin) {
        gtk_layer_set_margin(window, GTK_LAYER_SHELL_EDGE_TOP, margin);
    }
    return G_SOURCE_CONTINUE;
}

static void capsule(cairo_t *cr, double x, double y, double w, double h) {
    double radius = fmin(w, h) / 2;
    cairo_new_sub_path(cr);
    cairo_arc(cr, x + w - radius, y + radius, radius, -G_PI_2, 0);
    cairo_arc(cr, x + w - radius, y + h - radius, radius, 0, G_PI_2);
    cairo_arc(cr, x + radius, y + h - radius, radius, G_PI_2, G_PI);
    cairo_arc(cr, x + radius, y + radius, radius, G_PI, G_PI * 1.5);
    cairo_close_path(cr);
}

static void paint(GtkDrawingArea *area, cairo_t *cr, int w, int h, gpointer data) {
    (void)area; (void)data;
    capsule(cr, .5, .5, w - 1, h - 1);
    cairo_set_source_rgb(cr, .090, .094, .141);
    cairo_fill_preserve(cr);
    cairo_set_source_rgb(cr, .267, .267, .345);
    cairo_set_line_width(cr, 1);
    cairo_stroke(cr);
    if (meter.processing) cairo_set_source_rgb(cr, .565, .780, .745);
    else cairo_set_source_rgb(cr, .8, .765, 1);
    double elapsed = (g_get_monotonic_time() - started) / 1000000.0;
    for (int i = 0; i < METER_BARS; i++) {
        double height = meter_height(i, elapsed, meter.level, meter.processing);
        double x = (w - METER_BAR_WIDTH) / 2.0 + (i - 2) * METER_GAP;
        capsule(cr, x, (h - height) / 2.0, METER_BAR_WIDTH, height);
        cairo_fill(cr);
    }
}

static gboolean frame(GtkWidget *widget, GdkFrameClock *clock, gpointer data) {
    (void)clock; (void)data;
    gtk_widget_queue_draw(widget);
    return G_SOURCE_CONTINUE;
}

static gboolean receive(GIOChannel *pipe, GIOCondition event, gpointer data) {
    (void)pipe;
    if (event & G_IO_IN) {
        char buffer[256];
        ssize_t bytes = read(STDIN_FILENO, buffer, sizeof(buffer));
        if (bytes < 0 && (errno == EINTR || errno == EAGAIN)) return G_SOURCE_CONTINUE;
        if (bytes > 0) {
            if (meter_read(&meter, buffer, (unsigned int)bytes) && meter.processing != announced_stage) {
                GtkWidget *status = GTK_WIDGET(data);
                const char *label = meter.processing ? "Transcribing" : "Recording";
                announced_stage = meter.processing;
                gtk_accessible_update_property(GTK_ACCESSIBLE(status), GTK_ACCESSIBLE_PROPERTY_LABEL, label, -1);
                // The window can announce before a screen reader queries the label.
                gtk_accessible_announce(GTK_ACCESSIBLE(gtk_widget_get_root(status)), label,
                                        GTK_ACCESSIBLE_ANNOUNCEMENT_PRIORITY_LOW);
            }
            return G_SOURCE_CONTINUE;
        }
    }
    g_main_loop_quit(loop);
    return G_SOURCE_REMOVE;
}

static gboolean place_x11(GdkSurface *surface, gboolean bottom) {
    GdkDisplay *display = gdk_surface_get_display(surface);
    // GTK has no portable override-redirect window API.
    G_GNUC_BEGIN_IGNORE_DEPRECATIONS
    Display *xdisplay = gdk_x11_display_get_xdisplay(display);
    Window window = gdk_x11_surface_get_xid(surface);
    G_GNUC_END_IGNORE_DEPRECATIONS
    int major, minor;
    if (!XShapeQueryVersion(xdisplay, &major, &minor) || (major == 1 && minor < 1)) return FALSE;
    Window root = DefaultRootWindow(xdisplay);
    Window pointer_root, pointer_child;
    int x = 0, y = 0, unused_x, unused_y;
    unsigned int modifiers;
    XQueryPointer(xdisplay, root, &pointer_root, &pointer_child, &x, &y, &unused_x, &unused_y, &modifiers);
    int scale = gdk_surface_get_scale_factor(surface);
    GdkRectangle box = {0, 0, DisplayWidth(xdisplay, DefaultScreen(xdisplay)) / scale,
                              DisplayHeight(xdisplay, DefaultScreen(xdisplay)) / scale};
    GListModel *monitors = gdk_display_get_monitors(display);
    for (guint i = 0; i < g_list_model_get_n_items(monitors); i++) {
        GdkMonitor *monitor = g_list_model_get_item(monitors, i);
        GdkRectangle geometry;
        gdk_monitor_get_geometry(monitor, &geometry);
        g_object_unref(monitor);
        if (x / scale >= geometry.x && x / scale < geometry.x + geometry.width &&
            y / scale >= geometry.y && y / scale < geometry.y + geometry.height) {
            box = geometry;
            break;
        }
    }
    int width = METER_WIDTH * scale, height = METER_HEIGHT * scale;
    int px = (box.x + (box.width - METER_WIDTH) / 2) * scale;
    int py = (bottom ? box.y + box.height - METER_HEIGHT - METER_MARGIN : box.y + METER_MARGIN) * scale;
    XSetWindowAttributes attributes = {.override_redirect = True};
    XChangeWindowAttributes(xdisplay, window, CWOverrideRedirect, &attributes);
    XWMHints hints = {.flags = InputHint, .input = False};
    XSetWMHints(xdisplay, window, &hints);
    XMoveWindow(xdisplay, window, px, py);
    XRectangle *outline = g_new(XRectangle, height);
    double radius = height / 2.0;
    for (int row = 0; row < height; row++) {
        double distance = row + .5 - radius;
        int inset = (int)(radius - sqrt(radius * radius - distance * distance));
        outline[row] = (XRectangle){inset, row, width - 2 * inset, 1};
    }
    XShapeCombineRectangles(xdisplay, window, ShapeBounding, 0, 0, outline, height, ShapeSet, YSorted);
    g_free(outline);
    XFlush(xdisplay);
    return TRUE;
}

int main(int argc, char **argv) {
    if (argc != 2 || (strcmp(argv[1], "top") && strcmp(argv[1], "bottom"))) return 2;
    if (!gtk_init_check()) return 3;
    gboolean x11 = GDK_IS_X11_DISPLAY(gdk_display_get_default());
    if (!x11 && !gtk_layer_is_supported()) {
        if (g_getenv("DISPLAY") && g_setenv("GDK_BACKEND", "x11", TRUE)) execv(argv[0], argv);
        return 3;
    }
    gboolean bottom = strcmp(argv[1], "bottom") == 0;
    GtkWindow *window = GTK_WINDOW(gtk_window_new());
    gtk_window_set_title(window, "Jaro Dictation Indicator");
    gtk_accessible_update_property(GTK_ACCESSIBLE(window), GTK_ACCESSIBLE_PROPERTY_DESCRIPTION, "Dictation", -1);
    gtk_window_set_decorated(window, FALSE);
    gtk_window_set_resizable(window, FALSE);
    gtk_window_set_default_size(window, METER_WIDTH, METER_HEIGHT);
    gtk_widget_set_focusable(GTK_WIDGET(window), FALSE);
    gtk_widget_add_css_class(GTK_WIDGET(window), "jaro-dictation-indicator");
    GtkCssProvider *style = gtk_css_provider_new();
    gtk_css_provider_load_from_string(style, ".jaro-dictation-indicator { background: transparent; box-shadow: none; }");
    gtk_style_context_add_provider_for_display(gdk_display_get_default(), GTK_STYLE_PROVIDER(style),
                                               GTK_STYLE_PROVIDER_PRIORITY_APPLICATION);
    g_object_unref(style);
    if (!x11) {
        GtkLayerShellEdge edge = bottom ? GTK_LAYER_SHELL_EDGE_BOTTOM : GTK_LAYER_SHELL_EDGE_TOP;
        gtk_layer_init_for_window(window);
        gtk_layer_set_namespace(window, "jaro-dictation");
        gtk_layer_set_layer(window, GTK_LAYER_SHELL_LAYER_OVERLAY);
        gtk_layer_set_keyboard_mode(window, GTK_LAYER_SHELL_KEYBOARD_MODE_NONE);
        gtk_layer_set_anchor(window, edge, TRUE);
        gtk_layer_set_margin(window, edge, METER_MARGIN);
        gtk_layer_set_exclusive_zone(window, 0);
    }
    GtkWidget *area = g_object_new(GTK_TYPE_DRAWING_AREA, "accessible-role", GTK_ACCESSIBLE_ROLE_LABEL, NULL);
    gtk_accessible_update_property(GTK_ACCESSIBLE(area), GTK_ACCESSIBLE_PROPERTY_DESCRIPTION, "Dictation", -1);
    gtk_window_set_child(window, area);
    gtk_drawing_area_set_draw_func(GTK_DRAWING_AREA(area), paint, NULL, NULL);
    gtk_widget_realize(GTK_WIDGET(window));
    GdkSurface *surface = gtk_native_get_surface(GTK_NATIVE(window));
    if (x11 && !place_x11(surface, bottom)) return 3;
    cairo_region_t *empty = cairo_region_create();
    gdk_surface_set_input_region(surface, empty);
    cairo_region_destroy(empty);
    GIOChannel *pipe = g_io_channel_unix_new(STDIN_FILENO);
    g_io_add_watch(pipe, G_IO_IN | G_IO_HUP | G_IO_ERR | G_IO_NVAL, receive, area);
    g_io_channel_unref(pipe);
    started = g_get_monotonic_time();
    gtk_widget_add_tick_callback(area, frame, NULL, NULL);
    gtk_widget_set_visible(GTK_WIDGET(window), TRUE);
    loop = g_main_loop_new(NULL, FALSE);
    guint dock_timer = !bottom && overlay_directory() ? g_timeout_add(125, clear_capture_cards, window) : 0;
    g_main_loop_run(loop);
    if (dock_timer) g_source_remove(dock_timer);
    gtk_window_destroy(window);
    g_main_loop_unref(loop);
    return 0;
}

#ifndef JARO_LINUX_OVERLAY_BOUNDS_H
#define JARO_LINUX_OVERLAY_BOUNDS_H

#include <gdk/gdk.h>
#include <gdk/x11/gdkx.h>

/* Bounds in logical pixels relative to the output's available edges. */
typedef struct {
    int left, right, top, bottom;
    char output[128];
} OverlayBounds;

enum { OVERLAY_GAP = 8, CARD_RIGHT = 24, CARD_TOP = 38, X11_CARD_TOP = 48, X11_CARD_INSET = 352 };
#define OVERLAY_PREFIX "overlay-"

static inline const char *overlay_directory(void) {
    /* The launcher shares this private, per-instance directory with its helpers. */
    const char *path = g_getenv("JARO_DESKTOP_TRAY");
    return path && g_path_is_absolute(path) ? path : NULL;
}

static inline gboolean overlay_monitor(GdkSurface *surface, OverlayBounds *bounds, GdkRectangle *geometry) {
    GdkDisplay *display = gdk_surface_get_display(surface);
    GdkMonitor *monitor = gdk_display_get_monitor_at_surface(display, surface);
    if (!monitor) return FALSE;
    gdk_monitor_get_geometry(monitor, geometry);
    const char *connector = gdk_monitor_get_connector(monitor);
    g_snprintf(bounds->output, sizeof(bounds->output), "%c/%s/%s/%d,%d",
               GDK_IS_X11_DISPLAY(display) ? 'x' : 'w', gdk_display_get_name(display),
               connector ? connector : "", geometry->x, geometry->y);
    return TRUE;
}

#endif

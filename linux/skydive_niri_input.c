/*
 * skydive-niri-input: minimal Wayland virtual pointer for niri/wlroots.
 *
 * ydotool's absolute pointer is unreliable on niri, so Skydive uses the
 * zwlr_virtual_pointer_unstable_v1 protocol instead. Commands are read from
 * stdin so a multi-step gesture (drag/stroke) reuses one Wayland connection.
 *
 * Usage: skydive-niri-input batch <x_extent> <y_extent> < commands
 *   move X Y
 *   click BTN [COUNT]       BTN: 1 left, 2 middle, 3 right
 *   down BTN / up BTN
 *   scroll DX DY            wheel ticks; positive = right/down
 *   sleep MS
 */
#define _DEFAULT_SOURCE
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <wayland-client.h>

#include "wlr-virtual-pointer-unstable-v1-client-protocol.h"

struct ctx {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_seat *seat;
    struct wl_output *output;
    struct zwlr_virtual_pointer_manager_v1 *manager;
    uint32_t manager_version;
    struct zwlr_virtual_pointer_v1 *pointer;
    uint32_t extent_x;
    uint32_t extent_y;
    int32_t cursor_x;
    int32_t cursor_y;
};

static void registry_global(void *data, struct wl_registry *registry, uint32_t name,
                            const char *interface, uint32_t version)
{
    struct ctx *c = data;
    if (strcmp(interface, wl_seat_interface.name) == 0 && !c->seat) {
        c->seat = wl_registry_bind(registry, name, &wl_seat_interface, version < 1 ? version : 1);
    } else if (strcmp(interface, wl_output_interface.name) == 0 && !c->output) {
        c->output = wl_registry_bind(registry, name, &wl_output_interface, version < 1 ? version : 1);
    } else if (strcmp(interface, zwlr_virtual_pointer_manager_v1_interface.name) == 0) {
        uint32_t v = version < 2 ? version : 2;
        c->manager_version = v;
        c->manager = wl_registry_bind(registry, name,
                                      &zwlr_virtual_pointer_manager_v1_interface, v);
    }
}

static void registry_global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)data;
    (void)registry;
    (void)name;
}

static const struct wl_registry_listener registry_listener = {
    .global = registry_global,
    .global_remove = registry_global_remove,
};

static uint32_t now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)(ts.tv_sec * 1000 + ts.tv_nsec / 1000000);
}

static uint32_t clamp_u32(double v, uint32_t hi)
{
    if (v < 0)
        return 0;
    if (v > (double)(hi ? hi - 1 : 0))
        return hi ? hi - 1 : 0;
    return (uint32_t)v;
}

static uint32_t evdev_button(int btn)
{
    switch (btn) {
    case 1:
        return 0x110; /* BTN_LEFT */
    case 2:
        return 0x112; /* BTN_MIDDLE */
    case 3:
        return 0x111; /* BTN_RIGHT */
    default:
        return 0x110;
    }
}

static void emit_frame(struct ctx *c)
{
    zwlr_virtual_pointer_v1_frame(c->pointer);
    wl_display_flush(c->display);
}

static void do_move(struct ctx *c, double x, double y)
{
    uint32_t px = clamp_u32(x, c->extent_x);
    uint32_t py = clamp_u32(y, c->extent_y);
    c->cursor_x = (int32_t)px;
    c->cursor_y = (int32_t)py;
    zwlr_virtual_pointer_v1_motion_absolute(
        c->pointer, now_ms(), px, py, c->extent_x, c->extent_y);
    emit_frame(c);
    usleep(8000);
}

static void do_button(struct ctx *c, int btn, int pressed)
{
    zwlr_virtual_pointer_v1_button(
        c->pointer, now_ms(), evdev_button(btn),
        pressed ? WL_POINTER_BUTTON_STATE_PRESSED : WL_POINTER_BUTTON_STATE_RELEASED);
    emit_frame(c);
}

static void do_scroll(struct ctx *c, double dx, double dy)
{
    const double step = 15.0;
    if (dy != 0) {
        int ticks = (int)dy;
        double val = ticks * step;
        zwlr_virtual_pointer_v1_axis_source(
            c->pointer, WL_POINTER_AXIS_SOURCE_WHEEL);
        zwlr_virtual_pointer_v1_axis_discrete(
            c->pointer, now_ms(), WL_POINTER_AXIS_VERTICAL_SCROLL,
            wl_fixed_from_double(val), ticks);
        zwlr_virtual_pointer_v1_axis(
            c->pointer, now_ms(), WL_POINTER_AXIS_VERTICAL_SCROLL,
            wl_fixed_from_double(val));
    }
    if (dx != 0) {
        int ticks = (int)dx;
        double val = ticks * step;
        zwlr_virtual_pointer_v1_axis_source(
            c->pointer, WL_POINTER_AXIS_SOURCE_WHEEL);
        zwlr_virtual_pointer_v1_axis_discrete(
            c->pointer, now_ms(), WL_POINTER_AXIS_HORIZONTAL_SCROLL,
            wl_fixed_from_double(val), ticks);
        zwlr_virtual_pointer_v1_axis(
            c->pointer, now_ms(), WL_POINTER_AXIS_HORIZONTAL_SCROLL,
            wl_fixed_from_double(val));
    }
    emit_frame(c);
    usleep(8000);
}

static int count_arg(int count)
{
    if (count < 1)
        return 1;
    if (count > 50)
        return 50;
    return count;
}

static int run_batch(struct ctx *c)
{
    char line[256];
    while (fgets(line, sizeof(line), stdin)) {
        char cmd[32];
        double a = 0, b = 0;
        int n = sscanf(line, "%31s %lf %lf", cmd, &a, &b);
        if (n < 1)
            continue;

        if (strcmp(cmd, "move") == 0 && n >= 3) {
            do_move(c, a, b);
        } else if (strcmp(cmd, "click") == 0 && n >= 2) {
            int btn = (int)a;
            int cnt = count_arg(n >= 3 ? (int)b : 1);
            for (int i = 0; i < cnt; i++) {
                do_button(c, btn, 1);
                usleep(35000);
                do_button(c, btn, 0);
                if (i + 1 < cnt)
                    usleep(55000);
            }
        } else if (strcmp(cmd, "down") == 0 && n >= 2) {
            do_button(c, (int)a, 1);
        } else if (strcmp(cmd, "up") == 0 && n >= 2) {
            do_button(c, (int)a, 0);
        } else if (strcmp(cmd, "scroll") == 0 && n >= 3) {
            do_scroll(c, a, b);
        } else if (strcmp(cmd, "sleep") == 0 && n >= 2) {
            if (a > 0)
                usleep((useconds_t)(a * 1000));
        } else {
            fprintf(stderr, "unknown command: %s", line);
            return 2;
        }
    }
    wl_display_roundtrip(c->display);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc < 4 || strcmp(argv[1], "batch") != 0) {
        fprintf(stderr,
                "usage: %s batch <x_extent> <y_extent> < commands\n",
                argv[0]);
        return 2;
    }

    struct ctx c;
    memset(&c, 0, sizeof(c));
    c.extent_x = (uint32_t)strtoul(argv[2], NULL, 10);
    c.extent_y = (uint32_t)strtoul(argv[3], NULL, 10);
    if (c.extent_x == 0 || c.extent_y == 0) {
        fprintf(stderr, "invalid extent\n");
        return 2;
    }

    c.display = wl_display_connect(NULL);
    if (!c.display) {
        fprintf(stderr, "failed to connect to Wayland display\n");
        return 1;
    }
    c.registry = wl_display_get_registry(c.display);
    wl_registry_add_listener(c.registry, &registry_listener, &c);
    wl_display_roundtrip(c.display);
    wl_display_roundtrip(c.display);

    if (!c.manager) {
        fprintf(stderr, "compositor does not expose zwlr_virtual_pointer_manager_v1\n");
        return 1;
    }

    if (c.manager_version >= 2 && c.output) {
        c.pointer = zwlr_virtual_pointer_manager_v1_create_virtual_pointer_with_output(
            c.manager, c.seat, c.output);
    } else {
        c.pointer = zwlr_virtual_pointer_manager_v1_create_virtual_pointer(
            c.manager, c.seat);
    }
    if (!c.pointer) {
        fprintf(stderr, "failed to create virtual pointer\n");
        return 1;
    }
    wl_display_roundtrip(c.display);

    int rc = run_batch(&c);

    zwlr_virtual_pointer_v1_destroy(c.pointer);
    zwlr_virtual_pointer_manager_v1_destroy(c.manager);
    if (c.seat)
        wl_seat_destroy(c.seat);
    if (c.output)
        wl_output_destroy(c.output);
    wl_registry_destroy(c.registry);
    wl_display_flush(c.display);
    wl_display_disconnect(c.display);
    return rc;
}

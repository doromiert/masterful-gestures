#!/usr/bin/env python3
"""One-button comparison for the running mouse-prediction service."""
import json
import socket
import threading

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk


class Comparison(Adw.Application):
    def __init__(self):
        super().__init__(application_id="com.negzero.MousePrediction.Compare")
        self.window = None
        self.enabled = False
        self.pending = False
        self.failed = False
        self.queued_command = None

    def do_activate(self):
        if self.window is None:
            self.window = Adw.ApplicationWindow(application=self, title="Mouse Smoothing",
                                                default_width=360, default_height=260)
            view = Adw.ToolbarView()
            view.add_top_bar(Adw.HeaderBar())
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          margin_top=18, margin_bottom=24, margin_start=24, margin_end=24,
                          valign=Gtk.Align.CENTER)
            icon = Gtk.Image.new_from_icon_name("input-mouse-symbolic")
            icon.set_pixel_size(40)
            box.append(icon)
            self.status = Gtk.Label(label="Checking…", wrap=True)
            self.status.add_css_class("title-2")
            box.append(self.status)
            self.button = Gtk.Button(label="Checking…", sensitive=False)
            self.button.set_size_request(-1, 48)
            self.button.connect("clicked", lambda _: self.request("status" if self.failed else "off" if self.enabled else "on"))
            box.append(self.button)
            hint = Gtk.Label(label="Automatic bypass on other monitors and while an app captures the pointer.", wrap=True)
            hint.add_css_class("dimmed")
            box.append(hint)
            view.set_content(box)
            self.window.set_content(view)
            self.window.set_default_widget(self.button)
            self.window.connect("notify::is-active", lambda window, _: self.request("status") if window.is_active() else None)
            GLib.timeout_add(250, self.poll)
        self.window.present()
        self.request("status")

    def poll(self):
        self.request("status")
        return GLib.SOURCE_CONTINUE

    def request(self, command):
        if self.pending:
            if command != "status":
                self.queued_command = command
                self.status.set_label("Turning on…" if command == "on" else "Turning off…")
                self.button.set_sensitive(False)
            return
        self.pending = True
        if command != "status":
            self.button.set_sensitive(False)
            self.status.set_label("Turning on…" if command == "on" else "Turning off…")

        def worker():
            try:
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(3)
                    client.connect("/run/masterful-gestures/control.sock")
                    client.sendall((json.dumps({"command": command, "rate": "auto"}) + "\n").encode())
                    with client.makefile("rb") as stream:
                        response = json.loads(stream.readline(8192))
                    if "error" in response:
                        raise RuntimeError(response["error"])
                GLib.idle_add(self.result, response, None)
            except (OSError, ValueError, RuntimeError) as error:
                GLib.idle_add(self.result, None, str(error))

        threading.Thread(target=worker, daemon=True).start()

    def result(self, response, error):
        self.pending = False
        if self.queued_command:
            command, self.queued_command = self.queued_command, None
            self.request(command)
            return GLib.SOURCE_REMOVE
        self.failed = error is not None
        self.button.remove_css_class("suggested-action")
        if error:
            self.status.set_label("Mouse service unavailable")
            self.status.set_tooltip_text(error)
            self.button.set_label("Retry")
            self.enabled = False
        else:
            self.enabled = response["mode"] != "off"
            rate = response.get("effective_hz", 0)
            if not self.enabled:
                label = "Off · Original input"
            elif not response.get("context_available", True):
                label = "Paused · Waiting for compositor"
            elif response.get("pointer_captured", False):
                label = "Paused · Pointer captured"
            elif response.get("pointer_monitor_hz", rate) < rate - 1:
                label = "Paused · Other monitor"
            elif not response.get("resampling", True):
                label = "Original input · Mouse already fast enough"
            else:
                label = f"Smoothing · {rate:.0f} Hz"
            self.status.set_label(label)
            self.status.set_tooltip_text(None)
            self.button.set_label("Disable Smoothing" if self.enabled else "Enable Smoothing")
            if not self.enabled:
                self.button.add_css_class("suggested-action")
        self.button.set_sensitive(True)
        return GLib.SOURCE_REMOVE


if __name__ == "__main__":
    Comparison().run()

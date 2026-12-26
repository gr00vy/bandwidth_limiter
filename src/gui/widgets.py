"""GTK4 + Libadwaita custom widgets for BandwidthLimiter.

Includes Rule Editor Dialog and Cairo-based Live Traffic Line Chart.
"""

import math
import collections
import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gtk, Adw, Gdk, GLib, Pango

import json
import os

SETTINGS_PATH = os.path.expanduser("~/.config/bandwidth-limiter/ui_settings.json")

class RuleDialog(Adw.Window):
    last_width = 520
    last_height = 580

    @classmethod
    def _load_saved_size(cls):
        try:
            if os.path.exists(SETTINGS_PATH):
                with open(SETTINGS_PATH, "r") as f:
                    data = json.load(f)
                    cls.last_width = data.get("rule_dialog_width", cls.last_width)
                    cls.last_height = data.get("rule_dialog_height", cls.last_height)
        except Exception:
            pass
        return cls.last_width, cls.last_height

    @classmethod
    def _save_saved_size(cls, w, h):
        cls.last_width = w
        cls.last_height = h
        try:
            data = {}
            if os.path.exists(SETTINGS_PATH):
                with open(SETTINGS_PATH, "r") as f:
                    data = json.load(f)
            data["rule_dialog_width"] = w
            data["rule_dialog_height"] = h
            os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
            with open(SETTINGS_PATH, "w") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    def __init__(self, parent_window, ipc_client, rule_data=None, default_target_type="process", default_target_value=""):
        super().__init__(transient_for=parent_window, modal=True)
        self.set_title("Set Bandwidth Limit & Priority")

        w, h = self._load_saved_size()
        self.set_default_size(w, h)
        self.connect("close-request", self._on_close_request)

        self.ipc_client = ipc_client
        self.rule_data = rule_data or {}
        self.rule_id = self.rule_data.get("id")

        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        toolbar_view.add_top_bar(header)

        # Cancel & Save buttons
        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda x: self.close())
        header.pack_start(cancel_btn)

        save_btn = Gtk.Button(label="Save", css_classes=["suggested-action"])
        save_btn.connect("clicked", self._on_save_clicked)
        header.pack_end(save_btn)

        # Preferences Page
        page = Adw.PreferencesPage()
        toolbar_view.set_content(page)

        # Error banner, hidden until a save attempt fails
        self.error_group = Adw.PreferencesGroup()
        self.error_label = Gtk.Label(xalign=0, use_markup=True)
        self.error_label.set_wrap(True)
        self.error_label.set_visible(False)
        self.error_group.add(self.error_label)
        page.add(self.error_group)

        # Group 1: Target Entity
        group_target = Adw.PreferencesGroup(title="Target Entity")
        page.add(group_target)

        self.type_combo = Adw.ComboRow(title="Entity Type")
        type_model = Gtk.StringList.new(["Process", "User", "Global"])
        self.type_combo.set_model(type_model)
        
        target_type_str = self.rule_data.get("target_type", default_target_type).capitalize()
        for idx, item in enumerate(["Process", "User", "Global"]):
            if item.lower() == target_type_str.lower():
                self.type_combo.set_selected(idx)
                break
        self.type_combo.connect("notify::selected", self._on_type_changed)
        group_target.add(self.type_combo)

        self.target_entry = Adw.EntryRow(title="Target Name / PID / Value")
        self.target_entry.set_text(self.rule_data.get("target_value", default_target_value))
        group_target.add(self.target_entry)
        # Initial sync of target entry state (Global needs no target) — must
        # happen after target_entry exists.
        self._on_type_changed(self.type_combo, None)

        # Group 2: Download Limit
        group_dl = Adw.PreferencesGroup(title="Download Limit")
        page.add(group_dl)

        self.dl_enable_switch = Adw.SwitchRow(title="Enable Download Limit")
        existing_dl = self.rule_data.get("dl_limit", "0")
        rule_is_enabled = self.rule_data.get("enabled", False) if self.rule_data else False
        has_dl = self.rule_data.get("dl_enabled", True) if self.rule_data else False
        self.dl_enable_switch.set_active(has_dl)
        group_dl.add(self.dl_enable_switch)

        self.dl_spin = Adw.SpinRow.new_with_range(0.0, 10000.0, 1.0)
        self.dl_spin.set_title("Download Speed Limit")
        self.dl_spin.set_digits(1)
        self.dl_spin.set_value(self._parse_numeric_rate(existing_dl) if existing_dl else 10.0)
        group_dl.add(self.dl_spin)

        self.dl_unit_combo = Adw.ComboRow(title="Unit")
        unit_model_dl = Gtk.StringList.new(["Mbps (Megabits/s)", "MB/s (Megabytes/s)", "Kbps (Kilobits/s)", "KB/s (Kilobytes/s)"])
        self.dl_unit_combo.set_model(unit_model_dl)
        self.dl_unit_combo.set_selected(self._parse_unit_index(existing_dl))
        group_dl.add(self.dl_unit_combo)

        # Group 3: Upload Limit
        group_ul = Adw.PreferencesGroup(title="Upload Limit")
        page.add(group_ul)

        self.ul_enable_switch = Adw.SwitchRow(title="Enable Upload Limit")
        existing_ul = self.rule_data.get("ul_limit", "0")
        has_ul = self.rule_data.get("ul_enabled", True) if self.rule_data else False
        self.ul_enable_switch.set_active(has_ul)
        group_ul.add(self.ul_enable_switch)

        self.ul_spin = Adw.SpinRow.new_with_range(0.0, 10000.0, 1.0)
        self.ul_spin.set_title("Upload Speed Limit")
        self.ul_spin.set_digits(1)
        self.ul_spin.set_value(self._parse_numeric_rate(existing_ul) if existing_ul else 10.0)
        group_ul.add(self.ul_spin)

        self.ul_unit_combo = Adw.ComboRow(title="Unit")
        unit_model_ul = Gtk.StringList.new(["Mbps (Megabits/s)", "MB/s (Megabytes/s)", "Kbps (Kilobits/s)", "KB/s (Kilobytes/s)"])
        self.ul_unit_combo.set_model(unit_model_ul)
        self.ul_unit_combo.set_selected(self._parse_unit_index(existing_ul))
        group_ul.add(self.ul_unit_combo)

        # Group 4: Priority (QoS)
        group_prio = Adw.PreferencesGroup(title="Bandwidth Priority (QoS)")
        page.add(group_prio)

        self.prio_combo = Adw.ComboRow(title="Priority Level")
        prio_model = Gtk.StringList.new(["High Priority", "Normal Priority", "Low Priority"])
        self.prio_combo.set_model(prio_model)
        prio_str = self.rule_data.get("priority", "Normal").capitalize()
        prio_idx = 0 if prio_str == "High" else (2 if prio_str == "Low" else 1)
        self.prio_combo.set_selected(prio_idx)
        group_prio.add(self.prio_combo)

    def _on_type_changed(self, combo, param):
        """Global rules limit all traffic on the interface; no target needed."""
        is_global = combo.get_selected() == 2
        target_entry = getattr(self, "target_entry", None)
        if target_entry is None:
            return
        target_entry.set_sensitive(not is_global)
        if is_global:
            target_entry.set_text("")
            target_entry.remove_css_class("error")
            target_entry.set_title("Target Name / PID / Value")

    def _show_error(self, message: str):
        self.error_label.set_markup(
            "<span foreground='#f66151'><b>Save failed:</b> "
            f"{GLib.markup_escape_text(str(message))}</span>"
        )
        self.error_label.set_visible(True)

    def _parse_numeric_rate(self, rate_str: str) -> float:
        if not rate_str or rate_str == "0" or rate_str.lower() == "unlimited":
            return 10.0
        try:
            import re
            m = re.match(r"^([\d\.]+)", rate_str.strip())
            return float(m.group(1)) if m else 10.0
        except Exception:
            return 10.0

    def _parse_unit_index(self, rate_str: str) -> int:
        if not rate_str:
            return 0
        s = rate_str.lower()
        if "mb/s" in s or "mbyte" in s:
            return 1
        elif "kbps" in s or "kbit" in s:
            return 2
        elif "kb/s" in s or "kbyte" in s:
            return 3
        return 0  # Mbps default

    def _get_unit_suffix(self, idx: int) -> str:
        units = ["Mbps", "MB/s", "Kbps", "KB/s"]
        return units[idx] if idx < len(units) else "Mbps"

    def _on_save_clicked(self, button):
        t_type = ["process", "user", "global"][self.type_combo.get_selected()]
        t_val = self.target_entry.get_text().strip()

        if t_type != "global" and not t_val:
            self.target_entry.add_css_class("error")
            self.target_entry.set_title("Target Name / PID (REQUIRED)")
            return
            
        self.target_entry.remove_css_class("error")

        dl_en = self.dl_enable_switch.get_active()
        val = self.dl_spin.get_value()
        unit = self._get_unit_suffix(self.dl_unit_combo.get_selected())
        dl_str = f"{val:.1f} {unit}"

        ul_en = self.ul_enable_switch.get_active()
        val = self.ul_spin.get_value()
        unit = self._get_unit_suffix(self.ul_unit_combo.get_selected())
        ul_str = f"{val:.1f} {unit}"

        prio_map = {0: "High", 1: "Normal", 2: "Low"}
        prio_str = prio_map.get(self.prio_combo.get_selected(), "Normal")

        is_rule_active = dl_en or ul_en

        res = self.ipc_client.set_rule(
            rule_id=self.rule_id,
            target_type=t_type,
            target_value=t_val,
            dl_limit=dl_str,
            ul_limit=ul_str,
            dl_enabled=dl_en,
            ul_enabled=ul_en,
            priority=prio_str,
            enabled=is_rule_active
        )

        if res.get("status") != "ok":
            # Keep the dialog open so the user can see and fix the problem.
            self._show_error(res.get("error") or res.get("message") or "unknown error")
            return

        self.close()

    def _on_close_request(self, window):
        w = self.get_width()
        h = self.get_height()
        if w > 200 and h > 200:
            self._save_saved_size(w, h)
        return False

class TrafficGraphWidget(Gtk.DrawingArea):
    def __init__(self, max_history=60):
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_content_height(180)

        self.max_history = max_history
        self.dl_history = collections.deque([0.0]*max_history, maxlen=max_history)
        self.ul_history = collections.deque([0.0]*max_history, maxlen=max_history)

        self.set_draw_func(self._draw_chart)

    def add_sample(self, dl_bps: float, ul_bps: float):
        self.dl_history.append(dl_bps)
        self.ul_history.append(ul_bps)
        self.queue_draw()

    def _draw_chart(self, area, cr, width, height):
        # Background: Dark sleek container
        cr.set_source_rgb(0.12, 0.13, 0.15)
        cr.paint()

        # Margins & Plot Box
        pad_left = 60
        pad_right = 20
        pad_top = 20
        pad_bottom = 30

        plot_w = max(10, width - pad_left - pad_right)
        plot_h = max(10, height - pad_top - pad_bottom)

        # Max scale calculation (bps)
        max_val = max(max(self.dl_history), max(self.ul_history), 1_000_000.0)
        max_val *= 1.15  # 15% headroom

        # Draw Grid Lines
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.08)
        cr.set_line_width(1.0)
        grid_steps = 4
        for i in range(grid_steps + 1):
            y = pad_top + plot_h - (i / grid_steps) * plot_h
            cr.move_to(pad_left, y)
            cr.line_to(pad_left + plot_w, y)
            cr.stroke()

            # Axis Label
            val_bps = (i / grid_steps) * max_val
            if val_bps >= 1_000_000:
                label = f"{val_bps/1_000_000:.1f} Mbps"
            elif val_bps >= 1_000:
                label = f"{val_bps/1_000:.0f} Kbps"
            else:
                label = f"{int(val_bps)} bps"

            cr.set_source_rgba(0.7, 0.7, 0.7, 0.7)
            cr.select_font_face("Monospace", 0, 0)
            cr.set_font_size(10)
            cr.move_to(8, y + 4)
            cr.show_text(label)

        # Plot Download Curve (Blue/Green #3584E4)
        self._plot_series(cr, self.dl_history, max_val, pad_left, pad_top, plot_w, plot_h, (0.2, 0.52, 0.9), (0.2, 0.52, 0.9, 0.2))

        # Plot Upload Curve (Orange/Red #ED333B)
        self._plot_series(cr, self.ul_history, max_val, pad_left, pad_top, plot_w, plot_h, (0.93, 0.2, 0.23), (0.93, 0.2, 0.23, 0.2))

        # Border Box
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.15)
        cr.set_line_width(1.0)
        cr.rectangle(pad_left, pad_top, plot_w, plot_h)
        cr.stroke()

    def _plot_series(self, cr, history, max_val, px, py, pw, ph, color_rgb, fill_rgba):
        n = len(history)
        if n < 2:
            return

        step_x = pw / (n - 1)

        # Construct path
        cr.move_to(px, py + ph - (history[0] / max_val) * ph)
        for i in range(1, n):
            x = px + i * step_x
            y = py + ph - (history[i] / max_val) * ph
            cr.line_to(x, y)

        # Fill Area below line
        cr.save()
        cr.line_to(px + pw, py + ph)
        cr.line_to(px, py + ph)
        cr.close_path()
        cr.set_source_rgba(*fill_rgba)
        cr.fill()
        cr.restore()

        # Stroke Line
        cr.move_to(px, py + ph - (history[0] / max_val) * ph)
        for i in range(1, n):
            x = px + i * step_x
            y = py + ph - (history[i] / max_val) * ph
            cr.line_to(x, y)
        cr.set_source_rgb(*color_rgb)
        cr.set_line_width(2.0)
        cr.stroke()

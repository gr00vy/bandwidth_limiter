"""BandwidthLimiter GTK4 + Libadwaita Desktop Application.

Provides a NetLimiter-style process tree, inline bandwidth limiters,
QoS priority settings, persistent rules management, and real-time traffic charts.
"""

import sys
import os
import logging
import threading
import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gtk, Adw, Gdk, GLib, Gio, Pango

# Ensure project root is in sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.gui.ipc_client import IPCClient
from src.gui.widgets import RuleDialog, TrafficGraphWidget

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("bandwidth_limiter.gui")

import json

SETTINGS_PATH = os.path.expanduser("~/.config/bandwidth-limiter/ui_settings.json")

class BandwidthLimiterWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="BandwidthLimiter")
        
        w, h = self._load_saved_size()
        self.set_default_size(w, h)
        self.connect("close-request", self._on_close_request)

        self.ipc_client = IPCClient()
        self.display_unit = "Mbps"  # 'Mbps' or 'MB/s' or 'KB/s'
        self.search_filter = ""
        self.active_rules = {}
        self.current_snapshot = {}

        self._build_ui()
        
        # Periodic update timer (500ms)
        GLib.timeout_add(500, self._on_update_timer)

    def _load_saved_size(self) -> tuple[int, int]:
        try:
            if os.path.exists(SETTINGS_PATH):
                with open(SETTINGS_PATH, "r") as f:
                    data = json.load(f)
                    return data.get("main_window_width", 950), data.get("main_window_height", 680)
        except Exception:
            pass
        return 950, 680

    def _save_saved_size(self, w: int, h: int):
        try:
            data = {}
            if os.path.exists(SETTINGS_PATH):
                with open(SETTINGS_PATH, "r") as f:
                    data = json.load(f)
            data["main_window_width"] = w
            data["main_window_height"] = h
            os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
            with open(SETTINGS_PATH, "w") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    def _on_close_request(self, window):
        if getattr(self, "_bypass_close", False):
            return False

        w = self.get_width()
        h = self.get_height()
        if w > 200 and h > 200:
            self._save_saved_size(w, h)

        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Exit Bandwidth Limiter",
            body="Do you want to:\n\n• Close application but leave bandwidth limiter daemon running\n• Close application and STOP bandwidth limiter daemon (will stop limiter)",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("leave", "Close GUI (Leave Daemon)")
        dialog.add_response("stop", "Close & Stop Daemon")
        
        dialog.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_appearance("leave", Adw.ResponseAppearance.DEFAULT)
        
        def on_response(dlg, response):
            if response == "leave":
                self._bypass_close = True
                self.close()
            elif response == "stop":
                try:
                    self.ipc_client.stop_daemon()
                except Exception as e:
                    print("Error sending stop_daemon:", e)
                self._bypass_close = True
                self.close()

        dialog.connect("response", on_response)
        dialog.present()
        return True

    def _build_ui(self):
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        # 1. HeaderBar
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        toolbar_view.add_top_bar(header)

        # Search Entry in HeaderBar
        self.search_entry = Gtk.SearchEntry(placeholder_text="Filter processes...")
        self.search_entry.set_hexpand(True)
        self.search_entry.set_max_width_chars(25)
        self.search_entry.connect("search-changed", self._on_search_changed)
        header.set_title_widget(self.search_entry)

        # Display Unit Dropdown (Mbps / MB/s)
        self.unit_combo = Gtk.DropDown.new_from_strings(["Mbps", "MB/s", "KB/s"])
        self.unit_combo.set_selected(0)
        self.unit_combo.connect("notify::selected", self._on_unit_changed)
        header.pack_end(self.unit_combo)

        # Add Rule Button in HeaderBar
        add_rule_btn = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Add New Limit Rule")
        add_rule_btn.connect("clicked", lambda x: self._open_rule_dialog())
        header.pack_start(add_rule_btn)

        # Main Layout Container with ViewStack
        main_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        toolbar_view.set_content(main_vbox)

        # ViewStack & Switcher
        self.stack = Adw.ViewStack()
        self.stack.set_vexpand(True)

        switcher_bar = Adw.ViewSwitcherBar(stack=self.stack)
        switcher_bar.set_reveal(True)
        toolbar_view.add_bottom_bar(switcher_bar)

        # --- TAB 1: Activity / Process Tree ---
        page_activity = self._build_activity_tab()
        self.stack.add_titled(page_activity, "activity", "Processes & Connections")
        self.stack.get_page(page_activity).set_icon_name("utilities-system-monitor-symbolic")

        # --- TAB 2: Rules Manager ---
        page_rules = self._build_rules_tab()
        self.stack.add_titled(page_rules, "rules", "Saved Rules")
        self.stack.get_page(page_rules).set_icon_name("emblem-system-symbolic")

        # --- TAB 3: Traffic Chart ---
        page_chart = self._build_chart_tab()
        self.stack.add_titled(page_chart, "chart", "Live Graph")
        self.stack.get_page(page_chart).set_icon_name("network-transmit-receive-symbolic")

        main_vbox.append(self.stack)

    def _build_activity_tab(self) -> Gtk.Widget:
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        vbox.set_margin_top(12)
        vbox.set_margin_bottom(12)
        vbox.set_margin_start(16)
        vbox.set_margin_end(16)

        # Summary Bar (Global Speed Indicator)
        summary_card = Gtk.Frame()
        summary_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        summary_box.set_margin_top(10)
        summary_box.set_margin_bottom(10)
        summary_box.set_margin_start(16)
        summary_box.set_margin_end(16)

        self.lbl_global_dl = Gtk.Label(label="<b>Download:</b> 0.0 Mbps", use_markup=True)
        self.lbl_global_ul = Gtk.Label(label="<b>Upload:</b> 0.0 Mbps", use_markup=True)
        self.lbl_global_count = Gtk.Label(label="<b>Active Processes:</b> 0", use_markup=True)

        summary_box.append(self.lbl_global_dl)
        summary_box.append(self.lbl_global_ul)
        summary_box.append(self.lbl_global_count)
        summary_card.set_child(summary_box)
        vbox.append(summary_card)

        # Scrolled Tree View Container
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_has_frame(True)

        # ColumnView for NetLimiter Process Tree
        self.tree_store = Gtk.TreeStore(
            str,   # 0: Entity Name & PID
            str,   # 1: DL Rate formatted
            str,   # 2: UL Rate formatted
            str,   # 3: DL Limit
            str,   # 4: UL Limit
            str,   # 5: Priority
            bool,  # 6: Rule Active Toggle
            str    # 7: Rule ID / PID identifier
        )

        self.tree_view = Gtk.TreeView(model=self.tree_store)
        self.tree_view.set_headers_visible(True)

        # Columns
        col_name = Gtk.TreeViewColumn("Process / Connection", Gtk.CellRendererText(), text=0)
        col_name.set_min_width(260)
        col_name.set_resizable(True)
        col_name.set_expand(True)
        self.tree_view.append_column(col_name)

        col_dl = Gtk.TreeViewColumn("DL Rate", Gtk.CellRendererText(), text=1)
        col_dl.set_min_width(110)
        col_dl.set_alignment(0.0)
        self.tree_view.append_column(col_dl)

        col_ul = Gtk.TreeViewColumn("UL Rate", Gtk.CellRendererText(), text=2)
        col_ul.set_min_width(110)
        col_ul.set_alignment(0.0)
        self.tree_view.append_column(col_ul)

        col_dl_lim = Gtk.TreeViewColumn("DL Limit", Gtk.CellRendererText(), text=3)
        col_dl_lim.set_min_width(110)
        col_dl_lim.set_alignment(0.0)
        self.tree_view.append_column(col_dl_lim)

        col_ul_lim = Gtk.TreeViewColumn("UL Limit", Gtk.CellRendererText(), text=4)
        col_ul_lim.set_min_width(110)
        col_ul_lim.set_alignment(0.0)
        self.tree_view.append_column(col_ul_lim)

        col_prio = Gtk.TreeViewColumn("Priority", Gtk.CellRendererText(), text=5)
        col_prio.set_min_width(90)
        col_prio.set_alignment(0.0)
        self.tree_view.append_column(col_prio)

        renderer_toggle = Gtk.CellRendererToggle()
        renderer_toggle.set_property("activatable", True)
        renderer_toggle.connect("toggled", self._on_enabled_toggled)
        col_enabled = Gtk.TreeViewColumn("Enabled", renderer_toggle, active=6)
        col_enabled.set_min_width(80)
        col_enabled.set_alignment(0.5)
        self.tree_view.append_column(col_enabled)

        # Action: Double click process to open Limit Dialog
        self.tree_view.connect("row-activated", self._on_tree_row_activated)

        scrolled.set_child(self.tree_view)
        vbox.append(scrolled)

        return vbox

    def _build_rules_tab(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        
        self.rules_group = Adw.PreferencesGroup(title="Persistent Bandwidth Rules")
        page.add(self.rules_group)

        # Add Rule Row Button
        add_row = Adw.ActionRow(title="Add New Limit Rule", subtitle="Set custom bandwidth caps or QoS priority for any entity")
        add_btn = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER)
        add_btn.connect("clicked", lambda x: self._open_rule_dialog())
        add_row.add_suffix(add_btn)
        self.rules_group.add(add_row)

        self._current_rule_rows = []

        return page

    def _on_enabled_toggled(self, cell, path_str):
        tree_iter = self.tree_store.get_iter_from_string(path_str)
        if not tree_iter:
            return
        
        entity_name = self.tree_store.get_value(tree_iter, 0)
        curr_active = self.tree_store.get_value(tree_iter, 6)
        row_id = self.tree_store.get_value(tree_iter, 7)

        if not entity_name or not row_id:
            return

        if row_id.startswith("proc_"):
            target_type = "process"
            target_name = entity_name.split(" (")[0].strip().lower()
        elif row_id.startswith("user_"):
            target_type = "user"
            target_name = row_id.replace("user_", "", 1).strip().lower()
        else:
            return

        new_enabled = not curr_active

        # Find existing rule for this target if present
        existing_rule = None
        for r in self.active_rules.values():
            if r.get("target_type") == target_type and r.get("target_value", "").strip().lower() == target_name:
                existing_rule = r
                break

        if not existing_rule and new_enabled:
            # Prompt user to configure new rule rather than defaulting to 10 Mbps silently
            self._open_rule_dialog(rule_data=None, default_target_type=target_type, default_target_value=target_name)
            return

        r_id = existing_rule.get("id") if existing_rule else f"rule_{int(time.time()*1000)}"
        dl_lim = existing_rule.get("dl_limit", "10.0 Mbps") if existing_rule else "10.0 Mbps"
        ul_lim = existing_rule.get("ul_limit", "1.0 Mbps") if existing_rule else "1.0 Mbps"
        prio = existing_rule.get("priority", "Normal") if existing_rule else "Normal"
        dl_en = existing_rule.get("dl_enabled", True) if existing_rule else True
        ul_en = existing_rule.get("ul_enabled", True) if existing_rule else True

        self.ipc_client.set_rule(
            rule_id=r_id,
            target_type=target_type,
            target_value=target_name,
            dl_limit=dl_lim,
            ul_limit=ul_lim,
            dl_enabled=dl_en,
            ul_enabled=ul_en,
            priority=prio,
            enabled=new_enabled
        )

        self.tree_store.set_value(tree_iter, 6, new_enabled)

    def _on_rule_switch_toggled(self, rule_data: dict, state: bool) -> bool:
        r_id = rule_data.get("id")
        t_type = rule_data.get("target_type", "process")
        t_val = rule_data.get("target_value", "")
        dl = rule_data.get("dl_limit", "0")
        ul = rule_data.get("ul_limit", "0")
        prio = rule_data.get("priority", "Normal")
        dl_en = rule_data.get("dl_enabled", True)
        ul_en = rule_data.get("ul_enabled", True)

        self.ipc_client.set_rule(
            rule_id=r_id,
            target_type=t_type,
            target_value=t_val,
            dl_limit=dl,
            ul_limit=ul,
            dl_enabled=dl_en,
            ul_enabled=ul_en,
            priority=prio,
            enabled=state
        )
        return False

    def _delete_rule(self, rule_id: str):
        self.ipc_client.delete_rule(rule_id)

    def _update_rules_tab(self, rules: dict):
        try:
            self._real_update_rules_tab(rules)
        except Exception as e:
            with open("/tmp/gui_crash.log", "w") as f:
                import traceback
                f.write(traceback.format_exc())

    def _real_update_rules_tab(self, rules: dict):
        if not hasattr(self, "rules_group"):
            return

        import json
        rules_hash = json.dumps(rules, sort_keys=True)
        if getattr(self, "_last_rendered_rules", None) == rules_hash:
            return
        self._last_rendered_rules = rules_hash

        # Remove previous dynamic rows
        for child in getattr(self, "_current_rule_rows", []):
            self.rules_group.remove(child)
        self._current_rule_rows = []

        if not rules:
            empty_row = Adw.ActionRow(title="No Active Rules Saved", subtitle="Click 'Add New Limit Rule' above or double-click a process in the main grid.")
            self.rules_group.add(empty_row)
            self._current_rule_rows.append(empty_row)
            return

        for r_id, r in list(rules.items()):
            t_type = r.get("target_type", "process").capitalize()
            t_val = r.get("target_value", "Global")
            dl = r.get("dl_limit", "Unlimited")
            ul = r.get("ul_limit", "Unlimited")
            prio = r.get("priority", "Normal")
            enabled = bool(r.get("enabled", True))

            subtitle = f"DL: {dl} | UL: {ul} | Priority: {prio}"
            row = Adw.ActionRow(title=f"{t_type}: {t_val}", subtitle=subtitle)

            # Switch for instant toggling
            switch = Gtk.Switch(valign=Gtk.Align.CENTER)
            switch.set_active(enabled)
            switch.connect("state-set", lambda sw, state, rule_data=r: self._on_rule_switch_toggled(rule_data, state))
            row.add_suffix(switch)

            # Edit button
            edit_btn = Gtk.Button(icon_name="document-edit-symbolic", valign=Gtk.Align.CENTER)
            edit_btn.connect("clicked", lambda b, rule_data=r: self._open_rule_dialog(rule_data))
            row.add_suffix(edit_btn)

            # Delete button
            del_btn = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER)
            del_btn.connect("clicked", lambda b, rule_id=r_id: self._delete_rule(rule_id))
            row.add_suffix(del_btn)

            self.rules_group.add(row)
            self._current_rule_rows.append(row)

    def _build_chart_tab(self) -> Gtk.Widget:
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        vbox.set_margin_top(16)
        vbox.set_margin_bottom(16)
        vbox.set_margin_start(16)
        vbox.set_margin_end(16)

        lbl = Gtk.Label(label="<b>Real-time System Bandwidth Throughput</b>", use_markup=True)
        vbox.append(lbl)

        self.chart_widget = TrafficGraphWidget()
        vbox.append(self.chart_widget)

        return vbox

    def _format_speed(self, bps: float) -> str:
        if self.display_unit == "MB/s":
            mbytes = bps / 8_000_000
            return f"{mbytes:.2f} MB/s" if mbytes >= 0.01 else "0.00 MB/s"
        elif self.display_unit == "KB/s":
            kbytes = bps / 8_000
            return f"{kbytes:.1f} KB/s" if kbytes >= 0.1 else "0.0 KB/s"
        else:  # Mbps default
            mbit = bps / 1_000_000
            return f"{mbit:.2f} Mbps" if mbit >= 0.01 else "0.00 Mbps"

    def _on_search_changed(self, entry):
        self.search_filter = entry.get_text().strip().lower()

    def _on_unit_changed(self, combo, param):
        idx = combo.get_selected()
        units = ["Mbps", "MB/s", "KB/s"]
        self.display_unit = units[idx] if idx < len(units) else "Mbps"

    def _on_tree_row_activated(self, treeview, path, column):
        model = treeview.get_model()
        iter_ = model.get_iter(path)
        entity_name = model.get_value(iter_, 0)
        rule_identifier = model.get_value(iter_, 7)

        # Parse process or connection details for dialog
        if not rule_identifier:
            return

        if rule_identifier.startswith("proc_"):
            t_type = "process"
            t_val = entity_name.split(" (")[0].strip()
        elif rule_identifier.startswith("user_"):
            t_type = "user"
            t_val = rule_identifier.replace("user_", "", 1).strip()
        else:
            return

        # Find if a rule ALREADY EXISTS in self.active_rules for this process
        existing_rule = None
        p_name_simple = t_val.lower()
        for r in self.active_rules.values():
            r_val = r.get("target_value", "").lower().strip()
            r_type = r.get("target_type", "").lower()
            if r_type == t_type and (r_val == p_name_simple or p_name_simple in r_val or r_val in p_name_simple):
                existing_rule = r
                break

        self._open_rule_dialog(rule_data=existing_rule, default_target_type=t_type, default_target_value=t_val)

    def _open_rule_dialog(self, rule_data=None, default_target_type="process", default_target_value=""):
        dialog = RuleDialog(
            parent_window=self,
            ipc_client=self.ipc_client,
            rule_data=rule_data,
            default_target_type=default_target_type,
            default_target_value=default_target_value
        )
        dialog.present()

    def _on_update_timer(self) -> bool:
        """Poll daemon IPC asynchronously for live bandwidth snapshot without blocking GTK UI thread."""
        if not getattr(self, "_fetching_snapshot", False):
            self._fetching_snapshot = True
            threading.Thread(target=self._async_fetch_snapshot, daemon=True).start()
        return True  # Repeat timer

    def _async_fetch_snapshot(self):
        try:
            res = self.ipc_client.get_snapshot()
            GLib.idle_add(self._apply_snapshot_update, res)
        except Exception as e:
            logger.warning(f"Async fetch snapshot error: {e}")
            GLib.idle_add(self._clear_fetching_flag)

    def _clear_fetching_flag(self):
        self._fetching_snapshot = False
        return False

    def _apply_snapshot_update(self, res: dict):
        self._fetching_snapshot = False
        if not res or res.get("status") != "ok":
            if res and res.get("message"):
                logger.warning(f"Snapshot poll failed: {res.get('message')}")
            return False

        snapshot = res.get("snapshot", {})
        rules = res.get("rules", {})
        self.active_rules = rules
        self.current_snapshot = snapshot

        # 1. Update Global Header Bar Stats
        g_stats = snapshot.get("global", {})
        dl_bps = g_stats.get("dl_rate_bps", 0.0)
        ul_bps = g_stats.get("ul_rate_bps", 0.0)

        self.lbl_global_dl.set_markup(f"<b>Download:</b> <span foreground='#3584E4'>{self._format_speed(dl_bps)}</span>")
        self.lbl_global_ul.set_markup(f"<b>Upload:</b> <span foreground='#ED333B'>{self._format_speed(ul_bps)}</span>")
        
        processes = snapshot.get("processes", [])
        self.lbl_global_count.set_markup(f"<b>Active Processes:</b> {len(processes)}")

        # 2. Update Traffic Chart
        self.chart_widget.add_sample(dl_bps, ul_bps)

        # 3. Update Process Tree
        self._update_process_tree(processes)

        # 4. Update Rules Tab
        self._update_rules_tab(rules)

        return False

    def _update_process_tree(self, processes: list):
        self.tree_store.clear()

        for proc in processes:
            p_name = proc["name"]
            p_name_lower = p_name.lower()
            p_pid = str(proc["pid"])

            # Search filter check
            if self.search_filter and self.search_filter not in p_name_lower and self.search_filter not in p_pid:
                continue

            # Find matching active rule for process (process name first, then PID fallback)
            proc_rule = None
            p_simple = p_name_lower.split(" ")[0].strip()

            for r in self.active_rules.values():
                if r.get("target_type") == "process":
                    r_val = r.get("target_value", "").lower().strip()
                    if r_val and (r_val == p_simple or r_val in p_simple or p_simple in r_val):
                        proc_rule = r
                        break

            if not proc_rule:
                for r in self.active_rules.values():
                    if r.get("target_type") == "process":
                        r_val = r.get("target_value", "").lower().strip()
                        if r_val == p_pid:
                            proc_rule = r
                            break

            raw_enabled = proc_rule.get("enabled", False) if proc_rule else False
            if isinstance(raw_enabled, str):
                rule_enabled = raw_enabled.lower() in ("true", "1", "yes")
            else:
                rule_enabled = bool(raw_enabled)

            raw_dl = proc_rule.get("dl_limit", "Unlimited") if proc_rule else "Unlimited"
            raw_ul = proc_rule.get("ul_limit", "Unlimited") if proc_rule else "Unlimited"
            dl_en = proc_rule.get("dl_enabled", True) if proc_rule else True
            ul_en = proc_rule.get("ul_enabled", True) if proc_rule else True

            if not dl_en or not raw_dl or raw_dl in ("0", "0.0 Mbps", "0 Mbps", "0.0 MB/s", "0.0 Kbps", "0.0 KB/s"):
                dl_lim = "Unlimited"
            else:
                dl_lim = raw_dl

            if not ul_en or not raw_ul or raw_ul in ("0", "0.0 Mbps", "0 Mbps", "0.0 MB/s", "0.0 Kbps", "0.0 KB/s"):
                ul_lim = "Unlimited"
            else:
                ul_lim = raw_ul

            prio = proc_rule.get("priority", "Normal") if proc_rule else "Normal"

            # Top-level Application Row
            p_title = f"{p_name} (PID {p_pid})" if "PID" not in p_name else p_name
            p_iter = self.tree_store.append(None, [
                p_title,
                self._format_speed(proc["dl_rate_bps"]),
                self._format_speed(proc["ul_rate_bps"]),
                dl_lim,
                ul_lim,
                prio,
                rule_enabled,
                f"proc_{p_pid}"
            ])

            # Sub-item 1: User metadata row
            self.tree_store.append(p_iter, [
                f"  └─ User: {proc['user']}", "-", "-", "-", "-", "-", False, f"user_{proc['user']}"
            ])

            # Sub-item 2: Active Connection rows
            for conn in proc.get("connections", []):
                c_title = f"  └─ {conn['type'].upper()} {conn['local_address']} -> {conn['remote_address'] or 'LISTEN'}"
                self.tree_store.append(p_iter, [
                    c_title, "-", "-", "-", "-", "-", False, f"conn_{conn['local_address']}"
                ])

        self.tree_view.expand_all()


class BandwidthLimiterApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id="org.bandwidthlimiter.app",
            flags=Gio.ApplicationFlags.FLAGS_NONE
        )

    def do_activate(self):
        settings = Gtk.Settings.get_default()
        if settings:
            settings.set_property("gtk-decoration-layout", "menu:minimize,maximize,close")

        win = self.props.active_window
        if not win:
            win = BandwidthLimiterWindow(self)
        win.present()

def main():
    app = BandwidthLimiterApp()
    return app.run(sys.argv)

if __name__ == "__main__":
    sys.exit(main())

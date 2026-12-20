"""AWS profile / region / instance selection, used by both tabs.

AwsDirectory loads the profile list and per-(profile, region) instance lists in the
background and shares them, so a list loaded in one tab is ready in the other.
"""

from __future__ import annotations

import logging
import re
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

from . import paths
from .config import AWS_REGIONS, is_valid_region, region_code, region_label
from .connect import run_aws
from .instances import InstanceInfo, InstanceListError, list_instances, state_colour

log = logging.getLogger("sssh")

INSTANCE_ID_IN_TEXT = re.compile(r"\b(i-[0-9a-f]{8}(?:[0-9a-f]{9})?|mi-[0-9a-f]{17})\b")
INSTANCE_LIST_MAX_AGE = 300  # seconds before choosing a profile/region again reloads its list

Key = tuple[str, str]  # (profile, region)


class AwsDirectory:
    """AWS profiles and instance lists, loaded in the background, shared by all pickers.

    `ui` must offer call_in_ui(func) and run_in_thread(func)."""

    def __init__(self, ui):
        self.ui = ui
        self.profiles: list[str] = []
        self.cache: dict[Key, tuple[list[InstanceInfo], str, float]] = {}
        self.loading: set[Key] = set()
        self.pickers: list[InstancePicker] = []

    def refresh_profiles(self) -> None:
        def work():
            aws = paths.find_aws()
            if not aws:
                log.warning("AWS CLI not found, so the profile list is empty.")
                return
            try:
                result = run_aws(aws, ["configure", "list-profiles"], timeout=30)
            except Exception as exc:  # noqa: BLE001 - report anything to the log
                log.warning("Could not list AWS profiles: %s", exc)
                return
            profiles = sorted({p.strip() for p in result.stdout.splitlines() if p.strip()}, key=str.lower)
            log.debug("Found %d AWS profiles.", len(profiles))

            def done():
                self.profiles = profiles
                for picker in self.pickers:
                    picker.profiles_changed()

            self.ui.call_in_ui(done)

        self.ui.run_in_thread(work)

    def region_of(self, profile: str, callback) -> None:
        """Look up the profile's configured region; callback(region or "") runs in the UI thread."""
        aws = paths.find_aws()
        if not aws:
            callback("")
            return

        def work():
            region = ""
            try:
                result = run_aws(aws, ["configure", "get", "region", "--profile", profile], timeout=30)
                region = result.stdout.strip()
            except Exception:  # noqa: BLE001 - no region then
                pass
            self.ui.call_in_ui(lambda: callback(region))

        self.ui.run_in_thread(work)

    def is_fresh(self, key: Key) -> bool:
        cached = self.cache.get(key)
        return bool(cached) and time.monotonic() - cached[2] <= INSTANCE_LIST_MAX_AGE

    def load(self, key: Key) -> None:
        if key in self.loading:
            return  # already loading this list
        aws = paths.find_aws()
        if not aws:
            for picker in self.pickers:
                picker.list_failed(key, "AWS CLI not found, so instances cannot be listed. Type an instance ID.")
            return
        profile, region = key
        self.loading.add(key)
        log.info("Loading instances for %s / %s...", profile, region)
        for picker in self.pickers:
            picker.list_loading(key)

        def work():
            error, found, source = None, [], ""
            try:
                found, source = list_instances(aws, profile, region)
            except InstanceListError as exc:
                error = exc
            except Exception as exc:  # noqa: BLE001 - e.g. timeout; report, don't crash
                error = InstanceListError(str(exc))

            def done():
                self.loading.discard(key)
                if error:
                    log.warning("Could not list instances for %s / %s: %s", profile, region, error)
                    if error.hint:
                        log.info("Hint: %s", error.hint, extra={"tag": "hint"})
                    for picker in self.pickers:
                        picker.list_failed(key, "Could not list instances (see the log). You can still type an ID.")
                    return
                self.cache[key] = (found, source, time.monotonic())
                log.info("Found %d instances for %s / %s (from %s).", len(found), profile, region, source)
                for picker in self.pickers:
                    picker.list_loaded(key)

            self.ui.call_in_ui(done)

        self.ui.run_in_thread(work)


class InstancePicker:
    """Four grid rows in `frame`, from `first_row`: profile, region, instance, info line."""

    def __init__(self, directory: AwsDirectory, root: tk.Misc, frame: ttk.Frame, first_row: int, add_row):
        self.directory = directory
        self.root = root
        directory.pickers.append(self)
        self.instances: dict[str, InstanceInfo] = {}
        self._choices: list[str] = []
        self._label_colours: dict[str, str] = {}  # dropdown line -> colour for its state
        self._status: str | None = None
        self._scope_check_after: str | None = None
        self._region_lookup_for: str | None = None  # profile whose region is being looked up
        self._open_when_loaded: Key | None = None

        self.var_profile, self.var_region = tk.StringVar(), tk.StringVar()
        self.var_instance, self.var_info = tk.StringVar(), tk.StringVar()

        # Profile: pick only (no typing), like Region.
        self.cb_profile = ttk.Combobox(frame, textvariable=self.var_profile, state="readonly", width=34)
        self.cb_profile.bind("<<ComboboxSelected>>", self._on_profile_selected)
        add_row(frame, first_row, "AWS profile", self.cb_profile,
                ttk.Button(frame, text="Refresh", width=8, command=directory.refresh_profiles))
        # Region: pick only (no typing); entries read "eu-west-1  —  Europe (Ireland)".
        self.cb_region = ttk.Combobox(frame, textvariable=self.var_region, state="readonly", height=20,
                                      values=[region_label(code) for code in AWS_REGIONS])
        add_row(frame, first_row + 1, "Region", self.cb_region)
        # Instance: pick from the list for this profile + region, or type an ID or exact name.
        # own style per picker, so its open list can be widened to fit (see _fit_list_width)
        self._list_style = f"Instances{len(directory.pickers)}.TCombobox"
        self.cb_instance = ttk.Combobox(frame, textvariable=self.var_instance, postcommand=self._on_dropdown,
                                        style=self._list_style, height=20)  # lines shown before scrolling
        self.cb_instance.bind("<<ComboboxSelected>>", self._on_instance_selected)
        add_row(frame, first_row + 2, "Instance ID", self.cb_instance,
                ttk.Button(frame, text="Refresh", width=8, command=self.refresh))
        ttk.Label(frame, textvariable=self.var_info, foreground="gray").grid(
            row=first_row + 3, column=1, columnspan=2, sticky="w")

        self.var_profile.trace_add("write", lambda *_: self._schedule_scope_check())
        self.var_region.trace_add("write", lambda *_: self._schedule_scope_check())
        self.var_instance.trace_add("write", lambda *_: self._update_info())

    # ---------------------------------------------------------------- public
    def scope(self) -> Key:
        """(profile, region code). The Region field may show "code — name"; only the code is used."""
        return self.var_profile.get().strip(), region_code(self.var_region.get())

    def set(self, profile: str, region: str, instance_id: str) -> None:
        self.var_profile.set(profile)
        self._show_region(region)
        self.var_instance.set(instance_id)

    def _show_region(self, region: str) -> None:
        """Select a region. One missing from the list (a new region in a profile or saved
        session) is added to it, so it can be picked again."""
        region = region.strip()
        label = region_label(region) if region else ""
        values = list(self.cb_region.cget("values"))
        if label and label not in values:
            self.cb_region.configure(values=values + [label])
        self.var_region.set(label)

    def instance_id(self) -> str:
        """The instance ID for what is in the field: an ID, a whole list entry ("name — id
        [state]", briefly there after picking one) or the exact name of a listed instance."""
        text = self.var_instance.get().strip()
        if not text:
            return ""
        match = INSTANCE_ID_IN_TEXT.search(text)
        if match:
            return match.group(1)
        named = [i.instance_id for i in self.instances.values() if i.name.lower() == text.lower()]
        return named[0] if len(named) == 1 else text

    def instance_name(self) -> str:
        info = self.instances.get(self.instance_id())
        return info.name if info else ""

    def refresh(self) -> None:
        """Refresh button: load the list for this profile + region again."""
        profile, region = self.scope()
        if not profile or not region:
            self._set_instances([], "Choose an AWS profile and region first, or type an instance ID.")
            return
        self.directory.load((profile, region))

    # ---------------------------------------------------------------- directory callbacks
    def profiles_changed(self) -> None:
        self.cb_profile.configure(values=self.directory.profiles)
        self._schedule_scope_check()  # a restored profile can now start a load

    def list_loading(self, key: Key) -> None:
        if key == self.scope():
            self._set_instances([], f"Loading instances for {key[0]} / {key[1]}...")

    def list_failed(self, key: Key, message: str) -> None:
        if key == self.scope():
            self._open_when_loaded = None
            self._set_instances([], message)

    def list_loaded(self, key: Key) -> None:
        if key != self.scope():
            return
        found = self.directory.cache[key][0]
        self._set_instances(found, None)
        if self._open_when_loaded == key and found:
            self._filter_list()
            self._open_list()
        self._open_when_loaded = None

    # ---------------------------------------------------------------- internals
    def _on_profile_selected(self, _event=None) -> None:
        """Fill in the profile's own region. Instance loading waits for this."""
        profile = self.var_profile.get().strip()
        if not profile:
            return
        self._region_lookup_for = profile

        def done(region: str) -> None:
            if self._region_lookup_for != profile:
                return  # another profile was picked meanwhile
            self._region_lookup_for = None
            if region:
                log.info("Profile '%s' uses region %s.", profile, region_label(region))
                self._show_region(region)
            self._schedule_scope_check()

        self.directory.region_of(profile, done)

    def _schedule_scope_check(self) -> None:
        """Profile or region changed. Check shortly after: picking from a dropdown changes the
        value before the selection event runs, and typing changes it on every key."""
        if self._scope_check_after:
            self.root.after_cancel(self._scope_check_after)
        self._scope_check_after = self.root.after(300, self._on_scope_changed)

    def _on_scope_changed(self) -> None:
        """Show the list for this profile + region, and load it in the background once both are
        complete, so it is usually ready before the user opens it."""
        self._scope_check_after = None
        profile, region = key = self.scope()
        if not profile or not region:
            self._set_instances([], "Choose an AWS profile and region to list instances, or type an instance ID.")
            return
        cached = self.directory.cache.get(key)
        if cached:
            self._set_instances(cached[0], None)
        elif key in self.directory.loading:
            self._set_instances([], f"Loading instances for {profile} / {region}...")
        else:
            self._set_instances([], "Open the list or click Refresh to load instances, or type an instance ID.")

        if (profile in self.directory.profiles and is_valid_region(region)
                and self._region_lookup_for is None  # wait for the profile's own region first
                and not self.directory.is_fresh(key)):
            self.directory.load(key)

    def _on_dropdown(self) -> None:
        """Runs just before the list opens: load it the first time, otherwise filter it."""
        key = self.scope()
        if key in self.directory.cache:
            self._filter_list()
        else:
            self._open_when_loaded = key
            self.refresh()
        self._fit_list_width()
        # Tk fills the list right after this hook returns; colour it once that is done
        self.root.after_idle(self._colour_list)

    def _fit_list_width(self) -> None:
        """Make the open list wide enough for its longest entry (by default it is only as wide
        as the field, which cuts off long names)."""
        values = self.cb_instance.cget("values") or ()
        if isinstance(values, str):
            values = self.root.tk.splitlist(values)
        font = tkfont.nametofont("TkTextFont")
        needed = max((font.measure(str(v)) for v in values), default=0) + 40  # + scrollbar, padding
        extra = max(0, min(needed, self.root.winfo_screenwidth() // 2) - self.cb_instance.winfo_width())
        ttk.Style().configure(self._list_style, postoffset=(0, 0, extra, 0))

    def _open_list(self) -> None:
        """Show the list again now that it has entries (it opened empty while loading)."""
        widget = str(self.cb_instance)
        try:
            self.root.tk.call("ttk::combobox::Unpost", widget)
            self.root.tk.call("ttk::combobox::Post", widget)
        except tk.TclError:
            return  # not essential: the next click shows the list
        self.root.after_idle(self._colour_list)

    def _colour_list(self) -> None:
        """Colour each line of the open list by instance state (green running, red stopped...)."""
        try:
            popdown = self.root.tk.call("ttk::combobox::PopdownWindow", str(self.cb_instance))
            listbox = f"{popdown}.f.l"
            for index in range(int(self.root.tk.call(listbox, "size"))):
                label = str(self.root.tk.call(listbox, "get", index))
                colour = self._label_colours.get(label)
                if colour:
                    self.root.tk.call(listbox, "itemconfigure", index, "-foreground", colour)
        except tk.TclError:
            pass  # colours are a nicety; the list works without them

    def _set_instances(self, instances: list[InstanceInfo], status: str | None) -> None:
        self.instances = {i.instance_id: i for i in instances}
        self._choices = [i.label() for i in instances]
        self._label_colours = {i.label(): state_colour(i.state) for i in instances}
        self.cb_instance.configure(values=self._choices)
        self._status = status
        self._update_info()

    def _update_info(self) -> None:
        info = self.instances.get(self.instance_id())
        if info:
            text = info.describe()
        elif self._status:
            text = self._status
        elif self.instances:
            text = f"{len(self.instances)} instances: pick one from the list, or type to filter."
        else:
            text = "No instances found in this region. You can still type an instance ID."
        self.var_info.set(text)

    def _filter_list(self) -> None:
        """Before the list opens: show only entries matching what was typed (ID or name)."""
        text = self.var_instance.get().strip().lower()
        values = self._choices
        if text and self.instance_id() not in self.instances:
            values = [c for c in self._choices if text in c.lower()] or self._choices
        self.cb_instance.configure(values=values)

    def _on_instance_selected(self, _event=None) -> None:
        self.var_instance.set(self.instance_id())
        self.cb_instance.icursor("end")

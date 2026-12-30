"""GPUHive desktop window.

Double-clicking the app opens this. Two tabs:

* My GPU         -- the GPU is detected automatically; one click on "Rent out
                    this GPU" joins (no email, no approval) and lists it in the
                    Available section. The app then runs renters' tasks in the
                    Docker sandbox until you click "Stop renting".
* Available GPUs -- everyone renting right now. Pick one, type a command, Run,
                    and watch the output come back.
"""
import os
import platform
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from pathlib import Path

from gridgpu.registration.client import DeviceClient
from gridgpu.registration.renter import DEFAULT_IMAGE, RenterClient

# Bake your deployed registration_api URL in here (or set GRIDGPU_API_URL) so
# people never have to type it, e.g.
# "https://europe-west1-yourproject.cloudfunctions.net/registration_api"
DEFAULT_API_URL = ""

# Kept modest so a handful of users stays inside Firebase's free read quota.
JOB_POLL_MS = 5000
LIST_REFRESH_MS = 30000


def _gpu_line(gpu):
    total = gpu.get("vramTotalMiB")
    memory = f"{total / 1024:.0f} GB" if total else "VRAM unknown"
    return f"{gpu.get('name')} ({memory})"


def _hardware_summary(hardware):
    lines = [f"{hardware['os']}  |  {hardware['cpu']}  |  {hardware['ramTotalMiB']} MiB RAM"]
    lines += [_gpu_line(gpu) for gpu in hardware["gpus"]]
    if not hardware["gpus"]:
        lines.append("No GPU detected -- this machine has nothing to rent out.")
    return "\n".join(lines)


class HiveWindow:
    def __init__(self, state_dir=None):
        self.state_dir = Path(state_dir) if state_dir else Path.home() / ".gridgpu"
        self.device = None          # DeviceClient once hardware is detected
        self.hardware = None
        self.renter = None          # RenterClient, created on first use
        self.worker = None          # background heartbeat/job thread
        self.stop = threading.Event()
        self.devices = {}           # treeview item -> device row
        self.watching = None        # jobId whose output we're polling
        self._results = queue.Queue()

        self.root = tk.Tk()
        self.root.title("GPUHive")
        self.root.geometry("680x620")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        saved = DeviceClient(self.state_dir, None).state.get("apiUrl", "")
        self.url = tk.StringVar(value=os.getenv("GRIDGPU_API_URL") or DEFAULT_API_URL or saved)
        self.name = tk.StringVar(value=platform.node() or "My PC")

        self._build()
        self._detect_hardware()
        self.root.after(100, self._drain_results)

    # ---------- layout ----------
    def _build(self):
        top = ttk.Frame(self.root, padding=(12, 10, 12, 0))
        top.pack(fill="x")
        ttk.Label(top, text="GPUHive", font=("", 16, "bold")).pack(side="left")
        server = ttk.Frame(top)
        server.pack(side="right")
        ttk.Label(server, text="Server:").pack(side="left")
        ttk.Entry(server, textvariable=self.url, width=46).pack(side="left", padx=4)

        tabs = self.tabs = ttk.Notebook(self.root)
        tabs.pack(fill="both", expand=True, padx=12, pady=10)
        self._build_my_gpu(tabs)
        self._build_available(tabs)
        tabs.bind("<<NotebookTabChanged>>",
                  lambda e: self._refresh_list() if tabs.index("current") == 1 else None)

    def _build_my_gpu(self, tabs):
        tab = ttk.Frame(tabs, padding=14)
        tabs.add(tab, text="  My GPU  ")

        box = ttk.LabelFrame(tab, text="Detected hardware", padding=10)
        box.pack(fill="x")
        self.hw_label = ttk.Label(box, text="Detecting...", justify="left", wraplength=600)
        self.hw_label.pack(anchor="w")

        row = ttk.Frame(tab)
        row.pack(fill="x", pady=(12, 4))
        ttk.Label(row, text="Name shown to renters:").pack(side="left")
        ttk.Entry(row, textvariable=self.name, width=30).pack(side="left", padx=6)

        self.rent_btn = ttk.Button(tab, text="Rent out this GPU", command=self._on_rent,
                                   state="disabled")
        self.rent_btn.pack(pady=10, ipadx=20, ipady=6)

        self.rent_status = ttk.Label(tab, text="", wraplength=600, foreground="#555")
        self.rent_status.pack(anchor="w")

        ttk.Label(tab, text="Activity").pack(anchor="w", pady=(12, 2))
        self.activity = tk.Text(tab, height=12, state="disabled", wrap="word")
        self.activity.pack(fill="both", expand=True)

    def _build_available(self, tabs):
        tab = ttk.Frame(tabs, padding=14)
        tabs.add(tab, text="  Available GPUs  ")

        bar = ttk.Frame(tab)
        bar.pack(fill="x")
        ttk.Label(bar, text="GPUs available for rent right now").pack(side="left")
        ttk.Button(bar, text="Refresh", command=self._refresh_list).pack(side="right")

        columns = ("name", "gpu", "location", "state")
        self.table = ttk.Treeview(tab, columns=columns, show="headings", height=7,
                                  selectmode="browse")
        for col, title, width in (("name", "Owner / PC", 150), ("gpu", "GPU", 250),
                                  ("location", "Location", 80), ("state", "Status", 100)):
            self.table.heading(col, text=title)
            self.table.column(col, width=width, anchor="w")
        self.table.pack(fill="x", pady=6)
        self.list_status = ttk.Label(tab, text="", foreground="#555")
        self.list_status.pack(anchor="w")

        form = ttk.LabelFrame(tab, text="Run a task on the selected GPU", padding=10)
        form.pack(fill="x", pady=8)
        self.image = tk.StringVar(value=DEFAULT_IMAGE)
        self.command = tk.StringVar(value="nvidia-smi")
        ttk.Label(form, text="Docker image").grid(row=0, column=0, sticky="w")
        ttk.Entry(form, textvariable=self.image, width=56).grid(row=0, column=1, sticky="we", padx=6)
        ttk.Label(form, text="Command").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(form, textvariable=self.command, width=56).grid(row=1, column=1, sticky="we", padx=6)
        self.run_btn = ttk.Button(form, text="Run", command=self._on_run)
        self.run_btn.grid(row=0, column=2, rowspan=2, padx=4, ipady=8)
        form.columnconfigure(1, weight=1)

        self.job_status = ttk.Label(tab, text="", foreground="#06c")
        self.job_status.pack(anchor="w")
        self.output = tk.Text(tab, height=10, state="disabled", wrap="none",
                              font=("Courier", 11))
        self.output.pack(fill="both", expand=True, pady=(4, 0))

    # ---------- background helpers ----------
    def _run_async(self, fn, on_done):
        def worker():
            try:
                self._results.put((on_done, fn(), None))
            except Exception as error:  # surfaced on the UI thread
                self._results.put((on_done, None, error))
        threading.Thread(target=worker, daemon=True).start()

    def _drain_results(self):
        try:
            while True:
                on_done, value, error = self._results.get_nowait()
                on_done(value, error)
        except queue.Empty:
            pass
        self.root.after(100, self._drain_results)

    def _log(self, text):
        self.activity.config(state="normal")
        self.activity.insert("end", text + "\n")
        self.activity.see("end")
        self.activity.config(state="disabled")

    def _set_text(self, widget, text):
        widget.config(state="normal")
        widget.delete("1.0", "end")
        widget.insert("end", text)
        widget.config(state="disabled")

    def _server_url(self):
        url = self.url.get().strip()
        if not url:
            messagebox.showwarning("Server needed", "Enter the GPUHive server URL at the top.")
        return url

    # ---------- My GPU ----------
    def _detect_hardware(self):
        def build():
            client = DeviceClient(self.state_dir, None)
            return client, client.inspect()

        def done(value, error):
            if error:
                self.hw_label.config(text=f"Hardware detection failed: {error}")
                return
            self.device, self.hardware = value
            self.hw_label.config(text=_hardware_summary(self.hardware))
            if self.hardware["gpus"]:
                self.rent_btn.config(state="normal")
            if self.device.state.get("available") and self.device.state.get("credential"):
                self.rent_status.config(text="This GPU was being rented last time. "
                                             "Click Rent to list it again.")

        self._run_async(build, done)

    def _renting(self):
        return self.worker is not None and self.worker.is_alive() and not self.stop.is_set()

    def _on_rent(self):
        if self._renting():
            return self._on_stop()
        url = self._server_url()
        if not url:
            return
        name = self.name.get().strip() or "My PC"
        self.rent_btn.config(state="disabled")
        self.rent_status.config(text="Listing this GPU...", foreground="#06c")

        def rent():
            client = DeviceClient(self.state_dir, url, allow_local_http=True)
            client.rent(name)
            return client

        def done(client, error):
            self.rent_btn.config(state="normal")
            if error:
                self.rent_status.config(text=f"Could not start renting: {error}", foreground="#c00")
                return
            self.device = client
            self.rent_btn.config(text="Stop renting")
            self.rent_status.config(
                text="Renting! This GPU is in the Available list. Keep this window open; "
                     "renters' tasks run here in a locked-down Docker sandbox.",
                foreground="#060")
            self._log("Listed as available.")
            self._start_worker()

        self._run_async(rent, done)

    def _start_worker(self):
        self.stop = threading.Event()
        stop, client = self.stop, self.device

        def on_event(kind, data):
            if kind == "job_started":
                message = f"Running task {data['jobId'][:8]}: {' '.join(data['command'])}"
            elif kind == "job_finished":
                message = f"Finished task {data['jobId'][:8]} (exit code {data['exitCode']})"
            else:
                message = f"Problem: {data}"
            self._results.put((lambda v, e, m=message: self._log(m), None, None))

        def loop():
            try:
                client.run(stop=stop, on_event=on_event)
            except Exception as error:
                if not stop.is_set():
                    self._results.put((self._worker_died, None, error))

        self.worker = threading.Thread(target=loop, daemon=True)
        self.worker.start()

    def _worker_died(self, _value, error):
        self.rent_btn.config(text="Rent out this GPU")
        self.rent_status.config(text=f"Renting stopped: {error}", foreground="#c00")
        self._log(f"Stopped: {error}")

    def _on_stop(self):
        self.stop.set()
        self.rent_btn.config(state="disabled")
        client = self.device

        def done(_value, error):
            self.rent_btn.config(state="normal", text="Rent out this GPU")
            if error:
                self.rent_status.config(text=f"Stopped locally, but the server did not confirm: {error}",
                                        foreground="#c00")
            else:
                self.rent_status.config(text="Not renting. This GPU is hidden from the list.",
                                        foreground="#555")
            self._log("Stopped renting.")

        self._run_async(lambda: client.set_available(False), done)

    def _on_close(self):
        if self._renting():
            self.stop.set()
            try:
                self.device.set_available(False)  # drop off the list right away
            except Exception:
                pass  # the list drops it within a minute anyway
        self.root.destroy()

    # ---------- Available GPUs ----------
    def _get_renter(self):
        url = self._server_url()
        if not url:
            return None
        if self.renter is None or self.renter.api_url != url.rstrip("/"):
            self.renter = RenterClient(self.state_dir, url, allow_local_http=True)
        return self.renter

    def _refresh_list(self, scheduled=False):
        renter = self._get_renter() if not scheduled or self.url.get().strip() else None
        if renter is None:
            return
        name = self.name.get().strip() or "Renter"
        self.list_status.config(text="Loading...")

        def load():
            renter.ensure_account(name)
            return renter.available_devices()

        def done(devices, error):
            if error:
                self.list_status.config(text=f"Could not load the list: {error}")
                return
            selected = self._selected_device_id()
            self.table.delete(*self.table.get_children())
            self.devices = {}
            mine = self.device.state.get("deviceId") if self.device else None
            for row in devices:
                gpus = ", ".join(_gpu_line(g) for g in row["gpus"]) or "unknown GPU"
                state = "busy" if row["busy"] else "idle"
                if row["queuedJobs"]:
                    state += f", {row['queuedJobs']} queued"
                label = row["name"] + ("  (you)" if row["deviceId"] == mine else "")
                item = self.table.insert("", "end", values=(label, gpus, row["location"], state))
                self.devices[item] = row
                if row["deviceId"] == selected:
                    self.table.selection_set(item)
            if not devices:
                self.list_status.config(text="No GPUs are available right now.")
            else:
                self.list_status.config(text=f"{len(devices)} GPU(s) available.")

        self._run_async(load, done)

    def _schedule_list_refresh(self):
        # Only refresh while someone is looking at the list: every refresh
        # reads the device and job records on the server.
        if self.tabs.index("current") == 1:
            self._refresh_list(scheduled=True)
        self.root.after(LIST_REFRESH_MS, self._schedule_list_refresh)

    def _selected_device_id(self):
        selection = self.table.selection()
        return self.devices[selection[0]]["deviceId"] if selection and selection[0] in self.devices else None

    def _on_run(self):
        device_id = self._selected_device_id()
        if not device_id:
            messagebox.showinfo("Pick a GPU", "Select a GPU from the list first.")
            return
        command = self.command.get().strip()
        image = self.image.get().strip() or DEFAULT_IMAGE
        if not command:
            messagebox.showinfo("Command needed", "Type the command to run.")
            return
        renter = self._get_renter()
        if renter is None:
            return
        self.run_btn.config(state="disabled")
        self.job_status.config(text="Sending task...", foreground="#06c")
        self._set_text(self.output, "")
        name = self.name.get().strip() or "Renter"

        def submit():
            renter.ensure_account(name)
            return renter.run_on(device_id, command, image)

        def done(value, error):
            self.run_btn.config(state="normal")
            if error:
                self.job_status.config(text=f"Could not start: {error}", foreground="#c00")
                return
            self.watching = value["jobId"]
            self.job_status.config(text="Waiting for the GPU to pick it up "
                                        "(usually under a minute)...", foreground="#06c")
            self.root.after(JOB_POLL_MS, self._poll_job)

        self._run_async(submit, done)

    def _poll_job(self):
        job_id, renter = self.watching, self.renter
        if not job_id or renter is None:
            return

        def done(job, error):
            if job_id != self.watching:
                return  # a newer task replaced this one
            if error:
                self.job_status.config(text=f"Lost track of the task: {error}", foreground="#c00")
                return
            status = job["status"]
            if status in ("pending", "blocked"):
                self.job_status.config(text="Waiting for the GPU to pick it up "
                                            "(usually under a minute)...")
            elif status == "assigned":
                self.job_status.config(text="Running on the GPU...")
            else:
                ok = status == "completed"
                self.job_status.config(text=f"{'Done' if ok else 'Failed'} (exit code {job['exitCode']})",
                                       foreground="#060" if ok else "#c00")
                text = job.get("stdout") or ""
                if job.get("stderr"):
                    text += ("\n--- errors ---\n" if text else "") + job["stderr"]
                self._set_text(self.output, text or "(no output)")
                self.watching = None
                self._refresh_list()
                return
            self.root.after(JOB_POLL_MS, self._poll_job)

        self._run_async(lambda: renter.job(job_id), done)

    def run(self):
        self.root.after(LIST_REFRESH_MS, self._schedule_list_refresh)
        self.root.mainloop()


def main(state_dir=None):
    HiveWindow(state_dir).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

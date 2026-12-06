"""qedl GUI - dark service-tool style front end for qedl.py (Windows, COM port).

  python gui.py
"""
import os, queue, re, sys, threading, time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog
import serial, serial.tools.list_ports
import qedl

BG, PANEL, FG, DIM, ACCENT, OK, ERR = "#1e1f24", "#2a2c33", "#e6e6e6", "#8a8f98", "#ff8c1a", "#4cd964", "#ff5c5c"
CRITICAL = {"modemst1", "modemst2", "fsg", "fsc", "persist", "xbl_a", "xbl_b", "xbl_config_a",
            "xbl_config_b", "abl_a", "abl_b", "tz_a", "tz_b", "ddr", "cdt", "devinfo", "sec"}


class Out:
    """Redirects print() from qedl into the GUI log and progress bar."""

    def __init__(self, q):
        self.q, self.buf = q, ""

    def write(self, s):
        self.buf += s.replace(qedl.CR, "\n")
        *lines, self.buf = self.buf.split("\n")
        for line in lines + [self.buf]:
            m = re.fullmatch(r"\s*(\d+)%", line)
            if m:
                self.q.put(("progress", int(m.group(1))))
            elif line.strip() and line is not self.buf:
                self.q.put(("log", line))
        if re.fullmatch(r"\s*(\d+)%", self.buf):
            self.buf = ""

    def flush(self):
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("qedl - Qualcomm EDL Tool")
        self.geometry("1100x760")
        self.minsize(900, 700)
        self.configure(bg=BG)
        self.q = queue.Queue()
        self.fh = None
        self.parts = []          # (unique name, lun, first, count)
        self.checked = set()
        self.files = {}          # partition -> file to write
        self.busy = False
        self.style()
        self.build()
        self.refresh_ports()
        sys.stdout = Out(self.q)
        self.after(50, self.poll)
        self.log("Ready. Put the phone in EDL mode (Vol+ and Vol-, plug USB), then press Connect.", DIM)

    # ------------------------------------------------------------ layout
    def style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=FG, fieldbackground=PANEL, bordercolor=PANEL)
        s.configure("TFrame", background=BG)
        s.configure("Panel.TFrame", background=PANEL)
        s.configure("TLabel", background=BG, foreground=FG)
        s.configure("Panel.TLabel", background=PANEL, foreground=FG)
        s.configure("Dim.TLabel", background=PANEL, foreground=DIM)
        s.configure("Title.TLabel", background=BG, foreground=ACCENT, font=("Segoe UI", 15, "bold"))
        s.configure("TButton", background=PANEL, foreground=FG, padding=4, borderwidth=1)
        s.map("TButton", background=[("active", "#3a3d46"), ("disabled", BG)], foreground=[("disabled", DIM)])
        s.configure("Accent.TButton", background=ACCENT, foreground="#000000", font=("Segoe UI", 10, "bold"))
        s.map("Accent.TButton", background=[("active", "#ffa64d"), ("disabled", BG)])
        s.configure("Danger.TButton", foreground=ERR)
        s.configure("TCombobox", fieldbackground=BG, background=PANEL, foreground=FG, arrowcolor=FG)
        s.map("TCombobox", fieldbackground=[("readonly", BG)], foreground=[("readonly", FG)],
              selectbackground=[("readonly", BG)], selectforeground=[("readonly", FG)])
        self.option_add("*TCombobox*Listbox.background", PANEL)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        s.configure("Vertical.TScrollbar", background=PANEL, troughcolor=BG, arrowcolor=DIM, bordercolor=BG)
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=22, borderwidth=0)
        s.configure("Treeview.Heading", background="#33363e", foreground=DIM, relief="flat")
        s.map("Treeview", background=[("selected", "#3d4250")])
        s.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL, borderwidth=0)
        s.configure("TLabelframe", background=PANEL, bordercolor="#3a3d46")
        s.configure("TLabelframe.Label", background=PANEL, foreground=ACCENT, font=("Segoe UI", 9, "bold"))

    def build(self):
        top = ttk.Frame(self, padding=(12, 10))
        top.pack(fill="x")
        ttk.Label(top, text="qedl", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="  Qualcomm EDL  |  Sahara + Firehose  |  COM port",
                  foreground=DIM).pack(side="left")
        self.status = ttk.Label(top, text="● Disconnected", foreground=ERR, font=("Segoe UI", 10, "bold"))
        self.status.pack(side="right")

        body = ttk.Frame(self, padding=(12, 0))
        body.pack(fill="both", expand=True)
        side = ttk.Frame(body, style="Panel.TFrame", padding=10, width=260)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        main = ttk.Frame(body)
        main.pack(side="left", fill="both", expand=True, padx=(10, 0))

        # --- connection
        box = ttk.LabelFrame(side, text=" CONNECTION ", padding=8)
        box.pack(fill="x")
        ttk.Label(box, text="Port", style="Dim.TLabel").grid(row=0, column=0, sticky="w")
        self.port = ttk.Combobox(box, width=14, state="readonly")
        self.port.grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(box, text="⟳", width=3, command=self.refresh_ports).grid(row=0, column=2)
        ttk.Label(box, text="Storage", style="Dim.TLabel").grid(row=1, column=0, sticky="w", pady=4)
        self.memory = ttk.Combobox(box, values=["Auto", "ufs", "emmc"], width=14, state="readonly")
        self.memory.set("Auto")
        self.memory.grid(row=1, column=1, sticky="ew", padx=4)
        ttk.Label(box, text="Loader", style="Dim.TLabel").grid(row=2, column=0, sticky="w")
        self.loader = tk.StringVar(value="Auto (Loaders)")
        ttk.Label(box, textvariable=self.loader, style="Panel.TLabel", width=16).grid(row=2, column=1, sticky="w", padx=4)
        ttk.Button(box, text="…", width=3, command=self.pick_loader).grid(row=2, column=2)
        box.columnconfigure(1, weight=1)
        self.btn_connect = ttk.Button(side, text="CONNECT", style="Accent.TButton", command=self.connect)
        self.btn_connect.pack(fill="x", pady=(8, 2))

        # --- device info
        info = ttk.LabelFrame(side, text=" DEVICE ", padding=8)
        info.pack(fill="x", pady=8)
        self.info = {}
        for k in ("Serial", "HWID", "PK hash", "Loader"):
            row = ttk.Frame(info, style="Panel.TFrame")
            row.pack(fill="x")
            ttk.Label(row, text=k, style="Dim.TLabel", width=8).pack(side="left")
            self.info[k] = ttk.Label(row, text="-", style="Panel.TLabel")
            self.info[k].pack(side="left")

        # --- operations
        ops = ttk.LabelFrame(side, text=" OPERATIONS ", padding=8)
        ops.pack(fill="x")
        self.op_buttons = []
        for text, cmd, st in [("Read GPT", self.read_gpt, "TButton"),
                              ("Read selected", self.read_selected, "TButton"),
                              ("Write selected", self.write_selected, "Danger.TButton"),
                              ("Erase selected", self.erase_selected, "Danger.TButton"),
                              ("Restore from folder", self.restore, "Danger.TButton"),
                              ("Flash (rawprogram / patch)", self.flash, "Danger.TButton"),
                              ("Read sectors…", self.read_sectors, "TButton")]:
            b = ttk.Button(ops, text=text, style=st, command=cmd)
            b.pack(fill="x", pady=2)
            self.op_buttons.append(b)

        pw = ttk.LabelFrame(side, text=" POWER ", padding=8)
        pw.pack(fill="x", pady=8)
        row = ttk.Frame(pw, style="Panel.TFrame")
        row.pack(fill="x")
        for text, mode in [("Reboot", "reset"), ("Off", "off"), ("EDL", "edl")]:
            b = ttk.Button(row, text=text, command=lambda m=mode: self.power(m))
            b.pack(side="left", expand=True, fill="x", padx=1)
            self.op_buttons.append(b)

        # --- partition table
        bar = ttk.Frame(main)
        bar.pack(fill="x")
        ttk.Label(bar, text="PARTITIONS", foreground=ACCENT, font=("Segoe UI", 9, "bold")).pack(side="left")
        ttk.Button(bar, text="None", command=lambda: self.select(set())).pack(side="right")
        ttk.Button(bar, text="All", command=lambda: self.select(
            {p[0] for p in self.parts if p[0] != "userdata"})).pack(side="right", padx=4)
        ttk.Label(bar, text="click ☐ to select · double-click File to choose image",
                  foreground=DIM).pack(side="right", padx=10)

        frame = ttk.Frame(main)
        frame.pack(fill="both", expand=True, pady=(4, 8))
        cols = ("sel", "name", "lun", "start", "size", "file")
        self.tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="browse")
        for c, t, w, a in [("sel", "", 34, "center"), ("name", "Name", 170, "w"), ("lun", "LUN", 50, "center"),
                           ("start", "Start sector", 110, "e"), ("size", "Size", 100, "e"), ("file", "File (write)", 300, "w")]:
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor=a, stretch=(c == "file"))
        self.tree.tag_configure("critical", foreground=ACCENT)
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self.on_click)
        self.tree.bind("<Double-1>", self.on_double)

        # --- log + progress
        self.logbox = tk.Text(main, height=11, bg="#15161a", fg=FG, insertbackground=FG, relief="flat",
                              font=("Consolas", 9), wrap="word", state="disabled")
        self.logbox.pack(fill="x")
        for tag, col in (("ok", OK), ("err", ERR), ("dim", DIM), ("acc", ACCENT)):
            self.logbox.tag_configure(tag, foreground=col)
        bottom = ttk.Frame(self, padding=(12, 6))
        bottom.pack(fill="x")
        self.pbar = ttk.Progressbar(bottom, maximum=100)
        self.pbar.pack(side="left", fill="x", expand=True)
        self.plabel = ttk.Label(bottom, text="0%", width=6, anchor="e")
        self.plabel.pack(side="left")
        self.set_busy(False)

    # ------------------------------------------------------------ helpers
    def log(self, text, color=None):
        tag = {OK: "ok", ERR: "err", DIM: "dim", ACCENT: "acc"}.get(color)
        self.logbox.configure(state="normal")
        self.logbox.insert("end", time.strftime("%H:%M:%S  ") + text.rstrip() + "\n", tag)
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def poll(self):
        while not self.q.empty():
            kind, val = self.q.get()
            if kind == "progress":
                self.pbar["value"] = val
                self.plabel["text"] = f"{val}%"
            elif kind == "log":
                color = ERR if re.search(r"fail|refused|error|not found|mismatch", val, re.I) else \
                        OK if re.search(r"verified OK|uploaded|written|done|saved", val, re.I) else None
                self.log(val, color)
                self.parse_info(val)
            elif kind == "call":
                val()
        self.after(50, self.poll)

    def parse_info(self, line):
        m = re.search(r"Serial (0x\w+)\s+HWID (0x\w+)\s+PK_HASH (\w+)", line)
        if m:
            self.info["Serial"]["text"], self.info["HWID"]["text"] = m.group(1), m.group(2)
            self.info["PK hash"]["text"] = m.group(3)[:16] + "…"
        if line.startswith("Loader:"):
            self.info["Loader"]["text"] = line.split(":", 1)[1].strip()[:22]

    def ui(self, fn):
        self.q.put(("call", fn))

    def set_busy(self, busy):
        self.busy = busy
        for b in self.op_buttons:
            b.state(["disabled"] if busy or not self.fh else ["!disabled"])
        self.btn_connect.state(["disabled"] if busy else ["!disabled"])
        self.config(cursor="watch" if busy else "")

    def run(self, title, job):
        """Run job() in a background thread; qedl's sys.exit() becomes an error message."""
        if self.busy:
            return
        self.set_busy(True)
        self.pbar["value"] = 0
        self.log(f"── {title} ──", ACCENT)

        def worker():
            try:
                job()
            except SystemExit as e:
                self.q.put(("log", f"ERROR: {e}"))
            except (serial.SerialException, OSError) as e:
                self.q.put(("log", f"Port error: {e}"))
                self.ui(self.disconnected)
            except Exception as e:  # pylint: disable=broad-except
                self.q.put(("log", f"ERROR: {e!r}"))
            self.ui(lambda: self.set_busy(False))
        threading.Thread(target=worker, daemon=True).start()

    def disconnected(self):
        try:
            self.fh.p.s.close()
        except Exception:  # pylint: disable=broad-except
            pass
        self.fh = None
        self.status.configure(text="● Disconnected", foreground=ERR)
        self.btn_connect.configure(text="CONNECT")
        self.set_busy(False)

    @staticmethod
    def edl_ports():
        return [c.device for c in serial.tools.list_ports.comports() if c.vid == 0x05C6 and c.pid == 0x9008]

    def refresh_ports(self):
        ports = self.edl_ports()
        others = [c.device for c in serial.tools.list_ports.comports() if c.device not in ports]
        self.port["values"] = ["Auto"] + ports + others
        if not self.port.get():
            self.port.set("Auto")
        self.log(f"Qualcomm 9008 found on {ports[0]}" if ports else "No 9008 device yet.", OK if ports else DIM)

    def pick_loader(self):
        f = filedialog.askopenfilename(title="Firehose loader", initialdir=os.getcwd(),
                                       filetypes=[("Loader", "*.bin *.elf *.mbn"), ("All", "*")])
        self.loader.set(os.path.basename(f) if f else "Auto (Loaders)")
        self.loader_path = f or None

    def selected_parts(self):
        return [p for p in self.parts if p[0] in self.checked]

    def select(self, names):
        self.checked = set(names)
        self.fill_table()

    def fill_table(self):
        self.tree.delete(*self.tree.get_children())
        for name, lun, first, count in self.parts:
            size = count * self.fh.sector if self.fh else 0
            txt = f"{size / 1048576:.2f} MB" if size >= 1048576 else f"{size // 1024} KB"
            self.tree.insert("", "end", iid=name, tags=("critical",) if name in CRITICAL else (),
                             values=("☑" if name in self.checked else "☐", name, lun, first, txt,
                                     self.files.get(name, "")))

    def on_click(self, ev):
        row, col = self.tree.identify_row(ev.y), self.tree.identify_column(ev.x)
        if row and col == "#1":
            self.checked ^= {row}
            self.tree.set(row, "sel", "☑" if row in self.checked else "☐")

    def on_double(self, ev):
        row = self.tree.identify_row(ev.y)
        if row and self.tree.identify_column(ev.x) == "#6":
            f = filedialog.askopenfilename(title=f"Image file to write to '{row}'", initialdir=os.getcwd(),
                                           filetypes=[("Image", "*.img *.bin *.mbn *.elf"), ("All", "*")])
            if f:
                self.files[row] = f
                self.checked.add(row)
                self.fill_table()

    # ------------------------------------------------------------ operations
    def connect(self):
        if self.fh:
            return self.disconnected()
        port, memory, loader = self.port.get(), self.memory.get().lower(), getattr(self, "loader_path", None)
        if port == "Auto":
            port = (self.edl_ports() or [""])[0]
        if not port:
            return messagebox.showwarning("qedl", "No Qualcomm 9008 port found.\n"
                                                  "Put the phone in EDL mode (Vol+ and Vol-, plug USB).")

        def job():
            self.fh = qedl.Firehose(qedl.connect(port, loader), memory)
            print("Firehose ready, reading partition table...")
            self.parts = qedl.keyed(self.fh.partitions())
            print(f"Found {len(self.parts)} partitions.")

            def done():
                self.status.configure(text=f"● Connected  {port}", foreground=OK)
                self.btn_connect.configure(text="DISCONNECT")
                self.fill_table()
            self.ui(done)
        self.run("Connect", job)

    def read_gpt(self):
        def job():
            self.parts = qedl.keyed(self.fh.partitions())
            print(f"Found {len(self.parts)} partitions.")
            self.ui(self.fill_table)
        self.run("Read GPT", job)

    def read_selected(self):
        sel = self.selected_parts()
        if not sel:
            return messagebox.showinfo("qedl", "Select partitions first (click ☐).")
        folder = filedialog.askdirectory(title="Save images to")
        if not folder:
            return

        def job():
            for name, lun, first, count in sel:
                path = os.path.join(folder, name + ".img")
                print(f"Reading {name} -> {path}")
                if self.fh.read_file(lun, first, count, path, progress=True):
                    print(f"{name} saved.")
                else:
                    print(f"{name} refused by phone. {self.fh.log}")
            qedl.flash_xml(self.fh, folder)
            print("Done.")
        self.run(f"Read {len(sel)} partition(s)", job)

    def confirm(self, action, names):
        crit = [n for n in names if n in CRITICAL]
        msg = f"{action}:\n\n" + ", ".join(names[:40]) + (f" … (+{len(names) - 40} more)" if len(names) > 40 else "")
        if crit:
            msg += "\n\n⚠ CRITICAL partitions (IMEI / boot chain): " + ", ".join(crit) + \
                   "\nMake sure you have a backup!"
        if not messagebox.askyesno("qedl - confirm", msg + "\n\nContinue?", icon="warning"):
            return False
        return simpledialog.askstring("qedl - confirm", "Type YES to continue:") == "YES"

    def write_jobs(self, jobs, title):
        table = {p[0]: p for p in self.parts}
        for name, path in jobs.items():           # check everything before touching the phone
            if name not in table:
                return messagebox.showerror("qedl", f"Partition not found: {name}")
            if path and os.path.getsize(path) > table[name][3] * self.fh.sector:
                return messagebox.showerror("qedl", f"File too big for {name}:\n{path}")
        if not self.confirm(title, list(jobs)):
            return self.log("Cancelled.", DIM)

        def job():
            for name, path in jobs.items():
                _, lun, first, count = table[name]
                if path is None:
                    print(f"Erasing {name}...")
                    self.fh.erase(lun, first, count)
                    print(f"{name} erased.")
                else:
                    print(f"Writing {name} <- {path}")
                    self.fh.write(lun, first, count, path)
                    print(f"{name} written.")
            print("Done.")
        self.run(title, job)

    def write_selected(self):
        sel = [p[0] for p in self.selected_parts()]
        if not sel:
            return messagebox.showinfo("qedl", "Select partitions first (click ☐).")
        for name in sel:                          # ask for the image of every partition without one
            if name not in self.files:
                f = filedialog.askopenfilename(title=f"Image file to write to '{name}'", initialdir=os.getcwd(),
                                               filetypes=[("Image", "*.img *.bin *.mbn *.elf"), ("All", "*")])
                if not f:
                    return self.log(f"Cancelled: no file chosen for {name}.", DIM)
                self.files[name] = f
        self.fill_table()
        self.write_jobs({n: self.files[n] for n in sel}, "WRITE")

    def erase_selected(self):
        sel = [p[0] for p in self.selected_parts()]
        if not sel:
            return messagebox.showinfo("qedl", "Select partitions first (click ☐).")
        self.write_jobs({n: None for n in sel}, "ERASE")

    def restore(self):
        folder = filedialog.askdirectory(title="Folder with <partition>.img files")
        if not folder:
            return
        names = {p[0] for p in self.parts}
        jobs = {f[:-4]: os.path.join(folder, f) for f in sorted(os.listdir(folder))
                if f.endswith(".img") and f[:-4] in names and f[:-4] != "userdata"}
        if not jobs:
            return messagebox.showinfo("qedl", "No <partition>.img files matching this phone in that folder.")
        self.write_jobs(jobs, "RESTORE")

    def flash(self):
        folder = filedialog.askdirectory(title="Firmware or backup folder (rawprogramN.xml / patchN.xml)",
                                         initialdir=getattr(self, "flash_dir", None) or os.getcwd())
        if not folder:
            return
        self.flash_dir = folder
        try:                                      # rawprogram/patch in the folder or e.g. its "images" subfolder
            files = qedl.find_flash_xml(folder)
        except SystemExit as e:
            return messagebox.showerror("qedl - flash", str(e))
        if not files:
            if not messagebox.askyesno("qedl - flash", "No rawprogramN.xml / patchN.xml in this folder or its "
                                       "subfolders.\n\nChoose the XML files yourself?"):
                return
            files = filedialog.askopenfilenames(
                title="Select rawprogram*.xml and patch*.xml (Ctrl+A)", initialdir=folder,
                filetypes=[("rawprogram / patch", "rawprogram*.xml patch*.xml"), ("XML", "*.xml")])
            if not files:
                return
        self.log(f"Found in {folder}:", DIM)
        for f in files:
            self.log(f"  {os.path.relpath(f, folder)}", DIM)
        try:                                      # check all files before touching the phone
            writes, patches = qedl.flash_plan(list(files), self.fh.sector)
        except SystemExit as e:
            return messagebox.showerror("qedl - flash", str(e))
        labels, summary = qedl.flash_summary(writes, patches, self.fh.sector)
        if not self.confirm(f"FLASH ({summary})", labels):
            return self.log("Cancelled.", DIM)
        self.run("FLASH", lambda: (qedl.flash(self.fh, writes, patches), print("Done. Press Reboot.")))

    def read_sectors(self):
        s = simpledialog.askstring("Read sectors", "LUN  start_sector  count   (e.g.  0 0 6  = GPT of LUN 0)")
        try:
            lun, start, count = map(int, (s or "").split())
        except ValueError:
            return
        path = filedialog.asksaveasfilename(title="Save as", initialfile=f"lun{lun}_{start}_{count}.bin")
        if not path:
            return

        def job():
            with open(path, "wb") as f:
                ok = self.fh.read(lun, start, count, f, progress=True)
            print(f"Saved {path}" if ok else "Read refused by phone.")
        self.run("Read sectors", job)

    def power(self, mode):
        if not messagebox.askyesno("qedl", {"reset": "Reboot the phone?", "off": "Power off the phone?",
                                            "edl": "Reboot the phone to EDL mode?"}[mode]):
            return

        def job():
            try:
                rsp = self.fh.xml(f'<power value="{mode}"/>')
                print(f"Power '{mode}' sent." if 'value="ACK"' in rsp else f"Phone refused power '{mode}'.")
            except serial.SerialException:
                print(f"Power '{mode}' sent.")
            self.ui(self.disconnected)
        self.run(f"Power {mode}", job)


if __name__ == "__main__":
    App().mainloop()

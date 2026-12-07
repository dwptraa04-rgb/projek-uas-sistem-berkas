import os
import time
import zlib
import sqlite3
import datetime
import customtkinter as ctk
from tkinter import filedialog, messagebox


def fmt_size(n):
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB"):
        n /= 1024.0
        if n < 1024:
            return f"{n:.2f} {unit}"
    return f"{n:.2f} TB"


class VFSBackend:
    """Mesin Virtual File System berbasis SQLite Single-File Disk Image (.imgdb)"""

    def __init__(self):
        self.conn = None
        self.db_path = None
        self.cwd = "/"
        self.quota_bytes = 50 * 1024 * 1024  # 50 MB Virtual Disk Quota

    def mount(self, path):
        if self.conn:
            self.conn.close()
        self.db_path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.cwd = "/"
        self._init_schema()

    def _init_schema(self):
        cur = self.conn.cursor()
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS nodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_path TEXT NOT NULL,
                name TEXT NOT NULL,
                node_type TEXT NOT NULL, -- 'dir' atau 'file'
                size INTEGER DEFAULT 0,
                crc32 TEXT DEFAULT '-',
                content BLOB,
                is_deleted INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(parent_path, name, is_deleted)
            );
            CREATE TABLE IF NOT EXISTS snapshots (
                snap_id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id INTEGER NOT NULL,
                version_num INTEGER NOT NULL,
                size INTEGER NOT NULL,
                crc32 TEXT NOT NULL,
                content BLOB,
                saved_at TEXT NOT NULL
            );
        """)
        self.conn.commit()

    def get_used_bytes(self):
        cur = self.conn.cursor()
        row = cur.execute("SELECT COALESCE(SUM(size), 0) AS total FROM nodes WHERE node_type='file'").fetchone()
        return row["total"]

    def list_dir(self, path=None, keyword=""):
        target = path if path is not None else self.cwd
        cur = self.conn.cursor()
        if keyword.strip():
            kw = f"%{keyword.strip()}%"
            rows = cur.execute(
                "SELECT * FROM nodes WHERE is_deleted=0 AND name LIKE ? ORDER BY node_type ASC, name ASC",
                (kw,)
            ).fetchall()
        else:
            rows = cur.execute(
                "SELECT * FROM nodes WHERE parent_path=? AND is_deleted=0 ORDER BY node_type ASC, name ASC",
                (target,)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_trash(self):
        cur = self.conn.cursor()
        rows = cur.execute(
            "SELECT * FROM nodes WHERE is_deleted=1 ORDER BY updated_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def mkdir(self, name):
        name = name.strip().strip("/")
        if not name or "/" in name:
            raise ValueError("Nama folder tidak valid.")
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur = self.conn.cursor()
        try:
            cur.execute(
                "INSERT INTO nodes (parent_path, name, node_type, size, crc32, content, is_deleted, created_at, updated_at) "
                "VALUES (?, ?, 'dir', 0, 'DIR', NULL, 0, ?, ?)",
                (self.cwd, name, now, now)
            )
            self.conn.commit()
        except sqlite3.IntegrityError:
            raise ValueError(f"Folder '{name}' sudah ada di direktori ini.")

    def create_or_update_file(self, name, raw_bytes):
        name = name.strip().strip("/")
        if not name or "/" in name:
            raise ValueError("Nama berkas tidak valid.")
        if self.get_used_bytes() + len(raw_bytes) > self.quota_bytes:
            raise ValueError("Kapasitas Virtual Disk (50 MB) penuh!")

        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        crc = f"{zlib.crc32(raw_bytes):08X}"
        cur = self.conn.cursor()
        existing = cur.execute(
            "SELECT * FROM nodes WHERE parent_path=? AND name=? AND is_deleted=0",
            (self.cwd, name)
        ).fetchone()

        if existing:
            if existing["node_type"] == "dir":
                raise ValueError("Nama tersebut sudah dipakai oleh folder.")
            ver_row = cur.execute(
                "SELECT COALESCE(MAX(version_num), 0) AS v FROM snapshots WHERE node_id=?",
                (existing["id"],)
            ).fetchone()
            next_ver = ver_row["v"] + 1
            cur.execute(
                "INSERT INTO snapshots (node_id, version_num, size, crc32, content, saved_at) VALUES (?, ?, ?, ?, ?, ?)",
                (existing["id"], next_ver, existing["size"], existing["crc32"], existing["content"], now)
            )
            cur.execute(
                "UPDATE nodes SET size=?, crc32=?, content=?, updated_at=? WHERE id=?",
                (len(raw_bytes), crc, raw_bytes, now, existing["id"])
            )
        else:
            cur.execute(
                "INSERT INTO nodes (parent_path, name, node_type, size, crc32, content, is_deleted, created_at, updated_at) "
                "VALUES (?, ?, 'file', ?, ?, ?, 0, ?, ?)",
                (self.cwd, name, len(raw_bytes), crc, raw_bytes, now, now)
            )
        self.conn.commit()

    def get_node(self, node_id):
        cur = self.conn.cursor()
        row = cur.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        return dict(row) if row else None

    def get_snapshots(self, node_id):
        cur = self.conn.cursor()
        rows = cur.execute(
            "SELECT * FROM snapshots WHERE node_id=? ORDER BY version_num DESC",
            (node_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def rollback_snapshot(self, snap_id):
        cur = self.conn.cursor()
        snap = cur.execute("SELECT * FROM snapshots WHERE snap_id=?", (snap_id,)).fetchone()
        if not snap:
            raise ValueError("Snapshot tidak ditemukan.")
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            "UPDATE nodes SET size=?, crc32=?, content=?, updated_at=? WHERE id=?",
            (snap["size"], snap["crc32"], snap["content"], now, snap["node_id"])
        )
        self.conn.commit()

    def move_to_trash(self, node_id):
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur = self.conn.cursor()
        node = self.get_node(node_id)
        if not node:
            return
        if node["node_type"] == "dir":
            full_prefix = (self.cwd.rstrip("/") + "/" + node["name"]).replace("//", "/")
            cur.execute(
                "UPDATE nodes SET is_deleted=1, updated_at=? WHERE parent_path=? OR parent_path LIKE ?",
                (now, full_prefix, full_prefix + "/%")
            )
        cur.execute("UPDATE nodes SET is_deleted=1, updated_at=? WHERE id=?", (now, node_id))
        self.conn.commit()

    def restore_from_trash(self, node_id):
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur = self.conn.cursor()
        node = self.get_node(node_id)
        if not node:
            return
        conflict = cur.execute(
            "SELECT id FROM nodes WHERE parent_path=? AND name=? AND is_deleted=0",
            (node["parent_path"], node["name"])
        ).fetchone()
        if conflict:
            new_name = f"restored_{int(time.time())}_{node['name']}"
            cur.execute("UPDATE nodes SET name=?, is_deleted=0, updated_at=? WHERE id=?", (new_name, now, node_id))
        else:
            cur.execute("UPDATE nodes SET is_deleted=0, updated_at=? WHERE id=?", (now, node_id))
        self.conn.commit()

    def purge_permanent(self, node_id):
        cur = self.conn.cursor()
        cur.execute("DELETE FROM snapshots WHERE node_id=?", (node_id,))
        cur.execute("DELETE FROM nodes WHERE id=?", (node_id,))
        self.conn.commit()


class VFSApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("green")

        self.title("TerraVFS Workstation — Virtual File System Manager (NIM Ganjil)")
        self.geometry("1160x720")
        self.minsize(1020, 640)

        self.vfs = VFSBackend()
        self.selected_node_id = None

        default_disk = os.path.join(os.getcwd(), "virtual_disk_default.imgdb")
        self.vfs.mount(default_disk)

        self._build_ui()
        self.refresh_all()

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # ========== TOP HEADER BAR ==========
        topbar = ctk.CTkFrame(self, height=62, corner_radius=0, fg_color="#0f1f1c")
        topbar.grid(row=0, column=0, sticky="ew")
        topbar.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            topbar,
            text="⛁ TERRAVFS WORKSTATION",
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color="#10b981"
        ).grid(row=0, column=0, padx=20, pady=16, sticky="w")

        self.lbl_disk = ctk.CTkLabel(
            topbar,
            text="Disk Image: virtual_disk_default.imgdb",
            font=ctk.CTkFont(size=12),
            text_color="#94a3b8"
        )
        self.lbl_disk.grid(row=0, column=1, padx=10, sticky="w")

        disk_btns = ctk.CTkFrame(topbar, fg_color="transparent")
        disk_btns.grid(row=0, column=2, padx=16)
        ctk.CTkButton(disk_btns, text="+ Disk Baru (.imgdb)", width=145, fg_color="#059669", hover_color="#047857",
                      command=self.new_disk).pack(side="left", padx=4)
        ctk.CTkButton(disk_btns, text="Mount Disk", width=110, fg_color="#1e293b", hover_color="#334155",
                      command=self.open_disk).pack(side="left", padx=4)

        # ========== STORAGE METER BAR ==========
        meter_frame = ctk.CTkFrame(self, fg_color="#132623", corner_radius=10)
        meter_frame.grid(row=1, column=0, sticky="ew", padx=16, pady=(12, 6))
        meter_frame.grid_columnconfigure(1, weight=1)

        self.lbl_cwd = ctk.CTkLabel(
            meter_frame,
            text="Path: /",
            font=ctk.CTkFont(family="Consolas", size=13, weight="bold"),
            text_color="#34d399"
        )
        self.lbl_cwd.grid(row=0, column=0, padx=14, pady=10, sticky="w")

        self.disk_bar = ctk.CTkProgressBar(meter_frame, height=10, progress_color="#10b981")
        self.disk_bar.grid(row=0, column=1, padx=14, sticky="ew")
        self.disk_bar.set(0)

        self.lbl_quota = ctk.CTkLabel(
            meter_frame,
            text="0 B / 50.00 MB (0.0%)",
            font=ctk.CTkFont(size=12, weight="bold")
        )
        self.lbl_quota.grid(row=0, column=2, padx=14, sticky="e")

        # ========== TABVIEW UTAMA ==========
        self.tabs = ctk.CTkTabview(self, segmented_button_selected_color="#059669",
                                  segmented_button_selected_hover_color="#047857")
        self.tabs.grid(row=2, column=0, sticky="nsew", padx=16, pady=(4, 14))

        self.tab_explorer = self.tabs.add("📁 File Explorer & Editor")
        self.tab_versions = self.tabs.add("🕒 Snapshot & Versioning")
        self.tab_trash = self.tabs.add("🗑️ Recycle Bin")

        self._build_explorer_tab()
        self._build_versions_tab()
        self._build_trash_tab()

    # ---------- TAB 1: EXPLORER & EDITOR ----------
    def _build_explorer_tab(self):
        t = self.tab_explorer
        t.grid_columnconfigure(0, weight=3)
        t.grid_columnconfigure(1, weight=2)
        t.grid_rowconfigure(1, weight=1)

        # Toolbar aksi
        bar = ctk.CTkFrame(t, fg_color="transparent")
        bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(4, 10))
        bar.grid_columnconfigure(6, weight=1)

        ctk.CTkButton(bar, text="⬆ Naik (..)", width=95, fg_color="#1e293b", command=self.go_up).grid(row=0, column=0, padx=(0, 6))
        ctk.CTkButton(bar, text="📁 + Folder", width=105, fg_color="#059669", command=self.action_mkdir).grid(row=0, column=1, padx=4)
        ctk.CTkButton(bar, text="📄 + File Teks", width=115, fg_color="#0d9488", command=self.action_new_text).grid(row=0, column=2, padx=4)
        ctk.CTkButton(bar, text="📥 Import Host", width=115, fg_color="#2563eb", command=self.action_import_host).grid(row=0, column=3, padx=4)
        ctk.CTkButton(bar, text="📤 Export Host", width=115, fg_color="#334155", command=self.action_export_host).grid(row=0, column=4, padx=4)
        ctk.CTkButton(bar, text="🗑️ Hapus", width=90, fg_color="#dc2626", hover_color="#b91c1c", command=self.action_delete).grid(row=0, column=5, padx=4)

        self.search_var = ctk.StringVar()
        self.search_var.trace_add("write", lambda *_: self.refresh_directory())
        entry_search = ctk.CTkEntry(bar, placeholder_text="Cari berkas / folder...", textvariable=self.search_var, width=210)
        entry_search.grid(row=0, column=6, sticky="e")

        # Panel Kiri: Daftar Node
        left_box = ctk.CTkFrame(t)
        left_box.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
        left_box.grid_columnconfigure(0, weight=1)
        left_box.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(left_box, text="DAFTAR DIREKTORI & BERKAS VIRTUAL", font=ctk.CTkFont(size=12, weight="bold"),
                     text_color="#34d399").grid(row=0, column=0, padx=12, pady=8, sticky="w")

        self.node_scroll = ctk.CTkScrollableFrame(left_box, fg_color="#0b1412")
        self.node_scroll.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self.node_scroll.grid_columnconfigure(0, weight=1)

        # Panel Kanan: Inspector & Live Content Editor
        right_box = ctk.CTkFrame(t)
        right_box.grid(row=1, column=1, sticky="nsew", padx=(8, 0))
        right_box.grid_columnconfigure(0, weight=1)
        right_box.grid_rowconfigure(2, weight=1)

        ctk.CTkLabel(right_box, text="INSPECTOR METADATA & EDITOR KONTEN", font=ctk.CTkFont(size=12, weight="bold"),
                     text_color="#34d399").grid(row=0, column=0, padx=12, pady=(8, 4), sticky="w")

        self.lbl_meta = ctk.CTkLabel(
            right_box,
            text="Pilih berkas di panel kiri untuk melihat CRC32 & mengedit isi.",
            justify="left",
            font=ctk.CTkFont(family="Consolas", size=12),
            text_color="#94a3b8"
        )
        self.lbl_meta.grid(row=1, column=0, padx=12, pady=(0, 6), sticky="w")

        self.editor = ctk.CTkTextbox(right_box, font=ctk.CTkFont(family="Consolas", size=13))
        self.editor.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 8))

        ctk.CTkButton(right_box, text="💾 Simpan Perubahan Konten (Auto Snapshot)", height=36,
                      fg_color="#059669", hover_color="#047857", command=self.action_save_editor).grid(row=3, column=0, padx=10, pady=(0, 10), sticky="ew")

    # ---------- TAB 2: SNAPSHOT & VERSIONING ----------
    def _build_versions_tab(self):
        t = self.tab_versions
        t.grid_columnconfigure(0, weight=1)
        t.grid_rowconfigure(1, weight=1)

        self.lbl_ver_title = ctk.CTkLabel(
            t,
            text="Riwayat Revisi Berkas (Pilih berkas pada tab Explorer terlebih dahulu)",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#34d399"
        )
        self.lbl_ver_title.grid(row=0, column=0, padx=12, pady=10, sticky="w")

        self.ver_scroll = ctk.CTkScrollableFrame(t, fg_color="#0b1412")
        self.ver_scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.ver_scroll.grid_columnconfigure(0, weight=1)

    # ---------- TAB 3: RECYCLE BIN ----------
    def _build_trash_tab(self):
        t = self.tab_trash
        t.grid_columnconfigure(0, weight=1)
        t.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            t,
            text="Berkas & Folder Terhapus (Soft-Delete Recovery)",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#f87171"
        ).grid(row=0, column=0, padx=12, pady=10, sticky="w")

        self.trash_scroll = ctk.CTkScrollableFrame(t, fg_color="#0b1412")
        self.trash_scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.trash_scroll.grid_columnconfigure(0, weight=1)

    # ---------- LOGIC & REFRESH ----------
    def refresh_all(self):
        self.lbl_disk.configure(text=f"Disk Image: {os.path.basename(self.vfs.db_path)}")
        self.lbl_cwd.configure(text=f"Path: {self.vfs.cwd}")
        used = self.vfs.get_used_bytes()
        pct = min(1.0, used / self.vfs.quota_bytes)
        self.disk_bar.set(pct)
        self.lbl_quota.configure(text=f"{fmt_size(used)} / {fmt_size(self.vfs.quota_bytes)} ({pct * 100:.1f}%)")
        self.refresh_directory()
        self.refresh_trash()
        self.refresh_snapshots()

    def refresh_directory(self):
        for w in self.node_scroll.winfo_children():
            w.destroy()
        items = self.vfs.list_dir(keyword=self.search_var.get())
        if not items:
            ctk.CTkLabel(self.node_scroll, text="(Direktori kosong / tidak ditemukan)", text_color="gray").pack(pady=30)
            return

        for idx, item in enumerate(items):
            is_dir = item["node_type"] == "dir"
            icon = "📁" if is_dir else "📄"
            size_txt = "DIR" if is_dir else fmt_size(item["size"])
            is_sel = (item["id"] == self.selected_node_id)

            row = ctk.CTkFrame(self.node_scroll, fg_color="#13382e" if is_sel else "#111c1a", corner_radius=8)
            row.grid(row=idx, column=0, sticky="ew", pady=3, padx=2)
            row.grid_columnconfigure(1, weight=1)

            ctk.CTkLabel(row, text=icon, font=ctk.CTkFont(size=15)).grid(row=0, column=0, padx=(10, 6), pady=8)
            btn_name = ctk.CTkButton(
                row,
                text=f"{item['name']}   [{item['parent_path']}]" if self.search_var.get().strip() else item["name"],
                anchor="w",
                fg_color="transparent",
                hover_color="#1a473b",
                font=ctk.CTkFont(size=13, weight="bold" if is_dir else "normal"),
                command=lambda n=item: self.on_click_node(n)
            )
            btn_name.grid(row=0, column=1, sticky="ew")

            ctk.CTkLabel(row, text=f"{size_txt}  |  {item['updated_at']}", font=ctk.CTkFont(family="Consolas", size=11),
                         text_color="#94a3b8").grid(row=0, column=2, padx=10)

    def on_click_node(self, node):
        if node["node_type"] == "dir":
            next_path = (node["parent_path"].rstrip("/") + "/" + node["name"]).replace("//", "/")
            self.vfs.cwd = next_path
            self.search_var.set("")
            self.selected_node_id = None
            self.refresh_all()
            return

        self.selected_node_id = node["id"]
        self.refresh_directory()
        self.refresh_snapshots()

        self.lbl_meta.configure(
            text=f"Nama: {node['name']} | Ukuran: {fmt_size(node['size'])} | CRC32: {node['crc32']}\nDibuat: {node['created_at']} | Diubah: {node['updated_at']}"
        )
        self.editor.delete("1.0", "end")
        raw = node["content"] or b""
        try:
            text = raw.decode("utf-8")
            self.editor.insert("1.0", text)
        except UnicodeDecodeError:
            self.editor.insert("1.0", f"[BERKAS BINER - {len(raw)} bytes]\nPreview Hex (256B awal):\n" + raw[:256].hex(" "))

    def refresh_snapshots(self):
        for w in self.ver_scroll.winfo_children():
            w.destroy()
        if not self.selected_node_id:
            self.lbl_ver_title.configure(text="Riwayat Revisi Berkas (Pilih berkas pada tab Explorer terlebih dahulu)")
            return
        node = self.vfs.get_node(self.selected_node_id)
        if not node or node["node_type"] != "file":
            return
        self.lbl_ver_title.configure(text=f"Snapshot Revisi untuk: {node['name']} (Saat ini CRC32: {node['crc32']})")
        snaps = self.vfs.get_snapshots(node["id"])
        if not snaps:
            ctk.CTkLabel(self.ver_scroll, text="Belum ada snapshot revisi. Edit & simpan berkas untuk membuat versi.",
                         text_color="gray").pack(pady=30)
            return

        for idx, s in enumerate(snaps):
            card = ctk.CTkFrame(self.ver_scroll, fg_color="#111c1a")
            card.grid(row=idx, column=0, sticky="ew", pady=4, padx=4)
            card.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(
                card,
                text=f"Versi #{s['version_num']}  •  Ukuran: {fmt_size(s['size'])}  •  CRC32: {s['crc32']}  •  Disimpan: {s['saved_at']}",
                font=ctk.CTkFont(family="Consolas", size=12)
            ).grid(row=0, column=0, padx=12, pady=10, sticky="w")
            ctk.CTkButton(
                card, text="↺ Pulihkan Versi Ini", width=150, fg_color="#059669",
                command=lambda sid=s["snap_id"]: self.do_rollback(sid)
            ).grid(row=0, column=1, padx=10, pady=8)

    def do_rollback(self, snap_id):
        self.vfs.rollback_snapshot(snap_id)
        self.refresh_all()
        node = self.vfs.get_node(self.selected_node_id)
        if node:
            self.on_click_node(node)
        messagebox.showinfo("Rollback Sukses", "Isi berkas berhasil dikembalikan ke versi snapshot terpilih!")

    def refresh_trash(self):
        for w in self.trash_scroll.winfo_children():
            w.destroy()
        items = self.vfs.list_trash()
        if not items:
            ctk.CTkLabel(self.trash_scroll, text="Recycle Bin kosong.", text_color="gray").pack(pady=30)
            return
        for idx, item in enumerate(items):
            card = ctk.CTkFrame(self.trash_scroll, fg_color="#1c1417")
            card.grid(row=idx, column=0, sticky="ew", pady=4, padx=4)
            card.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(
                card,
                text=f"{'📁' if item['node_type']=='dir' else '📄'} {item['name']}  (Asal: {item['parent_path']})  •  {fmt_size(item['size'])}",
                font=ctk.CTkFont(family="Consolas", size=12)
            ).grid(row=0, column=0, padx=12, pady=10, sticky="w")
            ctk.CTkButton(card, text="♻️ Restore", width=95, fg_color="#059669",
                          command=lambda nid=item["id"]: self.do_restore(nid)).grid(row=0, column=1, padx=4)
            ctk.CTkButton(card, text="✖ Hapus Permanen", width=130, fg_color="#dc2626",
                          command=lambda nid=item["id"]: self.do_purge(nid)).grid(row=0, column=2, padx=(4, 10))

    def do_restore(self, nid):
        self.vfs.restore_from_trash(nid)
        self.refresh_all()

    def do_purge(self, nid):
        if messagebox.askyesno("Konfirmasi", "Hapus permanen dari disk image?"):
            self.vfs.purge_permanent(nid)
            self.refresh_all()

    # ---------- ACTIONS ----------
    def new_disk(self):
        p = filedialog.asksaveasfilename(defaultextension=".imgdb", filetypes=[("TerraVFS Disk Image", "*.imgdb")])
        if p:
            self.vfs.mount(p)
            self.selected_node_id = None
            self.refresh_all()

    def open_disk(self):
        p = filedialog.askopenfilename(filetypes=[("TerraVFS Disk Image", "*.imgdb"), ("All Files", "*.*")])
        if p:
            self.vfs.mount(p)
            self.selected_node_id = None
            self.refresh_all()

    def go_up(self):
        if self.vfs.cwd == "/":
            return
        parent = os.path.dirname(self.vfs.cwd.rstrip("/"))
        self.vfs.cwd = parent if parent else "/"
        self.selected_node_id = None
        self.refresh_all()

    def action_mkdir(self):
        dlg = ctk.CTkInputDialog(text="Masukkan nama folder baru:", title="Buat Folder Virtual")
        name = dlg.get_input()
        if name:
            try:
                self.vfs.mkdir(name)
                self.refresh_all()
            except Exception as e:
                messagebox.showerror("Gagal", str(e))

    def action_new_text(self):
        dlg = ctk.CTkInputDialog(text="Masukkan nama berkas (contoh: catatan.txt):", title="Buat Berkas Baru")
        name = dlg.get_input()
        if name:
            try:
                self.vfs.create_or_update_file(name, b"Berkas baru dibuat di TerraVFS.\n")
                self.refresh_all()
            except Exception as e:
                messagebox.showerror("Gagal", str(e))

    def action_import_host(self):
        p = filedialog.askopenfilename()
        if p:
            try:
                with open(p, "rb") as f:
                    data = f.read()
                self.vfs.create_or_update_file(os.path.basename(p), data)
                self.refresh_all()
            except Exception as e:
                messagebox.showerror("Gagal Import", str(e))

    def action_export_host(self):
        if not self.selected_node_id:
            messagebox.showwarning("Pilih Berkas", "Pilih berkas terlebih dahulu!")
            return
        node = self.vfs.get_node(self.selected_node_id)
        if not node or node["node_type"] != "file":
            return
        p = filedialog.asksaveasfilename(initialfile=node["name"])
        if p:
            with open(p, "wb") as f:
                f.write(node["content"] or b"")
            messagebox.showinfo("Export Berhasil", f"Berkas disimpan ke:\n{p}")

    def action_save_editor(self):
        if not self.selected_node_id:
            messagebox.showwarning("Pilih Berkas", "Pilih berkas terlebih dahulu!")
            return
        node = self.vfs.get_node(self.selected_node_id)
        if not node or node["node_type"] != "file":
            return
        raw_text = self.editor.get("1.0", "end-1c")
        if raw_text.startswith("[BERKAS BINER -"):
            messagebox.showwarning("Berkas Biner", "Berkas biner tidak dapat diedit lewat editor teks.")
            return
        try:
            self.vfs.create_or_update_file(node["name"], raw_text.encode("utf-8"))
            self.refresh_all()
            updated = self.vfs.get_node(self.selected_node_id)
            if updated:
                self.on_click_node(updated)
            messagebox.showinfo("Tersimpan", "Perubahan disimpan & versi lama otomatis masuk ke tab Snapshot!")
        except Exception as e:
            messagebox.showerror("Gagal Simpan", str(e))

    def action_delete(self):
        if not self.selected_node_id:
            messagebox.showwarning("Pilih Item", "Pilih berkas yang ingin dihapus!")
            return
        self.vfs.move_to_trash(self.selected_node_id)
        self.selected_node_id = None
        self.editor.delete("1.0", "end")
        self.lbl_meta.configure(text="Item dipindahkan ke tab Recycle Bin.")
        self.refresh_all()


if __name__ == "__main__":
    app = VFSApp()
    app.mainloop()
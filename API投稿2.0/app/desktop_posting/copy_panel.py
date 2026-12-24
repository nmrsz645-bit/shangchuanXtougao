"""Per-plan controls and a read-only progress view with per-job pause."""

from datetime import datetime
import sqlite3
import tkinter as tk
from tkinter import messagebox, ttk

from .copy_service import BATCH_SIZE
from .copy_store import QR_WAIT_MINUTES, copy_count


class CopyPanel:
    PAGE_SIZE = 100

    def __init__(self, parent, store):
        self.store = store
        self.plan_id = None
        self.saved_target = 0
        self.enabled = tk.BooleanVar(parent, False)
        self.count = tk.StringVar(parent, "10")
        self.summary = tk.StringVar(parent, "已关闭，不查码、不复制")
        self.last_rows = None
        self.rows = {}
        self.page = 0
        bar = ttk.Frame(parent)
        bar.pack(fill="x", padx=10, pady=(0, 4))
        self.switch = ttk.Checkbutton(bar, text="出码后复制到原项目", variable=self.enabled,
                                      command=self._toggle)
        self.switch.pack(side="left")
        ttk.Label(bar, text="每条额外复制").pack(side="left", padx=(12, 4))
        self.count_entry = ttk.Entry(bar, textvariable=self.count, width=7, state="disabled")
        self.count_entry.pack(side="left")
        self.save_button = ttk.Button(bar, text="保存复制设置", state="disabled", command=self.save)
        self.save_button.pack(side="left", padx=8)
        ttk.Label(bar, textvariable=self.summary).pack(side="left")
        ttk.Label(parent, text=f"{QR_WAIT_MINUTES} 分钟未出码自动跳过。每批最多 10 个。副本默认开启，可能产生广告费。",
                  foreground="#92400e").pack(anchor="w", padx=12, pady=(0, 6))

    def select_plan(self, plan_id):
        if self.plan_id == plan_id:
            return
        self.plan_id = plan_id
        self.page = 0
        enabled, count = self.store.copy_settings(plan_id) if plan_id else (False, 10)
        self.count.set(str(count))
        self.enabled.set(enabled)
        self._editable(enabled)
        self._describe(count if enabled else 0)
        self.last_rows = None

    def _editable(self, enabled):
        for widget in (self.count_entry, self.save_button):
            widget.configure(state="normal" if enabled else "disabled")

    def _describe(self, target):
        self.saved_target = target
        if not target:
            self.summary.set("已关闭，不查码、不复制")
            return
        batches = (target + BATCH_SIZE - 1) // BATCH_SIZE
        self.summary.set(f"已启用 · 新投稿每条加 {target} 个，分 {batches} 批")

    def _toggle(self):
        if not self.plan_id:
            self.enabled.set(False)
            messagebox.showerror("无法设置", "请先创建或选择投稿方案")
        elif not self.enabled.get():
            self.save()
        else:
            self._editable(True)
            self.summary.set("尚未开启，保存后启用并继续未完成的任务")

    def save(self):
        if not self.plan_id:
            return messagebox.showerror("无法设置", "请先创建或选择投稿方案")
        try:
            target = copy_count(self.count.get()) if self.enabled.get() else 0
            self.store.set_copy_settings(self.plan_id, enabled=self.enabled.get(), count=target)
        except ValueError as exc:
            return messagebox.showerror("数量无效", str(exc))
        except sqlite3.Error:
            # Never show a disabled switch if the request to turn it off failed.
            self.enabled.set(bool(self.saved_target))
            self._editable(bool(self.saved_target))
            self._describe(self.saved_target)
            return messagebox.showerror("复制设置未保存", "数据库暂时无法写入，原设置仍生效。请先停止投稿，再重试。")
        self._editable(self.enabled.get())
        if not target:
            self.count.set(str(self.store.copy_settings(self.plan_id)[1]))
        self._describe(target)
        self.last_rows = None

    def add_tab(self, tabs):
        tab = ttk.Frame(tabs)
        tabs.add(tab, text="复制进度")
        self.banner = tk.StringVar(tab)
        self.details = tk.StringVar(tab)
        top = ttk.Frame(tab)
        top.pack(fill="x", padx=10, pady=8)
        ttk.Label(top, textvariable=self.banner).pack(side="left")
        ttk.Button(top, text="下一页", width=7, command=lambda: self._page(1)).pack(side="right")
        self.page_label = ttk.Label(top)
        self.page_label.pack(side="right", padx=5)
        ttk.Button(top, text="上一页", width=7, command=lambda: self._page(-1)).pack(side="right")
        row = ttk.Frame(tab)
        row.pack(fill="x", padx=10, pady=(0, 8))
        ttk.Button(row, text="暂停选中任务", command=lambda: self._pause(True)).pack(side="left")
        ttk.Button(row, text="继续选中任务", command=lambda: self._pause(False)).pack(side="left", padx=6)
        ttk.Label(row, text="停止投稿会同时暂停复制。修改数量只影响之后的新投稿。").pack(side="left")
        box = ttk.Frame(tab)
        box.pack(fill="both", expand=True, padx=10)
        self.tree = ttk.Treeview(box, columns=("name", "project", "count", "batch", "state"),
                                 show="headings", selectmode="browse")
        for key, title, width in (("name", "原单元", 200), ("project", "原项目", 135),
                                  ("count", "已核验 / 目标", 90), ("batch", "已完成批数", 85),
                                  ("state", "当前状态", 255)):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w" if key in ("state", "name") else "center")
        scroll = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda _: self._show_details())
        ttk.Label(tab, textvariable=self.details, wraplength=760, justify="left").pack(
            fill="x", padx=10, pady=8)

    def _page(self, delta):
        self.page += delta
        self.refresh(self.running)
        self.tree.yview_moveto(0)

    def _pause(self, paused):
        selected = self.tree.selection()
        if selected:
            job = self.rows[selected[0]]
            if job["stage"] == "skipped":
                return messagebox.showinfo("该单元已跳过", job["note"] + "，不会补复制。")
            if job["stage"] in ("starting", "blocked") and not paused:
                return messagebox.showinfo("需要先核对", job["note"])
            if job["plan_id"] == self.plan_id and job["verified"] < job["target"]:
                self.store.set_copy_paused(job["id"], paused)
                self.last_rows = None
                self.refresh(self.running)

    def _show_details(self):
        selected = self.tree.selection()
        job = self.rows.get(selected[0]) if selected else None
        if not job:
            self.details.set("选中一行可查看原单元 ID 和待核对的副本名称。")
            return
        detail = f"账户 {job['advertiser_id']}  ·  项目 {job['project_id']}  ·  原单元 {job['source_id'] or '待核对'}"
        if job["qr_deadline_at"] and not job["fingerprint"] and job["stage"] not in ("blocked", "skipped"):
            deadline = datetime.fromtimestamp(job["qr_deadline_at"]).strftime("%Y-%m-%d %H:%M:%S")
            detail += f"\n等待二维码至 {deadline}，超时自动跳过。"
        if job["pending_name"]:
            detail += f"\n待核对副本 {job['pending_name']}  ·  ID {job['pending_id'] or '暂无回执'}"
        if job["source_id"] and job["receipt_key"]:
            detail += "\n原单元已创建，待确认飞书回写。"
        self.details.set(detail + "\n" + job["note"])

    def refresh(self, running):
        self.running = running
        total_jobs, total_verified = self.store.copy_totals(self.plan_id) if self.plan_id else (0, 0)
        pages = max(1, (total_jobs + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = min(max(0, self.page), pages - 1)
        jobs = self.store.copy_jobs(self.plan_id, limit=self.PAGE_SIZE,
                                    offset=self.page * self.PAGE_SIZE) if total_jobs else []
        target = self.store.copy_target(self.plan_id) if self.plan_id else 0
        current = (self.plan_id, running, target, self.page, total_jobs, total_verified, jobs)
        if self.last_rows == current:
            return
        self.last_rows = current
        plan = self.store.plan_name(self.plan_id) if self.plan_id else "未选择"
        mode = "已关闭" if not target else ("运行中" if running else "等待启动投稿")
        self.banner.set(f"方案 {plan}  ·  自动复制{mode}  ·  原单元 {total_jobs} 条  ·  已核验副本 {total_verified} 个")
        self.page_label.configure(text=f"{self.page + 1} / {pages}")
        selected = self.tree.selection()
        scroll = self.tree.yview()[0]
        self.tree.delete(*self.tree.get_children())
        self.rows = {str(job["id"]): job for job in jobs}
        for key, job in self.rows.items():
            done, total = job["verified"], job["target"]
            batches = (total + BATCH_SIZE - 1) // BATCH_SIZE
            completed = batches if done == total else done // BATCH_SIZE
            status = job["note"]
            if done < total and job["stage"] not in ("blocked", "starting", "skipped"):
                if not job["in_plan"]:
                    status = "原项目已移出方案"
                elif job["paused"] or not target or not running:
                    status = "已暂停 · " + status
            self.tree.insert("", "end", iid=key, values=(
                job["source_name"], job["project_name"], f"{done} / {total}",
                f"{completed} / {batches}", status,
            ))
        if selected and selected[0] in self.rows:
            self.tree.selection_set(selected[0])
        self.tree.yview_moveto(scroll)
        self._show_details()

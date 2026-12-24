import threading
import time
from pathlib import Path
from .copy_api import CopyAPI
from .copy_service import check_copy_qr, process_copy_batch
from .run_once import run_once
from .runtime_log import get_logger
from .storage import StateStore


class PostingWorker:
    def __init__(self, base_dir, on_event=None):
        self.base_dir = Path(base_dir); self.on_event = on_event or (lambda _: None); self.stop_event = threading.Event(); self.thread = None; self.logger = get_logger(self.base_dir)

    def start(self):
        if self.thread and self.thread.is_alive(): return
        self.stop_event.clear(); self.thread = threading.Thread(target=self._run, daemon=True); self.thread.start()

    def stop(self): self.stop_event.set()

    def _run(self):
        self.logger.info("worker_started")
        store = StateStore(self.base_dir)
        store.initialize()
        threads = []
        try:
            for name, target in (("posting-qr", self._run_qr_checks), ("posting-copies", self._run_copies)):
                thread = threading.Thread(name=name, target=target, args=(store,), daemon=True)
                thread.start()
                threads.append(thread)
            self._run_originals(store)
        finally:
            self.stop_event.set()
            for thread in threads:
                thread.join()
            self.logger.info("worker_stopped")

    def _run_qr_checks(self, store):
        self._copy_loop(store, qr_only=True)

    def _run_copies(self, store):
        self._copy_loop(store, qr_only=False)

    def _copy_loop(self, store, *, qr_only):
        # Keep exactly one paid writer. Checking another original must not
        # wait for a batch, a quota pause or a slow creation request.
        process = check_copy_qr if qr_only else process_copy_batch
        while not self.stop_event.is_set():
            delay = 1 if qr_only else 3
            try:
                job = store.next_copy_job(qr_only=qr_only)
                if job:
                    api = CopyAPI(self.base_dir, job["advertiser_id"], job["project_id"])
                    result = process(store, job, api, self.stop_event)
                    if result == "limited":
                        delay = 60
                    if result in ("done", "batch", "changed", "conflict", "denied", "rejected", "limited"):
                        self.logger.info("copy_job=%s result=%s", job["id"], result)
                        if not self.stop_event.is_set():
                            status = {"done": "全部核验完成", "batch": "已核验一批", "limited": "平台限流，稍后继续"}
                            self.on_event(f"复制 · {job['source_name']} · {status.get(result, '请查看复制进度')}")
            except Exception as exc:
                self.logger.warning("copy_worker_error=%s", type(exc).__name__)
                delay = 30
            self.stop_event.wait(delay)

    def _run_originals(self, store):
        # Back off only the failed write-back. Other originals can still
        # proceed if the sheet permits claiming and sealing their own rows.
        deferred = {}
        while not self.stop_event.is_set():
            try:
                result = run_once(self.base_dir, deferred=deferred)
                self.logger.info("worker_result=%s", result)
            except Exception as exc:
                result = "worker_error:" + str(exc)
                self.logger.exception("worker_error")
            self.on_event(result)
            if result in ("no_task", "all_projects_full", "no_active_plan"):
                delay = 30
                speed = "idle"
            else:
                plan_id = int(store.get_state("active_plan_id", "0") or 0)
                speed = store.plan_speed(plan_id) if plan_id else "fast"
                delay = 60 if speed == "slow" else 3
            store.set_states({
                "runtime_posting_speed": speed,
                "runtime_next_task_at": str(int(time.time()) + delay),
            })
            self.stop_event.wait(delay)

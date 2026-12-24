"""Durable per-original receipts and a separate ledger for extra promotions."""

from contextlib import closing, contextmanager
import sqlite3


QR_WAIT_MINUTES = 10
QR_WAIT_SECONDS = QR_WAIT_MINUTES * 60
QR_TIMEOUT_NOTE = f"已跳过 · {QR_WAIT_MINUTES} 分钟内未检测到二维码"

COPY_SCHEMA = """
CREATE TABLE IF NOT EXISTS copy_jobs (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL,
    quota_project_id TEXT NOT NULL,
    advertiser_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_name TEXT NOT NULL,
    source_id TEXT,
    source_name TEXT NOT NULL,
    video_id TEXT NOT NULL,
    target INTEGER NOT NULL CHECK(target > 0),
    verified INTEGER NOT NULL DEFAULT 0 CHECK(verified BETWEEN 0 AND target),
    receipt_key TEXT UNIQUE,
    posted_at TEXT NOT NULL DEFAULT '',
    qr_deadline_at INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT 'starting',
    note TEXT NOT NULL DEFAULT '',
    paused INTEGER NOT NULL DEFAULT 0,
    due_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(advertiser_id, source_id)
);
CREATE INDEX IF NOT EXISTS copy_due ON copy_jobs(plan_id, due_at, id)
    WHERE verified < target AND source_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS original_receipts (
    receipt_key TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    advertiser_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_name TEXT NOT NULL,
    job_id INTEGER UNIQUE,
    source_id TEXT,
    posted_at TEXT NOT NULL DEFAULT '',
    written INTEGER NOT NULL DEFAULT 0,
    UNIQUE(advertiser_id, source_id)
);
CREATE INDEX IF NOT EXISTS original_unwritten ON original_receipts(claim_id)
    WHERE written=0 AND source_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS copy_items (
    job_id INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    advertiser_id TEXT NOT NULL,
    name TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    promotion_id TEXT,
    state TEXT NOT NULL,
    PRIMARY KEY(job_id, ordinal),
    UNIQUE(advertiser_id, promotion_id)
);
"""

# The plan entry may point to a previous suffix. Only its membership is
# checked here. All API calls must use copy_jobs.project_id, never that entry.
_ACTIVE = """
    j.plan_id=(SELECT value FROM runtime_state WHERE key='active_plan_id')
    AND EXISTS (SELECT 1 FROM runtime_state
                WHERE key='plan_copy_enabled_' || j.plan_id AND value='1')
    AND EXISTS (SELECT 1 FROM runtime_state
                WHERE key='plan_copy_count_' || j.plan_id AND CAST(value AS INTEGER)>0)
    AND EXISTS (SELECT 1 FROM plan_entries e WHERE e.plan_id=j.plan_id
                AND e.advertiser_id=j.advertiser_id AND e.project_id=j.quota_project_id AND e.enabled=1)
    AND j.paused=0 AND j.source_id IS NOT NULL AND j.verified<j.target
    AND j.stage NOT IN ('blocked','done','skipped')
    AND (j.fingerprint!='' OR j.qr_deadline_at>unixepoch())
"""

_WAITING_QR = """
    source_id IS NOT NULL AND fingerprint='' AND verified=0
    AND stage NOT IN ('blocked','done','skipped')
"""


def initialize_copy_deadlines(db):
    # Older development builds only stored the original's local posting time.
    # Preserve that start time. Never grant another ten minutes on restart.
    if "qr_deadline_at" not in {row[1] for row in db.execute("PRAGMA table_info(copy_jobs)")}:
        db.execute("ALTER TABLE copy_jobs ADD COLUMN qr_deadline_at INTEGER NOT NULL DEFAULT 0")
        db.execute(f"""
            UPDATE copy_jobs SET qr_deadline_at=coalesce(unixepoch(posted_at,'utc'),0)+?
            WHERE {_WAITING_QR}
        """, (QR_WAIT_SECONDS,))
    db.execute(f"CREATE INDEX IF NOT EXISTS copy_qr_expiry ON copy_jobs(qr_deadline_at) WHERE {_WAITING_QR}")


def _skip_expired(db):
    # Expire pending jobs even when the next poll was delayed by a service
    # outage, a plan change, a pause or a program restart. Ready jobs are exempt.
    expired = f"{_WAITING_QR} AND qr_deadline_at<=unixepoch()"
    if db.execute(f"SELECT 1 FROM copy_jobs WHERE {expired} LIMIT 1").fetchone():
        db.execute(f"""
            UPDATE copy_jobs SET stage='skipped', note=?, paused=0, updated_at=unixepoch()
            WHERE {expired}
        """, (QR_TIMEOUT_NOTE,))


def copy_count(value):
    text = str(value).strip()
    if not text.isdecimal() or len(text) > 19 or not 1 <= int(text) <= 2**63 - 1:
        raise ValueError("请填写要额外复制的正整数，例如 60。")
    return int(text)


class CopyStore:
    @contextmanager
    def _copy_db(self, *, lock=False):
        with closing(self._connect()) as db, db:
            db.row_factory = sqlite3.Row
            if lock:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def copy_settings(self, plan_id):
        # A remembered quantity alone is never permission to create paid units.
        switch, count = f"plan_copy_enabled_{int(plan_id)}", f"plan_copy_count_{int(plan_id)}"
        with self._copy_db() as db:
            values = dict(db.execute("SELECT key,value FROM runtime_state WHERE key IN (?,?)", (switch, count)))
        try:
            quantity = copy_count(values.get(count))
        except ValueError:
            return False, 10
        return values.get(switch) == "1", quantity

    def copy_target(self, plan_id):
        enabled, quantity = self.copy_settings(plan_id)
        return quantity if enabled else 0

    def set_copy_settings(self, plan_id, *, enabled, count=None):
        values = {f"plan_copy_enabled_{int(plan_id)}": "1" if enabled else "0"}
        if enabled:
            values[f"plan_copy_count_{int(plan_id)}"] = copy_count(count)
        self.set_states(values)

    def begin_copy_source(self, receipt_key, plan_id, quota_project_id, advertiser_id, project,
                          source_name, video_id, target):
        with self._copy_db() as db:
            return self._insert_copy_job(db, receipt_key, plan_id, quota_project_id, advertiser_id,
                                         project, source_name, video_id, target)

    @staticmethod
    def _insert_copy_job(db, receipt_key, plan_id, quota_project_id, advertiser_id, project,
                         source_name, video_id, target):
        return db.execute("""
            INSERT INTO copy_jobs(receipt_key,plan_id,quota_project_id,advertiser_id,
                project_id,project_name,source_name,video_id,target,note)
            VALUES(?,?,?,?,?,?,?,?,?,?)
        """, (receipt_key, plan_id, str(quota_project_id), str(advertiser_id),
              str(project["project_id"]), project.get("name") or str(project["project_id"]),
              source_name, str(video_id), copy_count(target), "原单元待确认，未出码不复制")).lastrowid

    def begin_original(self, key, claim_id, plan_id, quota_project_id, advertiser_id, project,
                       source_name, video_id, target):
        # The unique key guards a paid POST even when copying has never been enabled.
        with self._copy_db(lock=True) as db:
            job_id = None
            if target:
                job_id = self._insert_copy_job(db, key, plan_id, quota_project_id, advertiser_id,
                                               project, source_name, video_id, target)
            db.execute("""
                INSERT INTO original_receipts(receipt_key,claim_id,advertiser_id,project_id,project_name,job_id)
                VALUES(?,?,?,?,?,?)
            """, (key, claim_id, str(advertiser_id), str(project["project_id"]),
                  project.get("name") or str(project["project_id"]), job_id))
            return job_id

    def original_receipt(self, key):
        with self._copy_db() as db:
            row = db.execute("SELECT * FROM original_receipts WHERE receipt_key=?", (key,)).fetchone()
            if row:
                return dict(row)
            # Pre-upgrade builds only had a pending receipt on enabled copy jobs.
            row = db.execute("""
                SELECT id AS job_id, advertiser_id, project_id, project_name, source_id, posted_at,
                       '' AS claim_id, 0 AS written FROM copy_jobs WHERE receipt_key=?
            """, (key,)).fetchone()
            return dict(row) if row else None

    def accept_original(self, key, claim_id, source_id, name, posted_at):
        from .copy_api import promotion_id

        source_id = promotion_id(source_id)
        with self._copy_db(lock=True) as db:
            row = db.execute("""
                SELECT job_id FROM original_receipts
                WHERE receipt_key=? AND claim_id=? AND source_id IS NULL
            """, (key, claim_id)).fetchone()
            if not row:
                raise ValueError("原单元与本机领取记录不一致")
            if row["job_id"]:
                self._accept_source(db, row["job_id"], source_id, name, posted_at)
            db.execute("UPDATE original_receipts SET source_id=?,posted_at=? WHERE receipt_key=?",
                       (source_id, posted_at, key))

    def reject_original(self, key, claim_id):
        # Only a definitive refusal or a cancellation *before* sending permits a retry.
        with self._copy_db(lock=True) as db:
            changed = db.execute("""
                DELETE FROM original_receipts
                WHERE receipt_key=? AND claim_id=? AND source_id IS NULL
            """, (key, claim_id)).rowcount
            if changed:
                db.execute("""UPDATE copy_jobs SET receipt_key=NULL, stage='declined'
                              WHERE receipt_key=? AND source_id IS NULL""", (key,))

    def finish_original(self, key, source_id):
        with self._copy_db(lock=True) as db:
            db.execute("UPDATE original_receipts SET written=1 WHERE receipt_key=? AND source_id=?",
                       (key, source_id))
            db.execute("UPDATE copy_jobs SET receipt_key=NULL WHERE receipt_key=? AND source_id=?",
                       (key, source_id))

    def unwritten_originals(self):
        with self._copy_db() as db:
            return {row["claim_id"]: dict(row) for row in db.execute("""
                SELECT claim_id,receipt_key,source_id,posted_at FROM original_receipts
                WHERE written=0 AND source_id IS NOT NULL
            """)}

    def accept_copy_source(self, job_id, source_id, source_name, posted_at):
        with self._copy_db(lock=True) as db:
            self._accept_source(db, job_id, source_id, source_name, posted_at)

    @staticmethod
    def _accept_source(db, job_id, source_id, source_name, posted_at):
        if db.execute("SELECT 1 FROM copy_items WHERE promotion_id=?", (str(source_id),)).fetchone():
            raise ValueError("禁止将副本作为原单元")
        enabled = db.execute("""
            SELECT 1 FROM copy_jobs j JOIN runtime_state r ON r.key='plan_copy_enabled_' || j.plan_id
            WHERE j.id=? AND r.value='1'
        """, (job_id,)).fetchone()
        stage, note = (("qr", "等待原单元二维码") if enabled
                       else ("skipped", "已跳过 · 原单元创建成功时复制开关已关闭"))
        changed = db.execute("""
            UPDATE copy_jobs SET source_id=?, source_name=?, posted_at=?, stage=?, note=?,
                qr_deadline_at=unixepoch()+?, due_at=unixepoch(), updated_at=unixepoch()
            WHERE id=? AND stage='starting'
        """, (str(source_id), source_name, posted_at, stage, note, QR_WAIT_SECONDS, job_id)).rowcount
        if changed != 1:
            raise ValueError("复制任务已发生变化")

    def pending_copy_receipt(self, receipt_key):
        with self._copy_db() as db:
            row = db.execute("SELECT * FROM copy_jobs WHERE receipt_key=?", (receipt_key,)).fetchone()
            return dict(row) if row else None

    def finish_copy_receipt(self, job_id):
        """Called only after a successful Feishu write or a definitive rejection."""
        with self._copy_db() as db:
            db.execute("""
                UPDATE copy_jobs SET receipt_key=NULL,
                    stage=CASE WHEN source_id IS NULL THEN 'declined' ELSE stage END WHERE id=?
            """, (job_id,))

    def copy_totals(self, plan_id):
        with self._copy_db() as db:
            return tuple(db.execute("""
                SELECT count(*), coalesce(sum(verified),0) FROM copy_jobs
                WHERE plan_id=? AND stage!='declined'
            """, (plan_id,)).fetchone())

    def copy_jobs(self, plan_id, *, limit=-1, offset=0):
        with self._copy_db() as db:
            _skip_expired(db)
            return [dict(row) for row in db.execute("""
                SELECT j.*, i.name AS pending_name, i.promotion_id AS pending_id,
                    EXISTS (SELECT 1 FROM plan_entries e WHERE e.plan_id=j.plan_id
                    AND e.advertiser_id=j.advertiser_id AND e.project_id=j.quota_project_id AND e.enabled=1) AS in_plan
                FROM copy_jobs j LEFT JOIN copy_items i ON i.job_id=j.id
                    AND i.ordinal=j.verified+1 AND i.state IN ('sending','identified')
                WHERE j.plan_id=? AND j.stage!='declined'
                ORDER BY (j.verified<j.target AND j.stage!='skipped') DESC, j.id DESC LIMIT ? OFFSET ?
            """, (plan_id, limit, offset))]

    def next_copy_job(self, *, qr_only=None):
        # A single worker owns each phase. Ready jobs no longer compete with
        # newly created originals for the time available to detect a QR code.
        phase = {None: "", True: "AND j.fingerprint=''", False: "AND j.fingerprint!=''"}[qr_only]
        with self._copy_db() as db:
            _skip_expired(db)
            row = db.execute(f"""
                SELECT j.* FROM copy_jobs j WHERE {_ACTIVE} {phase} AND j.due_at<=unixepoch()
                ORDER BY j.due_at, j.id LIMIT 1
            """).fetchone()
            return dict(row) if row else None

    def copy_inactive_reason(self, job_id):
        with self._copy_db() as db:
            _skip_expired(db)
            row = db.execute(f"SELECT j.stage, ({_ACTIVE}) FROM copy_jobs j WHERE j.id=?", (job_id,)).fetchone()
            if row and row[0] == "skipped":
                return "skipped"
            return None if row and row[1] else "paused"

    def set_copy_paused(self, job_id, paused):
        with self._copy_db() as db:
            db.execute("UPDATE copy_jobs SET paused=?, due_at=0 WHERE id=? AND stage NOT IN ('done','skipped')",
                       (int(paused), job_id))

    def set_copy_stage(self, job_id, stage, note, delay=0):
        with self._copy_db() as db:
            _skip_expired(db)
            # A 15s poll at 9:50 would otherwise schedule the next check at
            # 10:05. Don't extend the deadline or shorten a rate-limit delay.
            db.execute("""
                UPDATE copy_jobs SET stage=:stage, note=:note, updated_at=unixepoch(),
                    due_at=CASE WHEN :stage='qr' AND fingerprint=''
                        THEN min(unixepoch()+:delay, max(unixepoch()+1, qr_deadline_at-3))
                        ELSE unixepoch()+:delay END
                WHERE id=:id AND stage NOT IN ('done','blocked','skipped')
            """, {"stage": stage, "note": note, "delay": delay, "id": job_id})

    def record_copy_qr(self, job_id, fingerprint):
        with self._copy_db() as db:
            return db.execute(f"""
                UPDATE copy_jobs AS j SET fingerprint=?, stage='ready', note='原单元已出码'
                WHERE j.id=? AND (j.fingerprint='' OR j.fingerprint=?) AND {_ACTIVE}
            """, (fingerprint, job_id, fingerprint)).rowcount == 1

    def pending_copy_item(self, job_id):
        with self._copy_db() as db:
            row = db.execute("""
                SELECT * FROM copy_items WHERE job_id=? AND state IN ('sending','identified')
            """, (job_id,)).fetchone()
            return dict(row) if row else None

    def used_copy_names(self, job_id):
        with self._copy_db() as db:
            return {row[0] for row in db.execute(
                "SELECT name FROM copy_items WHERE job_id=? AND state IN ('verified','duplicate')", (job_id,)
            )}

    def reserve_copy_item(self, job, ordinal, name):
        # Commit before the POST. A crash from this point onwards permits
        # reconciliation only, not another POST for this ordinal.
        with self._copy_db(lock=True) as db:
            if not db.execute(f"""
                SELECT 1 FROM copy_jobs j WHERE j.id=? AND j.verified=? AND j.fingerprint!=''
                AND {_ACTIVE}
            """, (job["id"], ordinal - 1)).fetchone():
                return False
            cursor = db.execute("""
                INSERT INTO copy_items(job_id,ordinal,advertiser_id,name,sent_at,state)
                VALUES(?,?,?,?,unixepoch(),'sending')
                ON CONFLICT(job_id,ordinal) DO UPDATE SET name=excluded.name,
                sent_at=excluded.sent_at, state='sending' WHERE copy_items.state IN ('declined','duplicate')
            """, (job["id"], ordinal, job["advertiser_id"], name))
            if cursor.rowcount:
                db.execute("UPDATE copy_jobs SET stage='sending', note=? WHERE id=?",
                           (f"第 {ordinal} 个副本待核验", job["id"]))
            return cursor.rowcount == 1

    def decline_copy_item(self, job_id, ordinal, *, duplicate=False):
        with self._copy_db() as db:
            db.execute("""
                UPDATE copy_items SET state=? WHERE job_id=? AND ordinal=? AND state='sending'
            """, ("duplicate" if duplicate else "declined", job_id, ordinal))

    def identify_copy_item(self, job_id, ordinal, promotion_id):
        with self._copy_db(lock=True) as db:
            if db.execute("SELECT 1 FROM copy_jobs WHERE source_id=?", (str(promotion_id),)).fetchone():
                raise ValueError("副本 ID 与原单元冲突")
            db.execute("""
                UPDATE copy_items SET promotion_id=?, state='identified'
                WHERE job_id=? AND ordinal=? AND state='sending'
            """, (str(promotion_id), job_id, ordinal))

    def verify_copy_item(self, job_id, ordinal, promotion_id):
        with self._copy_db(lock=True) as db:
            changed = db.execute("""
                UPDATE copy_items SET state='verified' WHERE job_id=? AND ordinal=?
                    AND promotion_id=? AND state='identified'
            """, (job_id, ordinal, str(promotion_id))).rowcount
            if changed != 1:
                return False
            db.execute("""
                UPDATE copy_jobs SET verified=?, stage=CASE WHEN target=? THEN 'done' ELSE 'ready' END,
                note=CASE WHEN target=? THEN '副本均已核验' ELSE '已核验，等待继续' END,
                updated_at=unixepoch() WHERE id=? AND verified=?
            """, (ordinal, ordinal, ordinal, job_id, ordinal - 1))
            return True

from datetime import date, datetime, timedelta
from pathlib import Path
import time

from .copy_api import CreateRejected, CreateUncertain, create_once, promotion_id
from .feishu_client import mark_row_green
from .microapp_link import generate
from .plans import available_entries, sync_auto_proxy_plan
from .posting_service import cover_id, parse_program_fields, posted_time, select_material
from .qianchuan_client import build_promotion_body, choose_compatible_template, list_projects, list_promotions, project_base_name, refresh_if_needed, resolve_latest_project, search_materials
from .queue_service import (
    ClaimLost, check_lease, check_submission, claim_next_task, prepare_submission, receipt_key,
    release_task, share_receipt, write_posted,
)
from .settings import load_settings
from .storage import StateStore


def should_unlock_target_for_capacity_limit(error):
    message = str(error or "")
    return "count exceeds 100" in message.lower() or "单个项目下单元数量超过限制" in message


def is_duplicate_promotion_name_error(error):
    message = str(error or "")
    lowered = message.lower()
    # This function is only used around the create-promotion request.  The
    # platform has returned several Chinese and English wordings over time,
    # so accept every explicit duplicate-name response instead of depending
    # on one exact error sentence.
    return (
        "名称重复" in message
        or "名称已存在" in message
        or "name duplicate" in lowered
        or "duplicate name" in lowered
        or ("promotion" in lowered and "name" in lowered and "duplicate" in lowered)
    )


def promotion_name(base_name, suffix):
    return str(base_name) if int(suffix) <= 0 else f"{base_name}{int(suffix)}"


def create_with_unique_name(access_token, base_body, base_name, start_suffix, on_duplicate, create_func=create_once, sleep_func=time.sleep, max_attempts=50):
    next_suffix = int(start_suffix)
    for attempt in range(max_attempts):
        suffix = int(start_suffix) + attempt
        body = dict(base_body)
        body["name"] = promotion_name(base_name, suffix)
        try:
            return create_func(access_token, body), suffix
        except Exception as exc:
            if isinstance(exc, (CreateUncertain, ClaimLost)) or not is_duplicate_promotion_name_error(exc):
                raise
            next_suffix = suffix + 1
            on_duplicate(next_suffix)
            if attempt + 1 < max_attempts:
                sleep_func(2)
    return None, next_suffix


def newer_suffix_project(projects, current_project):
    latest = resolve_latest_project(projects, project_base_name(current_project.get("name")))
    if latest and str(latest.get("project_id") or latest.get("id")) != str(current_project.get("project_id") or current_project.get("id")):
        return latest
    return None


def set_runtime_activity(store, status, book="", advertiser_id="", project_name="", project_id="", result=""):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    values = {
        "runtime_current_status": status,
        "runtime_current_book": book,
        "runtime_current_advertiser_id": advertiser_id,
        "runtime_current_project": project_name,
        "runtime_current_project_id": project_id,
        "runtime_updated_at": now,
    }
    if result:
        values.update({
            "runtime_last_result": result,
            "runtime_last_book": book,
            "runtime_last_advertiser_id": advertiser_id,
            "runtime_last_project": project_name,
            "runtime_last_project_id": project_id,
            "runtime_last_updated_at": now,
        })
    store.set_states(values)


def finish_runtime_activity(store, book, advertiser_id, project, result):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store.set_states({
        "runtime_current_status": "idle",
        "runtime_current_book": "",
        "runtime_current_advertiser_id": "",
        "runtime_current_project": "",
        "runtime_current_project_id": "",
        "runtime_updated_at": now,
        "runtime_last_result": result,
        "runtime_last_book": book,
        "runtime_last_advertiser_id": advertiser_id,
        "runtime_last_project": str(project.get("name") or project.get("project_id") or "") if project else "",
        "runtime_last_project_id": str(project.get("project_id") or "") if project else "",
        "runtime_last_updated_at": now,
    })


def choose_compatible_target(entries, access_token, start_param, list_projects_func=list_projects, list_promotions_func=list_promotions, configured_app_id=""):
    project_cache = {}
    for entry in entries:
        advertiser_id = entry.project.advertiser_id
        projects = project_cache.get(advertiser_id)
        if projects is None:
            projects = list_projects_func(access_token, advertiser_id)
            project_cache[advertiser_id] = projects
        project = resolve_latest_project(projects, project_base_name(entry.project.project_name))
        if not project:
            continue
        templates = list_promotions_func(access_token, advertiser_id, project["project_id"])
        template = choose_compatible_template(templates, start_param, configured_app_id)
        if template:
            return entry, project, template
    return None


def choose_locked_target(locked_target, access_token, start_param, list_projects_func=list_projects, list_promotions_func=list_promotions, configured_app_id=""):
    advertiser_id = locked_target["advertiser_id"]
    projects = list_projects_func(access_token, advertiser_id)
    project = resolve_latest_project(projects, project_base_name(locked_target.get("project_name") or ""))
    if not project:
        return None
    project_id = str(project.get("project_id") or project.get("id") or "")
    template = choose_compatible_template(list_promotions_func(access_token, advertiser_id, project_id), start_param, configured_app_id)
    return (project, template) if template else None


def _write_original_result(store, settings, task, advertiser_id, project, source_id, timestamp, deferred):
    source_id = promotion_id(source_id)
    key = receipt_key(settings, task)
    try:
        marker = share_receipt(settings, task, source_id, timestamp)
        write_posted(settings, task, marker, {
            "投稿状态": "已投稿", "投稿成功数量": "1", "投稿时间": timestamp, "失败原因": "",
        })
    except Exception:
        # Never release an accepted original back into the creation queue.
        # If sharing the ID failed, only the PC with a durable local receipt
        # can finish this row. If it succeeded, another PC may also finish it.
        if deferred is not None:
            deferred[key] = time.monotonic() + 60
        result = "retry:原单元已创建，等待补写飞书"
        finish_runtime_activity(store, task["values"]["书名"], advertiser_id, project, result)
        return result
    store.finish_original(key, source_id)
    try:
        mark_row_green(settings, task["sheet_id"], task["headers"], task["row_number"])
    except Exception:
        pass
    result = "posted:" + source_id
    finish_runtime_activity(store, task["values"]["书名"], advertiser_id, project, result)
    return result


def _create_original(store, settings, task, plan_id, quota_project_id, advertiser_id,
                     project, access_token, body, book, suffix, lease):
    key = receipt_key(settings, task)
    copy_target = store.copy_target(plan_id)
    job_id = store.begin_original(
        key, lease, plan_id, quota_project_id, advertiser_id, project, promotion_name(book, suffix),
        body["promotion_materials"]["video_material_list"][0]["video_id"], copy_target,
    )

    def send(token, payload):
        # An explicit duplicate reply allows a new suffix, never a blind
        # resubmission after a transport error or an ambiguous response.
        check_submission(settings, task)
        data = create_once(token, payload)
        promotion_id(data.get("promotion_id") if isinstance(data, dict) else None)
        return data

    try:
        created, next_suffix = create_with_unique_name(
            access_token, body, book, suffix,
            lambda n: store.set_promotion_name_suffix(task["row_number"], book, n),
            create_func=send,
        )
        if created is None:  # exhausted explicit duplicate-name refusals
            store.reject_original(key, lease)
            return None, next_suffix
        unit_id = promotion_id(created.get("promotion_id") if isinstance(created, dict) else None)
        timestamp = posted_time(datetime.now())
        store.accept_original(key, lease, unit_id, promotion_name(book, next_suffix), timestamp)
        return unit_id, timestamp
    except (CreateRejected, ClaimLost):
        store.reject_original(key, lease)
        raise
    except Exception as exc:
        if job_id:
            store.set_copy_stage(job_id, "blocked", "原单元创建结果不明，请核对，未重发")
        if isinstance(exc, CreateUncertain):
            raise
        raise CreateUncertain("原单元结果未能确认，请人工核对，未重发") from None


def run_once(base_dir, book_name=None, *, deferred=None):
    base_dir = Path(base_dir); settings = load_settings(base_dir); store = StateStore(base_dir); store.initialize()
    plan_id = int(store.get_state("active_plan_id", "0") or 0)
    if not plan_id: return "no_active_plan"
    # The QR reader and copy writer rely on this refresh even during idle polls.
    token = refresh_if_needed(base_dir, settings)
    if deferred:
        now = time.monotonic()
        for key in list(deferred):
            if deferred[key] <= now:
                del deferred[key]
    task = claim_next_task(
        settings,
        book_name,
        lambda row_number, values: store.task_allowed_for_plan(row_number, values.get("书名", ""), plan_id),
        store=store, deferred=deferred,
    )
    if not task: return "no_task"
    values = task["values"]; book = values["书名"]
    target_label = ""
    locked_target = None
    reservation = None
    advertiser_id = ""
    project = None
    set_runtime_activity(store, "selecting_target", book)
    try:
        local = store.original_receipt(receipt_key(settings, task))
        receipt = task.get("recovery") or local
        if receipt:
            if local and receipt["source_id"] != local["source_id"]:
                raise ClaimLost("共享回执与本机记录不符，请人工核对")
            advertiser_id = (local or {}).get("advertiser_id", "")
            project = {"project_id": (local or {}).get("project_id", ""), "name": (local or {}).get("project_name", "")}
            if not receipt["source_id"]:
                raise CreateUncertain("上次原单元创建结果不明，请人工核对，未重复投稿")
            if not task.get("recovery"):
                prepare_submission(settings, task)
            return _write_original_result(store, settings, task, advertiser_id, project,
                                          receipt["source_id"], receipt["posted_at"], deferred)
        path, params = parse_program_fields(values.get("程序链接"), values.get("启动页"))
        locked_target = store.task_target(task["row_number"], book)
        if locked_target:
            locked = choose_locked_target(locked_target, token["access_token"], params, configured_app_id=settings.mini_program_app_id)
            if not locked: raise RuntimeError("原失败项目不存在、无权限或不再兼容该程序链接")
            project, template = locked
            advertiser_id = locked_target["advertiser_id"]
            quota_project_id = locked_target["quota_project_id"] or locked_target["project_id"]
        else:
            while True:
                quota_day = date.today()
                counter_date = quota_day.isoformat()
                sync_auto_proxy_plan(store, plan_id, counter_date)
                entries = available_entries(store, plan_id, counter_date)
                if date.today() != quota_day:
                    continue
                if not entries:
                    next_day = quota_day + timedelta(days=1)
                    release_task(settings, task, "所有项目今日额度已满", False, f"{next_day.isoformat()} 00:00:00")
                    finish_runtime_activity(store, book, "", None, "all_projects_full")
                    return "all_projects_full"
                target = choose_compatible_target(entries, token["access_token"], params, configured_app_id=settings.mini_program_app_id)
                if date.today() == quota_day:
                    break
            if not target: raise RuntimeError("没有与该程序链接兼容的项目模板")
            entry, project, template = target
            advertiser_id = entry.project.advertiser_id
            quota_project_id = entry.project.project_id
            template_id = str(template.get("promotion_id") or template.get("id") or "")
            reservation = (task["row_number"], book, plan_id, quota_project_id, counter_date,
                           advertiser_id, str(project["project_id"]), str(project.get("name") or ""), template_id)
        set_runtime_activity(store, "searching_material", book, advertiser_id, str(project.get("name") or project["project_id"]), str(project["project_id"]))
        target_label = f"失败项目：账户 {advertiser_id} / 项目 {project.get('name') or project['project_id']}"
        try:
            material = select_material(search_materials(token["access_token"], advertiser_id, book), book)
            if not material:
                raise RuntimeError("素材库未找到同名视频")
            material["video_cover_id"] = cover_id(material)
            body = build_promotion_body(
                template, advertiser_id, project["project_id"], book, values.get("标签", ""), material,
                path, params, generate(path, params, settings.mini_program_app_id), settings.mini_program_app_id,
            )
        except Exception:
            # Preserve the existing project reservation for a genuine material
            # failure, but don't charge a PC that has already lost the row.
            if reservation:
                check_lease(settings, task)
                store.reserve_task_target(*reservation)
            raise
        lease = prepare_submission(settings, task)
        if reservation:
            store.reserve_task_target(*reservation)
        set_runtime_activity(store, "creating_promotion", book, advertiser_id, str(project.get("name") or project["project_id"]), str(project["project_id"]))
        suffix = store.promotion_name_suffix(task["row_number"], book)
        source_id, timestamp = _create_original(store, settings, task, plan_id, quota_project_id,
                                                advertiser_id, project, token["access_token"], body, book, suffix, lease)
        if source_id is None:
            next_name_suffix = timestamp
            retry_time = (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
            reason = f"{target_label} | 单元名称连续重复，稍后从数字 {next_name_suffix} 继续"
            result = "retry_name_duplicate:" + reason
            finish_runtime_activity(store, book, advertiser_id, project, result)
            release_task(settings, task, reason, False, retry_time)
            return result
        return _write_original_result(store, settings, task, advertiser_id, project, source_id, timestamp, deferred)
    except ClaimLost as exc:
        result = "claim_lost:" + str(exc)
        finish_runtime_activity(store, book, advertiser_id, project, result)
        return result
    except CreateUncertain as exc:
        result = "terminal:" + str(exc)
        finish_runtime_activity(store, book, advertiser_id, project, result)
        release_task(settings, task, str(exc), True)
        return result
    except Exception as exc:
        reason = f"{target_label} | {exc}" if target_label else str(exc)
        reassign_to_newer_suffix = False
        if locked_target and should_unlock_target_for_capacity_limit(exc):
            newer_project = newer_suffix_project(list_projects(token["access_token"], advertiser_id), project)
            if newer_project:
                store.clear_task_target(task["row_number"])
                reassign_to_newer_suffix = True
        retry_at = int(datetime.now().timestamp()) + (0 if reassign_to_newer_suffix else 3600)
        attempts, terminal = store.record_failure(task["row_number"], book, reason, retry_at)
        retry_time = "" if terminal else (datetime.now() + timedelta(seconds=0 if reassign_to_newer_suffix else 3600)).strftime("%Y-%m-%d %H:%M:%S")
        result = ("terminal:" if terminal else "retry:") + reason
        finish_runtime_activity(store, book, advertiser_id, project, result)
        release_task(settings, task, reason, terminal, retry_time)
        return result

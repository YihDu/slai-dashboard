#!/usr/bin/env python3
"""SLAI SenseCore Multi-Account Operations Dashboard (stdlib-only, sco-control aligned)."""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import subprocess
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
INDEX_HTML = HERE / "index.html"
STATE_DIR = Path.home() / ".local" / "state" / "slai-dashboard"
WATCHLIST_FILE = STATE_DIR / "watchlist.json"
ALIASES_FILE = STATE_DIR / "aliases.json"

DEFAULT_WORKSPACE = os.environ.get("SLAI_WORKSPACE", "share-space")
DEFAULT_CLUSTERS = ["share-cluster", "debug-cluster"]
# Standard per-member quota on share-cluster (verified via SenseCore ACP)
MEMBER_QUOTA = {"gpu": 4, "cpu": 88, "memory_gib": 960}
ACTIVE_STATES = {"RUNNING", "STARTING", "RECOVERING", "PENDING", "CREATING", "QUEUING", "SUBMITTED", "WAITING"}

SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")


def clean_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    sco_bin = str(Path.home() / ".sco" / "bin")
    path = env.get("PATH", "")
    if sco_bin not in path.split(os.pathsep):
        env["PATH"] = f"{sco_bin}{os.pathsep}{path}" if path else sco_bin
    return env


def run_sco(args: list[str], *, profile: str | None = None, timeout: float = 15.0) -> tuple[int, str, str]:
    cmd = ["sco"]
    if profile:
        cmd.extend(["--profile", profile])
    cmd.extend(args)
    try:
        res = subprocess.run(cmd, env=clean_env(), text=True, capture_output=True, timeout=timeout)
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, out, "timeout"
    except FileNotFoundError:
        return 127, "", "sco binary not found in PATH"


def load_watchlist() -> list[dict[str, str]]:
    if not WATCHLIST_FILE.exists():
        return []
    try:
        data = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            cleaned: list[dict[str, str]] = []
            seen: set[str] = set()
            for item in data:
                if not isinstance(item, dict):
                    continue
                uid = str(item.get("user_id", "")).strip()
                alias = str(item.get("alias", "")).strip()
                if uid and uid not in seen and SAFE_ID_RE.match(uid):
                    seen.add(uid)
                    cleaned.append({"user_id": uid, "alias": alias or uid})
            return cleaned
    except Exception:
        pass
    return []


def save_watchlist(items: list[dict[str, str]]) -> list[dict[str, str]]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    WATCHLIST_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return items


LOCKED_PROFILE: str = ""


def load_aliases() -> dict[str, str]:
    if not ALIASES_FILE.exists():
        return {}
    try:
        data = json.loads(ALIASES_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k).strip(): str(v).strip() for k, v in data.items() if str(k).strip() and str(v).strip()}
    except Exception:
        pass
    return {}


def list_profiles() -> list[dict[str, Any]]:
    aliases = load_aliases()
    rc, out, _ = run_sco(["config", "profiles", "list"], timeout=8.0)
    profiles: list[dict[str, Any]] = []
    if rc == 0:
        for line in out.splitlines():
            if not line.startswith("|"):
                continue
            cols = [c.strip() for c in line.strip("|").split("|")]
            if len(cols) >= 5 and cols[0] != "NAME":
                pname, uname = cols[0], cols[2]
                profiles.append(
                    {
                        "name": pname,
                        "display_name": aliases.get(pname) or aliases.get(uname) or pname,
                        "is_active": cols[1].lower() == "true",
                        "username": uname,
                        "zone": cols[4],
                    }
                )
    if not profiles:
        profiles.append({"name": "default", "display_name": aliases.get("default", "default"), "is_active": True, "username": "", "zone": "cn-sh-01g"})
    if LOCKED_PROFILE:
        matched = [p for p in profiles if p["name"] == LOCKED_PROFILE]
        if matched:
            return matched
    return profiles


def parse_cluster_usage(cluster: str, profile: str) -> dict[str, Any]:
    rc, out, err = run_sco(["aec2", "clusters", "usage", f"--name={cluster}"], profile=profile, timeout=10.0)
    metrics: dict[str, dict[str, float]] = {}
    if rc == 0:
        for line in out.splitlines():
            if not line.startswith("|"):
                continue
            cols = [c.strip() for c in line.strip("|").split("|")]
            if len(cols) >= 7 and cols[0] != "RESOURCE NAME":
                def num(s: str) -> float:
                    try:
                        return float(s)
                    except ValueError:
                        return 0.0

                metrics[cols[0]] = {
                    "reserved_total": num(cols[1]),
                    "reserved_used": num(cols[2]),
                    "reserved_idle": num(cols[3]),
                    "spot_total": num(cols[4]),
                    "spot_used": num(cols[5]),
                    "spot_idle": num(cols[6]),
                }
    return {"name": cluster, "ok": rc == 0, "metrics": metrics, "error": "" if rc == 0 else err.strip()[:240]}


def parse_afs_volumes(profile: str) -> list[dict[str, Any]]:
    rc, out, _ = run_sco(["afs", "volume", "list"], profile=profile, timeout=10.0)
    vols: list[dict[str, Any]] = []
    if rc != 0:
        return vols
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("ID"):
            continue
        m = re.match(
            r"^([0-9a-f-]+)\s+(\S+)\s+(\S+)\s+([\d.]+)TB\s+([\d.]+)TB\s+(\S+)\s+(\S+)",
            line,
        )
        if m:
            total_tb = float(m.group(4))
            used_tb = float(m.group(5))
            vols.append(
                {
                    "id": m.group(1),
                    "name": m.group(2),
                    "total_tb": total_tb,
                    "used_tb": used_tb,
                    "free_tb": round(max(0.0, total_tb - used_tb), 2),
                    "pct": round((used_tb / total_tb) * 100.0, 2) if total_tb > 0 else 0.0,
                    "region": m.group(6),
                    "zone": m.group(7),
                }
            )
    return vols


def _format_duration(start_iso: str, end_iso: str, state: str) -> str:
    if not start_iso:
        return "-"
    try:
        t0 = dt.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        if end_iso:
            t1 = dt.datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
        elif state in ACTIVE_STATES:
            t1 = dt.datetime.now(dt.timezone.utc)
        else:
            return "-"
        secs = max(0, int((t1 - t0).total_seconds()))
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        if h > 0:
            return f"{h}h {m}m"
        if m > 0:
            return f"{m}m {s}s"
        return f"{s}s"
    except Exception:
        return "-"


def _parse_acp_row(j: dict[str, Any]) -> dict[str, Any]:
    owner = (j.get("ownership") or {}).get("user_name", "")
    roles = j.get("roles") or []
    gpu = cpu = mem = 0
    spec_name = ""
    image = ""
    replicas_total = 0
    for r in roles:
        if not image and r.get("image_path"):
            image = str(r.get("image_path"))
        for rs in (r.get("resource_spec") or []):
            spec_name = rs.get("name") or spec_name
            rep = int(rs.get("replicas") or 1)
            replicas_total += rep
            lim = rs.get("limits") or rs.get("requests") or {}
            gpu += int(float(lim.get("nvidia.com/gpu") or lim.get("device") or 0)) * rep
            cpu += int(float(lim.get("cpu") or 0)) * rep
            mem += int(float(lim.get("memory") or 0)) * rep
    state = (j.get("state") or "UNKNOWN").upper()
    pool = j.get("resource_pool") or {}
    cluster = pool.get("name", "")
    sched = j.get("scheduling") or {}
    create_time = j.get("create_time", "")
    start_time = j.get("start_time", "")
    complete_time = j.get("complete_time", "")
    return {
        "name": j.get("name", ""),
        "display_name": j.get("display_name", ""),
        "user": owner,
        "cluster": cluster,
        "cluster_display": pool.get("display_name", cluster),
        "zone": pool.get("zone") or j.get("zone", ""),
        "spec": spec_name,
        "replicas": replicas_total or 1,
        "gpu": gpu,
        "cpu": cpu,
        "memory_gib": mem,
        "state": state,
        "create_time": create_time,
        "start_time": start_time,
        "complete_time": complete_time,
        "duration": _format_duration(start_time or create_time, complete_time, state),
        "quota_type": (sched.get("quota_type") or "").upper(),
        "priority": (sched.get("priority") or "").upper(),
        "image": image.split("/")[-1] if image else "",
    }


def _fetch_acp_rows(profile: str, workspace: str, *, username: str = "", state: str = "", page_size: int = 60) -> tuple[int, list[dict[str, Any]], str]:
    args = ["acp", "jobs", "list", "--workspace-name", workspace, "--page-size", str(page_size), "-o", "json"]
    if username:
        args.extend(["--user-name", username])
    if state:
        args.extend(["--state", state.upper()])
    rc, out, err = run_sco(args, profile=profile, timeout=14.0)
    if rc != 0:
        return rc, [], err.strip()[:240]
    out_s = out.strip()
    if not out_s or out_s == "No jobs found":
        return 0, [], ""
    try:
        raw = json.loads(out_s)
    except json.JSONDecodeError as e:
        return 1, [], f"JSON parse error: {e}"
    rows = raw if isinstance(raw, list) else (raw.get("items") or [])
    return 0, rows, ""


def parse_acp_jobs(
    profile: str,
    workspace: str,
    *,
    username: str = "",
    state: str = "",
    page_size: int = 60,
) -> dict[str, Any]:
    if username and not state:
        # Always merge all RUNNING/STARTING jobs so long-running jobs are never truncated by recent short jobs.
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            f_recent = ex.submit(_fetch_acp_rows, profile, workspace, username=username, state="", page_size=page_size)
            f_running = ex.submit(_fetch_acp_rows, profile, workspace, username=username, state="RUNNING", page_size=100)
            f_starting = ex.submit(_fetch_acp_rows, profile, workspace, username=username, state="STARTING", page_size=50)
            rc, recent_rows, err = f_recent.result()
            rc_r, running_rows, _ = f_running.result()
            rc_s, starting_rows, _ = f_starting.result()
        if rc != 0 and rc_r != 0:
            return {
                "ok": False,
                "error": err,
                "jobs": [],
                "quota_used": {"gpu": 0, "cpu": 0, "memory_gib": 0},
            }
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        for batch in (running_rows, starting_rows, recent_rows):
            for j in batch:
                nm = j.get("name") or ""
                if nm and nm in seen:
                    continue
                if nm:
                    seen.add(nm)
                rows.append(j)
    else:
        rc, rows, err = _fetch_acp_rows(profile, workspace, username=username, state=state, page_size=page_size)
        if rc != 0:
            return {
                "ok": False,
                "error": err,
                "jobs": [],
                "quota_used": {"gpu": 0, "cpu": 0, "memory_gib": 0},
            }
    jobs: list[dict[str, Any]] = []
    quota_used = {"gpu": 0, "cpu": 0, "memory_gib": 0}
    gpu_hours = 0.0
    now_utc = dt.datetime.now(dt.timezone.utc)
    for j in rows:
        item = _parse_acp_row(j)
        if username and item["user"] != username:
            continue
        if item["state"] in ACTIVE_STATES:
            quota_used["gpu"] += item["gpu"]
            quota_used["cpu"] += item["cpu"]
            quota_used["memory_gib"] += item["memory_gib"]
        if item["gpu"] > 0 and item["start_time"]:
            try:
                t0 = dt.datetime.fromisoformat(item["start_time"].replace("Z", "+00:00"))
                t1 = dt.datetime.fromisoformat(item["complete_time"].replace("Z", "+00:00")) if item["complete_time"] else (now_utc if item["state"] in ACTIVE_STATES else t0)
                gpu_hours += max(0.0, (t1 - t0).total_seconds() / 3600.0) * item["gpu"]
            except Exception:
                pass
        jobs.append(item)

    return {"ok": True, "error": "", "jobs": jobs, "quota_used": quota_used, "gpu_hours": round(gpu_hours, 2)}


def _extract_paren_pair(val: str) -> tuple[str, str]:
    """Parse 'Display Name (internal-name)' -> ('Display Name', 'internal-name')."""
    s = re.sub(r"\s+", " ", val).strip()
    m = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", s)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return s, s


def _parse_cci_spec_numbers(spec: str) -> tuple[int, int, int]:
    compact = re.sub(r"\s+", "", spec)
    m_gpu = re.search(r"GPU:(\d+)", compact)
    m_cpu = re.search(r"vCPU:(\d+)", compact)
    m_mem = re.search(r"Memory:(\d+)", compact)
    return (
        int(m_gpu.group(1)) if m_gpu else 0,
        int(m_cpu.group(1)) if m_cpu else 0,
        int(m_mem.group(1)) if m_mem else 0,
    )


def parse_cci_apps(
    profile: str,
    workspace: str,
    *,
    keyword: str = "",
    state: str = "",
    page_size: int = 100,
) -> dict[str, Any]:
    args = ["cci", "apps", "list", "--workspace-name", workspace, "--page-size", str(page_size)]
    if keyword:
        args.extend(["--keyword", keyword])
    if state:
        args.extend(["--state", state.upper()])
    rc, out, err = run_sco(args, profile=profile, timeout=12.0)
    if rc != 0:
        return {"ok": False, "error": err.strip()[:240], "apps": []}

    apps: list[dict[str, Any]] = []
    # Header is between the 1st and 2nd +--- border; body rows are after the 2nd +--- border.
    # Rows are NOT separated by +--- lines; each new record starts on a line where
    # State (col 7) or Creator (col 5) or Zone (col 4) is non-empty.
    blocks = [b for b in out.split("+---") if "|" in b]
    if len(blocks) < 2:
        return {"ok": True, "error": "", "apps": apps}

    records: list[list[list[str]]] = []
    for blk in blocks[1:]:
        for line in blk.splitlines():
            if not line.startswith("|"):
                continue
            parts = [c.strip() for c in line.strip("|").split("|")]
            if len(parts) < 9:
                continue
            if parts[0] == "Display Name" or parts[0] == "(Name)":
                continue
            is_new_row = bool(parts[4] or parts[5] or parts[7])
            if is_new_row:
                records.append([[p] if p else [] for p in parts[:9]])
            elif records:
                cur = records[-1]
                for i, p in enumerate(parts[:9]):
                    if p:
                        cur[i].append(p)

    for cols_acc in records:
        raw_vals = ["".join(c) if i in (3, 6) else " ".join(c) for i, c in enumerate(cols_acc)]
        if len(raw_vals) >= 9 and "Display Name" not in raw_vals[0]:
            display_name, app_name = _extract_paren_pair(raw_vals[0])
            cluster_display, cluster_name = _extract_paren_pair(raw_vals[1])
            spec_str = raw_vals[3].strip()
            gpu, cpu, mem = _parse_cci_spec_numbers(spec_str)
            create_time = raw_vals[6].strip()
            m_ts = re.match(r"^(\d{4}-\d{2}-\d{2})\s*(\d{2}:\d{2}:\d{2})", create_time)
            if m_ts:
                create_time = f"{m_ts.group(1)} {m_ts.group(2)}"
            apps.append(
                {
                    "display_name": display_name,
                    "name": app_name,
                    "cluster_display": cluster_display,
                    "cluster": cluster_name,
                    "instances": raw_vals[2].strip(),
                    "spec": spec_str,
                    "gpu": gpu,
                    "cpu": cpu,
                    "memory_gib": mem,
                    "zone": raw_vals[4].strip(),
                    "creator": raw_vals[5].strip(),
                    "create_time": create_time,
                    "state": raw_vals[7].strip().upper(),
                    "priority": raw_vals[8].strip().upper(),
                }
            )
    return {"ok": True, "error": "", "apps": apps}


def fetch_watchlist_member(profile: str, workspace: str, member: dict[str, str]) -> dict[str, Any]:
    uid = member["user_id"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_acp = ex.submit(parse_acp_jobs, profile, workspace, username=uid, page_size=25)
        f_cci = ex.submit(parse_cci_apps, profile, workspace, keyword=uid, page_size=50)
        acp_res = f_acp.result()
        cci_res = f_cci.result()
    cci_mine = [a for a in cci_res["apps"] if a["creator"] == uid or uid in a["name"]]
    active_acp = [j for j in acp_res["jobs"] if j["state"] in ACTIVE_STATES]
    running_cci = [a for a in cci_mine if a["state"] in ACTIVE_STATES]
    return {
        "user_id": uid,
        "alias": member["alias"],
        "acp_jobs": acp_res["jobs"],
        "acp_active_count": len(active_acp),
        "cci_apps": cci_mine,
        "cci_running_count": len(running_cci),
        "quota_used": acp_res["quota_used"],
    }


def _state_sort_key(state: str) -> int:
    s = (state or "").upper()
    if s == "RUNNING":
        return 0
    if s in ACTIVE_STATES:
        return 1
    if s == "FAILED":
        return 2
    if s == "SUCCEEDED":
        return 3
    return 4


def _is_5090_job(cluster: str, spec: str) -> bool:
    c = (cluster or "").lower()
    sp = (spec or "").lower()
    return ("5090" in c) or sp.startswith("n12")


def fetch_overview(profile: str, workspace: str) -> dict[str, Any]:
    profiles = list_profiles()
    is_all = (len(profiles) > 1) and ((not profile) or (profile.lower() == "all"))
    primary_profile = profiles[0]["name"]
    if is_all:
        prof_obj = {
            "name": "all",
            "is_active": True,
            "username": " / ".join(p["username"] or p["name"] for p in profiles),
            "zone": profiles[0].get("zone", "cn-sh-01g"),
        }
        exec_profile = primary_profile
    else:
        prof_obj = next((p for p in profiles if p["name"] == profile), profiles[0])
        exec_profile = prof_obj["name"]
    watchlist = load_watchlist()

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        f_clusters = [ex.submit(parse_cluster_usage, c, exec_profile) for c in DEFAULT_CLUSTERS]
        f_afs = ex.submit(parse_afs_volumes, exec_profile)
        f_ws_acp = ex.submit(parse_acp_jobs, exec_profile, workspace, state="RUNNING", page_size=200)
        f_ws_cci = ex.submit(parse_cci_apps, exec_profile, workspace, state="RUNNING", page_size=200)
        f_watch = [ex.submit(fetch_watchlist_member, exec_profile, workspace, m) for m in watchlist]

        # Fetch ACP & CCI across ALL configured profiles concurrently
        f_prof_acp = {
            p["name"]: ex.submit(parse_acp_jobs, p["name"], workspace, username=p.get("username", ""), page_size=60)
            for p in profiles
        }
        f_prof_cci = {
            p["name"]: ex.submit(parse_cci_apps, p["name"], workspace, keyword=p.get("username", ""), page_size=100)
            for p in profiles
        }

        clusters = [f.result() for f in f_clusters]
        afs = f_afs.result()
        ws_acp = f_ws_acp.result()
        ws_cci = f_ws_cci.result()
        watched_data = [f.result() for f in f_watch]
        prof_acp_res = {k: f.result() for k, f in f_prof_acp.items()}
        prof_cci_res = {k: f.result() for k, f in f_prof_cci.items()}

    accounts_summary: list[dict[str, Any]] = []
    all_jobs: list[dict[str, Any]] = []
    all_cci: list[dict[str, Any]] = []
    seen_jobs: set[str] = set()
    seen_cci: set[str] = set()
    jobs_ok = True
    cci_ok = True
    jobs_errors: list[str] = []
    cci_errors: list[str] = []
    total_gpu_hours = 0.0

    for p in profiles:
        pname = p["name"]
        plabel = p.get("display_name") or pname
        uname = p.get("username", "")
        jres = prof_acp_res[pname]
        cres = prof_cci_res[pname]
        if not jres["ok"] and jres.get("error"):
            jobs_errors.append(f"{pname}: {jres['error']}")
            if not is_all and pname == exec_profile:
                jobs_ok = False
        if not cres["ok"] and cres.get("error"):
            cci_errors.append(f"{pname}: {cres['error']}")
            if not is_all and pname == exec_profile:
                cci_ok = False

        p_jobs: list[dict[str, Any]] = []
        for j in jres["jobs"]:
            item = dict(j)
            item["profile_name"] = pname
            item["profile_label"] = plabel
            item["profile_user"] = uname
            p_jobs.append(item)

        p_cci: list[dict[str, Any]] = []
        for a in cres["apps"]:
            if uname and a["creator"] != uname:
                continue
            item = dict(a)
            item["profile_name"] = pname
            item["profile_label"] = plabel
            item["profile_user"] = uname
            p_cci.append(item)

        # Compute per-account breakdown
        h100_resv_run = h100_resv_start = 0
        h100_spot_run = h100_spot_start = 0
        g5090_resv_run = g5090_resv_start = 0
        g5090_spot_run = g5090_spot_start = 0
        running_jobs = starting_jobs = 0
        for j in p_jobs:
            st = j["state"]
            if st not in ACTIVE_STATES:
                continue
            g = int(j.get("gpu") or 0)
            is_run = (st == "RUNNING")
            if is_run:
                running_jobs += 1
            else:
                starting_jobs += 1
            is_spot = (j.get("quota_type") or "").upper() == "SPOT"
            is_5090 = _is_5090_job(j.get("cluster", ""), j.get("spec", ""))
            if is_5090:
                if is_spot:
                    if is_run:
                        g5090_spot_run += g
                    else:
                        g5090_spot_start += g
                else:
                    if is_run:
                        g5090_resv_run += g
                    else:
                        g5090_resv_start += g
            else:
                if is_spot:
                    if is_run:
                        h100_spot_run += g
                    else:
                        h100_spot_start += g
                else:
                    if is_run:
                        h100_resv_run += g
                    else:
                        h100_resv_start += g

        cci_running = sum(1 for a in p_cci if a["state"] in ACTIVE_STATES)
        cci_gpus = sum(int(a.get("gpu") or 0) for a in p_cci if a["state"] in ACTIVE_STATES)
        resv_used = h100_resv_run + h100_resv_start + g5090_resv_run + g5090_resv_start + cci_gpus
        spot_run = h100_spot_run + g5090_spot_run
        spot_start = h100_spot_start + g5090_spot_start

        accounts_summary.append({
            "profile": pname,
            "display_name": plabel,
            "username": uname,
            "zone": p.get("zone", "cn-sh-01g"),
            "reserved_limit": MEMBER_QUOTA["gpu"],
            "reserved_used": resv_used,
            "h100_resv_run": h100_resv_run,
            "h100_resv_start": h100_resv_start,
            "h100_spot_run": h100_spot_run,
            "h100_spot_start": h100_spot_start,
            "g5090_resv_run": g5090_resv_run,
            "g5090_resv_start": g5090_resv_start,
            "g5090_spot_run": g5090_spot_run,
            "g5090_spot_start": g5090_spot_start,
            "spot_running": spot_run,
            "spot_starting": spot_start,
            "running_jobs": running_jobs,
            "starting_jobs": starting_jobs,
            "active_jobs": running_jobs + starting_jobs,
            "total_jobs": len(p_jobs),
            "cci_running": cci_running,
            "cci_total": len(p_cci),
            "cci_gpus": cci_gpus,
            "gpu_hours": jres.get("gpu_hours", 0.0),
        })

        if is_all or pname == exec_profile:
            total_gpu_hours += float(jres.get("gpu_hours", 0.0))
            for j in p_jobs:
                nm = j.get("name") or ""
                if nm and nm in seen_jobs:
                    continue
                if nm:
                    seen_jobs.add(nm)
                all_jobs.append(j)
            for a in p_cci:
                nm = a.get("name") or ""
                if nm and nm in seen_cci:
                    continue
                if nm:
                    seen_cci.add(nm)
                all_cci.append(a)

    def _ts(s: str) -> float:
        if not s:
            return 0.0
        try:
            return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0.0

    all_jobs.sort(key=lambda j: (_state_sort_key(j.get("state", "")), -_ts(j.get("create_time", ""))))
    all_cci.sort(key=lambda a: (_state_sort_key(a.get("state", "")), a.get("profile_name", ""), a.get("name", "")))

    # Ensure own RUNNING jobs are always represented in workspace_running_acp
    ws_seen = {j.get("name") for j in ws_acp["jobs"] if j.get("name")}
    extra_mine = [j for j in all_jobs if j.get("state") == "RUNNING" and j.get("name") and j["name"] not in ws_seen]
    if extra_mine:
        ws_acp["jobs"] = extra_mine + ws_acp["jobs"]

    # Quota totals for selected scope
    scoped_accts = accounts_summary if is_all else [a for a in accounts_summary if a["profile"] == exec_profile]
    quota_limit = {
        "gpu": MEMBER_QUOTA["gpu"] * max(1, len(scoped_accts)),
        "cpu": MEMBER_QUOTA["cpu"] * max(1, len(scoped_accts)),
        "memory_gib": MEMBER_QUOTA["memory_gib"] * max(1, len(scoped_accts)),
    }
    quota_used = {
        "gpu": sum(a["reserved_used"] for a in scoped_accts),
        "spot_running": sum(a["spot_running"] for a in scoped_accts),
        "spot_starting": sum(a["spot_starting"] for a in scoped_accts),
        "cpu": sum(int(j.get("cpu") or 0) for j in all_jobs if j["state"] in ACTIVE_STATES) + sum(int(a.get("cpu") or 0) for a in all_cci if a["state"] in ACTIVE_STATES),
        "memory_gib": sum(int(j.get("memory_gib") or 0) for j in all_jobs if j["state"] in ACTIVE_STATES) + sum(int(a.get("memory_gib") or 0) for a in all_cci if a["state"] in ACTIVE_STATES),
    }

    # Build unified live pool_stats across all 6 known share-space pools
    cluster_usage_map = {c["name"]: c for c in clusters}
    pool_catalog = [
        {"name": "share-cluster", "family": "H100", "role": "H100 80GB 主力正式池", "specs": "n6ls.iu.i40.1 / .2 / .4 / .8c32g"},
        {"name": "computing-cluster-01g-02", "family": "H100", "role": "H100 80GB 扩展正式池", "specs": "N6lS.Iu.I10.1 / .1.8c128g"},
        {"name": "debug-cluster", "family": "H100", "role": "H100 80GB 调试池", "specs": "n6ls.iu.i40.1 / .16c64g"},
        {"name": "computing-cluster-5090-01g", "family": "5090", "role": "RTX 5090 32GB 正式池", "specs": "n12lp.nn.i10a.1 / .2 / .4"},
        {"name": "debug-cluster-5090", "family": "5090", "role": "RTX 5090 32GB 调试池", "specs": "RTX 5090 CCI / 调试"},
        {"name": "debug-mig-cluster", "family": "CPU/MIG", "role": "CPU 与 MIG 轻量池", "specs": "0 GPU 2c8g 常驻开发机"},
    ]
    acp_by_pool: dict[str, dict[str, Any]] = {}
    for j in ws_acp["jobs"]:
        p = j.get("cluster") or "unknown"
        st = acp_by_pool.setdefault(p, {"jobs": 0, "gpus": 0, "reserved_gpus": 0, "spot_gpus": 0, "users": set()})
        st["jobs"] += 1
        g_cnt = int(j.get("gpu") or 0)
        st["gpus"] += g_cnt
        qt = (j.get("quota_type") or "").upper()
        if qt == "SPOT":
            st["spot_gpus"] += g_cnt
        else:
            st["reserved_gpus"] += g_cnt
        if j.get("user"):
            st["users"].add(j["user"])
    cci_by_pool: dict[str, dict[str, int]] = {}
    for a in ws_cci["apps"]:
        p = a.get("cluster") or "unknown"
        st = cci_by_pool.setdefault(p, {"apps": 0, "gpus": 0})
        st["apps"] += 1
        st["gpus"] += int(a.get("gpu") or 0)

    pool_stats: list[dict[str, Any]] = []
    for meta in pool_catalog:
        pname = meta["name"]
        u = cluster_usage_map.get(pname)
        g = (u.get("metrics") or {}).get("GPU_NUMBER", {}) if u and u.get("ok") else {}
        a_st = acp_by_pool.get(pname, {"jobs": 0, "gpus": 0, "reserved_gpus": 0, "spot_gpus": 0, "users": set()})
        c_st = cci_by_pool.get(pname, {"apps": 0, "gpus": 0})
        pool_stats.append({
            **meta,
            "has_usage_api": bool(g),
            "reserved_total": int(g.get("reserved_total", 0)) if g else None,
            "reserved_used": int(g.get("reserved_used", 0)) if g else None,
            "reserved_idle": int(g.get("reserved_idle", 0)) if g else None,
            "spot_total": int(g.get("spot_total", 0)) if g else None,
            "spot_used": int(g.get("spot_used", 0)) if g else None,
            "spot_idle": int(g.get("spot_idle", 0)) if g else None,
            "running_acp_jobs": a_st["jobs"],
            "running_acp_gpus": a_st["gpus"],
            "running_acp_reserved_gpus": a_st["reserved_gpus"],
            "running_acp_spot_gpus": a_st["spot_gpus"],
            "running_acp_users": len(a_st["users"]),
            "running_cci_apps": c_st["apps"],
            "running_cci_gpus": c_st["gpus"],
        })

    return {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "workspace": workspace,
        "multi_account": len(profiles) > 1,
        "profile": prof_obj,
        "profiles": profiles,
        "accounts_summary": accounts_summary,
        "member_quota_limit": quota_limit,
        "member_quota_used": quota_used,
        "recent_gpu_hours": round(total_gpu_hours, 2),
        "clusters": clusters,
        "pool_stats": pool_stats,
        "afs": afs,
        "jobs": all_jobs,
        "jobs_ok": jobs_ok,
        "jobs_error": "; ".join(jobs_errors),
        "cci": all_cci,
        "cci_ok": cci_ok,
        "cci_error": "; ".join(cci_errors),
        "workspace_running_acp": ws_acp["jobs"][:120],
        "workspace_running_cci": ws_cci["apps"][:120],
        "watchlist": watchlist,
        "watchlist_data": watched_data,
    }


class Handler(BaseHTTPRequestHandler):
    path_prefix: str = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _strip_prefix(self, raw_path: str) -> str | None:
        if not self.path_prefix:
            return raw_path
        if raw_path == self.path_prefix:
            return "/"
        if raw_path.startswith(self.path_prefix + "/"):
            return raw_path[len(self.path_prefix):]
        return None

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        rel_path = self._strip_prefix(parsed.path)
        if rel_path is None:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()
            return
        qs = parse_qs(parsed.query)
        profile = LOCKED_PROFILE or (qs.get("profile") or ["all"])[0]
        exec_profile = (LOCKED_PROFILE or "default") if (not profile or profile.lower() == "all") else profile
        workspace = (qs.get("workspace") or [DEFAULT_WORKSPACE])[0]

        if rel_path in ("/", "/index.html"):
            body = INDEX_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if rel_path == "/api/overview":
            self._send_json(fetch_overview(profile, workspace))
            return

        if rel_path == "/api/workspace/search":
            kind = (qs.get("kind") or ["acp"])[0]
            user = (qs.get("user") or [""])[0].strip()
            keyword = (qs.get("keyword") or [""])[0].strip()
            state = (qs.get("state") or [""])[0].strip().upper()
            if kind == "cci":
                res = parse_cci_apps(exec_profile, workspace, keyword=keyword or user, state=state, page_size=100)
                self._send_json({"kind": "cci", **res})
            else:
                res = parse_acp_jobs(exec_profile, workspace, username=user, state=state, page_size=100)
                if keyword:
                    kw = keyword.lower()
                    res["jobs"] = [
                        j for j in res["jobs"]
                        if kw in j["name"].lower() or kw in j["display_name"].lower() or kw in j["user"].lower()
                    ]
                self._send_json({"kind": "acp", **res})
            return

        if rel_path == "/api/watchlist":
            self._send_json({"watchlist": load_watchlist()})
            return

        # ACP logs (support both /api/acp/<id>/logs and legacy /api/jobs/<id>/logs)
        m = re.match(r"^/api/(?:acp|jobs)/([a-zA-Z0-9._-]+)/logs$", rel_path)
        if m:
            job_id = m.group(1)
            rc, out, err = run_sco(
                ["acp", "jobs", "stream-logs", "--workspace-name", workspace, job_id],
                profile=exec_profile,
                timeout=6.0,
            )
            lines = (out + ("\n" + err if err and err != "timeout" else "")).splitlines()
            self._send_json({"job_id": job_id, "ok": rc in (0, 124), "lines": lines[-200:]})
            return

        # ACP describe + workers
        m = re.match(r"^/api/acp/([a-zA-Z0-9._-]+)/describe$", rel_path)
        if m:
            job_id = m.group(1)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                f_desc = ex.submit(
                    run_sco, ["acp", "jobs", "describe", "--workspace-name", workspace, "-o", "json", job_id],
                    profile=exec_profile, timeout=10.0,
                )
                f_work = ex.submit(
                    run_sco, ["acp", "jobs", "get-workers", "--workspace-name", workspace, job_id],
                    profile=exec_profile, timeout=10.0,
                )
                rc_d, out_d, err_d = f_desc.result()
                rc_w, out_w, err_w = f_work.result()
            self._send_json({
                "job_id": job_id,
                "ok": rc_d == 0,
                "describe": out_d if rc_d == 0 else err_d,
                "workers": out_w if rc_w == 0 else err_w,
            })
            return

        # CCI describe (YAML)
        m = re.match(r"^/api/cci/([a-zA-Z0-9._-]+)/describe$", rel_path)
        if m:
            app_name = m.group(1)
            rc, out, err = run_sco(
                ["cci", "apps", "describe", app_name, "--workspace-name", workspace, "-o", "yaml"],
                profile=exec_profile,
                timeout=10.0,
            )
            self._send_json({"app_name": app_name, "ok": rc == 0, "yaml": out if rc == 0 else err})
            return

        self._send_json({"error": "Not found"}, status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        rel_path = self._strip_prefix(parsed.path)
        if rel_path is None:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()
            return
        qs = parse_qs(parsed.query)
        profile = LOCKED_PROFILE or (qs.get("profile") or ["default"])[0]
        if not profile or profile.lower() == "all":
            profile = LOCKED_PROFILE or "default"
        workspace = (qs.get("workspace") or [DEFAULT_WORKSPACE])[0]

        if rel_path == "/api/watchlist":
            body = self._read_json_body()
            uid = str(body.get("user_id", "")).strip()
            alias = str(body.get("alias", "")).strip()
            if not uid or not SAFE_ID_RE.match(uid):
                self._send_json({"ok": False, "error": "Invalid user_id"}, status=400)
                return
            wl = load_watchlist()
            wl = [m for m in wl if m["user_id"] != uid]
            wl.append({"user_id": uid, "alias": alias or uid})
            save_watchlist(wl)
            self._send_json({"ok": True, "watchlist": wl})
            return

        # ACP stop / start (supports legacy /api/jobs/<id>/stop)
        m = re.match(r"^/api/(?:acp|jobs)/([a-zA-Z0-9._-]+)/(stop|start)$", rel_path)
        if m:
            job_id, action = m.group(1), m.group(2)
            rc, out, err = run_sco(
                ["acp", "jobs", action, "--workspace-name", workspace, job_id],
                profile=profile,
                timeout=12.0,
            )
            self._send_json({"ok": rc == 0, "stdout": out, "stderr": err}, status=200 if rc == 0 else 400)
            return

        # CCI stop / start
        m = re.match(r"^/api/cci/([a-zA-Z0-9._-]+)/(stop|start)$", rel_path)
        if m:
            app_name, action = m.group(1), m.group(2)
            rc, out, err = run_sco(
                ["cci", "apps", action, app_name, "--workspace-name", workspace],
                profile=profile,
                timeout=12.0,
            )
            self._send_json({"ok": rc == 0, "stdout": out, "stderr": err}, status=200 if rc == 0 else 400)
            return

        self._send_json({"error": "Not found"}, status=404)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        rel_path = self._strip_prefix(parsed.path)
        if rel_path is None:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()
            return
        m = re.match(r"^/api/watchlist/([a-zA-Z0-9._-]+)$", rel_path)
        if m:
            uid = m.group(1)
            wl = [x for x in load_watchlist() if x["user_id"] != uid]
            save_watchlist(wl)
            self._send_json({"ok": True, "watchlist": wl})
            return
        self._send_json({"error": "Not found"}, status=404)


def main() -> None:
    global LOCKED_PROFILE
    parser = argparse.ArgumentParser(description="SLAI SenseCore Operations Dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8879)
    parser.add_argument("--path-prefix", default="", help="Optional secret path prefix, e.g. /d/<token>")
    parser.add_argument("--profile", default="", help="Lock dashboard to a single sco profile (single-account mode)")
    args = parser.parse_args()
    LOCKED_PROFILE = args.profile.strip()
    Handler.path_prefix = args.path_prefix.rstrip("/")
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    mode = f"single-profile={LOCKED_PROFILE}" if LOCKED_PROFILE else "auto (all configured sco profiles)"
    print(f"SLAI Dashboard listening on http://{args.host}:{args.port}{Handler.path_prefix}/ [{mode}]", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()

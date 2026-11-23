"""Web server for the public MicroIndicatorMonitor dashboard."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo

import tornado.ioloop
import tornado.web

BASE_DIR = Path(__file__).resolve().parent
SRC_DIR = BASE_DIR / "src"
sys.path.insert(0, str(SRC_DIR))
DATA_DIR = BASE_DIR / "data"
UPDATE_LOG = DATA_DIR / "update_log.json"
SERVER_LOG = DATA_DIR / "server.log"
INITIAL_BUILD_PID = DATA_DIR / "initial_build.pid"
PORT = int(os.environ.get("PORT", "4323"))
PYTHON = sys.executable
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
STATUS = {"running": False, "step": None, "last_update": None, "last_result": None}
STATUS_LOCK = threading.Lock()


def sample_rows(rows, limit):
    if not isinstance(rows, list) or len(rows) <= limit:
        return rows if isinstance(rows, list) else []
    if limit <= 1:
        return rows[-1:]
    last = len(rows) - 1
    return [rows[round(index * last / (limit - 1))] for index in range(limit)]


def miniapp_snapshot():
    """Return the public dashboard fields with mobile-sized historical series."""
    source = json.loads((DATA_DIR / "analysis_trimmed.json").read_text(encoding="utf-8"))
    keys = (
        "update_time", "major_indices", "broad_indices", "style_indices", "industry_indices",
        "etf_valuation", "sentiment", "market_crowding", "nfgj", "fear_greed_index", "market_breadth",
    )
    data = {key: source[key] for key in keys if key in source}
    for key in ("major_indices", "broad_indices", "style_indices", "industry_indices"):
        for item in data.get(key, []):
            item["ts_data"] = sample_rows(item.get("ts_data", []), 60)
    for item in data.get("etf_valuation", []):
        item["ts_data"] = sample_rows(item.get("ts_data", []), 90)
    for item in data.get("sentiment", {}).values():
        item["ts_data"] = sample_rows(item.get("ts_data", []), 120)

    proxy = data.get("market_crowding", {}).get("proxy")
    if isinstance(proxy, dict):
        keep = ("date", "small", "micro", "csi800", "hs300", "zz500", "other", "bj")
        proxy["ts_data"] = [
            {key: point[key] for key in keep if key in point}
            for point in sample_rows(proxy.get("ts_data", []), 120)
        ]

    source_nfgj = data.get("nfgj", {})
    nfgj = {
        key: source_nfgj[key]
        for key in ("buckets", "narratives")
        if key in source_nfgj
    }
    nfgj["items"] = []
    for source_item in source_nfgj.get("items", []):
        item = {
            key: source_item[key]
            for key in ("key", "name", "latest", "float_mv_yi", "float_mv_wanyi", "n_etf", "conv_yi_per_pp")
            if key in source_item
        }
        # Add only the history fields that charts and metrics consume.
        series = source_item.get("ts", [])
        # Preserve the last year day-by-day for short ranges; sample earlier
        # history while keeping the full-history trend available.
        recent = series[-242:]
        older = sample_rows(series[:-242], 20) if len(series) > 242 else []
        keep = ("date", "pct", "idx_level", "amt_diff", "etf_mv_yi", "d20", "d60")
        item["ts"] = [
            {key: point[key] for key in keep if key in point}
            for point in older + recent
        ]
        nfgj["items"].append(item)
    data["nfgj"] = nfgj
    return data

DATA_DIR.mkdir(exist_ok=True)
try:
    STATUS.update(json.loads(UPDATE_LOG.read_text(encoding="utf-8")))
except (OSError, ValueError):
    pass


def initial_build_running():
    try:
        pid = int(INITIAL_BUILD_PID.read_text(encoding="ascii").strip())
        command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        if str(BASE_DIR / "run_all.py") not in command:
            raise ProcessLookupError
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        try:
            INITIAL_BUILD_PID.unlink()
        except OSError:
            pass
        return False


def log(message):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}"
    print(line, flush=True)
    try:
        with SERVER_LOG.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
    except OSError:
        pass


def run_step(name, script, timeout):
    script_path = SRC_DIR / script
    pipeline_log = DATA_DIR / "pipeline.log"
    log(f"[UPDATE] Running {name}: {script_path} (timeout {timeout}s)")
    with pipeline_log.open("a", encoding="utf-8", errors="replace") as out:
        out.write(f"\n{'=' * 60}\n[{datetime.now():%Y-%m-%d %H:%M:%S}] {name} 开始\n")
        out.flush()
        proc = subprocess.Popen(
            [PYTHON, str(script_path)], stdout=out, stderr=subprocess.STDOUT,
            cwd=BASE_DIR, text=True, encoding="utf-8", errors="replace",
            start_new_session=(os.name == "posix"),
        )
        try:
            code = proc.wait(timeout=timeout)
            ok = code == 0
            out.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {name} 结束 退出码={code}\n")
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            proc.wait(timeout=30)
            out.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {name} 超时 {timeout}s，已终止\n")
            out.flush()
            return False, f"Timeout after {timeout}s"
    try:
        tail = pipeline_log.read_text(encoding="utf-8", errors="replace")[-800:]
    except OSError:
        tail = ""
    return ok, tail


def run_update():
    with STATUS_LOCK:
        STATUS["running"] = True
        STATUS["step"] = "开始"
    try:
        steps = [
            ("采集数据", "fetch_data.py", 1800),
            ("ETF资金", "fetch_nfgj.py", 3600),
            ("分析引擎", "analyze.py", 600),
            ("构建页面", "build_dashboard.py", 120),
        ]
        results = []
        for name, script, timeout in steps:
            with STATUS_LOCK:
                STATUS["step"] = name
            ok, output = run_step(name, script, timeout)
            results.append({"step": name, "ok": ok, "output": output})
            log(f"[UPDATE] {name}: {'OK' if ok else 'FAILED'}")
            if not ok:
                break
        success = bool(results) and all(row["ok"] for row in results)
        with STATUS_LOCK:
            STATUS["last_update"] = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
            STATUS["last_result"] = {"success": success, "steps": results}
            saved = {key: STATUS[key] for key in ("last_update", "last_result")}
        UPDATE_LOG.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"[UPDATE] Pipeline complete: {'SUCCESS' if success else 'FAILED'}")
    except Exception as exc:
        log("[UPDATE] 未捕获异常:\n" + traceback.format_exc())
        with STATUS_LOCK:
            STATUS["last_result"] = {"success": False, "error": str(exc)}
    finally:
        with STATUS_LOCK:
            STATUS["running"] = False
            STATUS["step"] = None


def last_nfgj_date():
    try:
        with (DATA_DIR / "nfgj_hs300.csv").open(encoding="utf-8-sig") as stream:
            lines = stream.read().strip().splitlines()
        return lines[-1].split(",")[0] if len(lines) > 1 else None
    except OSError:
        return None


def realtime_loop():
    time.sleep(3)
    while True:
        try:
            import fetch_rt
            if fetch_rt.market_open():
                snapshot = fetch_rt.snapshot()
                log(f"[RT] snapshot {snapshot['time']} alerts={len(snapshot.get('alerts') or [])}")
        except Exception as exc:
            log(f"[RT] 快照失败: {type(exc).__name__} {exc}")
        time.sleep(300)


def evening_recheck_loop():
    done = set()
    times = [(20, 30), (21, 30), (22, 30), (23, 30)]
    time.sleep(20)
    while True:
        try:
            now = datetime.now(SHANGHAI_TZ)
            today = now.strftime("%Y%m%d")
            if now.weekday() < 5:
                for hour, minute in times:
                    key = (today, hour, minute)
                    if now.hour * 60 + now.minute < hour * 60 + minute or key in done:
                        continue
                    latest = last_nfgj_date() or ""
                    if latest >= today:
                        done.add(key)
                        continue
                    with STATUS_LOCK:
                        if STATUS["running"]:
                            continue
                        STATUS["running"] = True
                    done.add(key)
                    log(f"[RECHECK] {hour:02d}:{minute:02d} 当日份额缺失（最新 {latest}），自动补采")
                    try:
                        for name, script, timeout in (("ETF资金", "fetch_nfgj.py", 3600),
                                                      ("分析引擎", "analyze.py", 600),
                                                      ("构建页面", "build_dashboard.py", 120)):
                            with STATUS_LOCK:
                                STATUS["step"] = name
                            ok, _ = run_step(name, script, timeout)
                            log(f"[RECHECK] {name}: {'OK' if ok else 'FAILED'}")
                            if not ok:
                                break
                    finally:
                        with STATUS_LOCK:
                            STATUS["running"] = False
                            STATUS["step"] = None
        except Exception as exc:
            log(f"[RECHECK] 异常 {type(exc).__name__}: {exc}")
        time.sleep(60)


def daily_update_loop():
    """Run the complete data pipeline once after the China market closes each weekday."""
    done = set()
    time.sleep(10)
    while True:
        try:
            now = datetime.now(SHANGHAI_TZ)
            today = now.strftime("%Y%m%d")
            if now.weekday() < 5 and now.hour >= 18 and today not in done:
                with STATUS_LOCK:
                    last = STATUS.get("last_update") or ""
                    already_updated = last.startswith(now.strftime("%Y-%m-%d")) and (STATUS.get("last_result") or {}).get("success")
                    if already_updated:
                        done.add(today)
                    elif not STATUS["running"] and not initial_build_running():
                        STATUS["running"] = True
                        STATUS["step"] = "每日自动更新"
                        done.add(today)
                        log("[SCHEDULE] 启动工作日 18:00 完整数据更新")
                        threading.Thread(target=run_update, daemon=True).start()
            # 保留最近日期即可，避免服务长期运行时集合无限增长。
            if len(done) > 10:
                done = {today}
        except Exception as exc:
            log(f"[SCHEDULE] 每日自动更新调度异常 {type(exc).__name__}: {exc}")
        time.sleep(30)


class APIHandler(tornado.web.RequestHandler):
    async def get(self, path):
        if path == "status":
            with STATUS_LOCK:
                status = dict(STATUS)
            if initial_build_running():
                status["running"] = True
                status["step"] = "首次数据初始化"
            self.write({"ok": True, **status})
        elif path == "realtime":
            try:
                import fetch_rt
                self.write(fetch_rt.load_snapshot(max_age=60))
            except Exception as exc:
                self.set_status(500)
                self.write({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        elif path == "miniapp/snapshot":
            try:
                snapshot = await tornado.ioloop.IOLoop.current().run_in_executor(None, miniapp_snapshot)
                self.set_header("Cache-Control", "public, max-age=60")
                self.write(snapshot)
            except Exception as exc:
                log(f"[MINIAPP] 快照生成失败 {type(exc).__name__}: {exc}")
                self.set_status(503)
                self.write({"ok": False, "error": "mini-program snapshot unavailable"})
        else:
            self.set_status(404)
            self.write({"ok": False})

    def post(self, path):
        if path != "update":
            self.set_status(404)
            self.write({"ok": False})
            return
        with STATUS_LOCK:
            if STATUS["running"] or initial_build_running():
                self.set_status(409)
                self.write({"ok": False, "message": "更新正在运行中，请稍后再试"})
                return
            STATUS["running"] = True
        threading.Thread(target=run_update, daemon=True).start()
        self.write({"ok": True, "message": "更新已启动"})


class DashboardHandler(tornado.web.StaticFileHandler):
    def head(self, path=""):
        return super().head(path or "dashboard.html")

    def get(self, path="dashboard.html", include_body=True):
        if not path:
            path = "dashboard.html"
        return super().get(path, include_body=include_body)

    def set_extra_headers(self, path):
        self.set_header("Cache-Control", "no-cache")


def make_app():
    return tornado.web.Application([
        (r"/api/(.*)", APIHandler),
        (r"/static/(.*)", DashboardHandler, {"path": str(BASE_DIR)}),
        (r"/", DashboardHandler, {"path": str(BASE_DIR), "default_filename": "dashboard.html"}),
        (r"/(.*)", DashboardHandler, {"path": str(BASE_DIR)}),
    ], debug=False, compress_response=True)


def main():
    app = make_app()
    app.listen(PORT, address="127.0.0.1", xheaders=True)
    log(f"微观指标服务启动 http://127.0.0.1:{PORT}")
    threading.Thread(target=realtime_loop, daemon=True).start()
    threading.Thread(target=evening_recheck_loop, daemon=True).start()
    threading.Thread(target=daily_update_loop, daemon=True).start()
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    main()

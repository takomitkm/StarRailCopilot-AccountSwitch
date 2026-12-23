#!/usr/bin/env python3
"""rotate.py - StarRailCopilot 账号轮换（通用，YAML 驱动）。

读取 accounts.yaml：global 段（src_dir / venv_python / adb_serial / ...）
+ accounts 段（任意数量，顺序即轮换顺序）。
每个账号：关 app -> 启动 src 档案进程 -> 监控日志到结束 -> 杀进程
-> switch 到下一账号。一轮跑完全部账号后退出（timer 次日再触发）。

用法（102 上）:
    python3 rotate.py [--config accounts.yaml]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE / "accounts.yaml"

POLL_SEC = 60
STALE_SEC = 300
TIMEOUT_SEC = 7200
END_MARKERS = ("Request human takeover", "Close game during wait")

cfg_path = DEFAULT_CONFIG


def log(msg: str) -> None:
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


def load_config(config: Path) -> dict:
    import yaml
    with open(config, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def masked_of(a: dict) -> str:
    prefix = str(a.get("phone_prefix") or "")
    suffix = str(a.get("phone_suffix") or "")
    return prefix + "*" * max(0, 11 - len(prefix) - len(suffix)) + suffix


def adb(serial: str, *args: str) -> str:
    r = subprocess.run(["adb", "-s", serial, *args], capture_output=True, text=True, timeout=60)
    return r.stdout.strip()


def app_running(serial: str, pkg: str) -> bool:
    try:
        pid = adb(serial, "shell", "pidof", pkg)
    except Exception:  # noqa: BLE001
        return False
    return bool(pid.strip())


def force_stop(serial: str, pkg: str) -> None:
    try:
        adb(serial, "shell", "am", "force-stop", pkg)
    except Exception as exc:  # noqa: BLE001
        log(f"force-stop error: {exc}")
    time.sleep(2)


def src_notify_targets(cfg: dict) -> list[str]:
    """ServerChan send URLs, reusing src's own OnePushConfig (same address).

    Reads each account's ``<src_dir>/config/<src_profile>.json`` ->
    ``Alas.Error.OnePushConfig`` (a YAML blob: ``provider: serverchanturbo`` +
    ``sctkey: sctpXXXX``). serverchan (sc.ftqq.com) and serverchanturbo
    (sctapi.ftqq.com) both accept ``POST {base}{key}.send`` with title/desp.
    Deduplicated; other providers are skipped with a log line.
    """
    g = cfg.get("global") or {}
    src_dir = Path(g.get("src_dir") or "/home/user/Desktop/StarRailCopilot")
    urls: list[str] = []
    seen: set[str] = set()
    for acc in cfg.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        profile = str(acc.get("src_profile") or acc.get("name") or "")
        if not profile:
            continue
        cj = src_dir / "config" / f"{profile}.json"
        if not cj.exists():
            log(f"notify: {cj} not found")
            continue
        try:
            raw = json.loads(cj.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log(f"notify: read {cj.name} failed: {exc}")
            continue
        block = (((raw.get("Alas") or {}).get("Error") or {}).get("OnePushConfig")) or ""
        try:
            import yaml
            opts = yaml.safe_load(block) or {}
        except Exception as exc:  # noqa: BLE001
            log(f"notify: parse OnePushConfig in {cj.name} failed: {exc}")
            continue
        provider = str(opts.get("provider") or "").lower()
        if provider == "serverchanturbo":
            key = opts.get("sctkey")
            base = "https://sctapi.ftqq.com/"
        elif provider == "serverchan":
            key = opts.get("sendkey") or opts.get("sctkey")
            base = "https://sc.ftqq.com/"
        else:
            log(f"notify: {cj.name} provider='{provider}' (only serverchan* supported); skipped")
            continue
        if not key:
            log(f"notify: {cj.name} provider={provider} but no sendkey; skipped")
            continue
        url = f"{base}{key}.send"
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def send_notification(cfg: dict, title: str, desp: str) -> None:
    """Fire-and-forget ServerChan push; errors are logged, never raised."""
    targets = src_notify_targets(cfg)
    if not targets:
        log("notify: no ServerChan targets resolved; nothing sent")
        return
    body = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
    for url in targets:
        try:
            req = urllib.request.Request(url, data=body,
                                         headers={"User-Agent": "starrail-rotate/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                code = resp.getcode()
                text = resp.read(400).decode("utf-8", "replace")
            log(f"notify -> {url[:40]}… HTTP {code} {text[:120]}")
        except Exception as exc:  # noqa: BLE001
            log(f"notify -> {url[:40]}… FAILED: {exc}")


def hsr_cmd(*args: str, timeout: int = 600) -> dict:
    p = subprocess.run(
        [sys.executable, str(BASE / "hsr_account.py"), *args, "--config", str(cfg_path)],
        capture_output=True, text=True, timeout=timeout,
    )
    try:
        return json.loads(p.stdout)
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": p.stderr.strip() or p.stdout.strip()}


def current_account() -> tuple[str | None, dict]:
    # Identifying the account can include booting the game to read the in-game
    # UID (a freshly started app shows nothing identifiable), so allow well past
    # the old single-capture budget.
    out = hsr_cmd("current", timeout=900)
    if not out.get("ok"):
        log(f"current failed: {out.get('error')}")
        return None, {}
    # current() returns both a freshly re-masked `matched` and the config-level
    # `account` (the user-facing name). The rotation order must compare against
    # the config names, so prefer `account` and fall back to `matched`.
    return out.get("account") or out.get("matched"), out


def switch_account(name: str, uid: str | None) -> bool:
    args = ["switch", name]
    if uid:
        args += ["--uid", uid]
    out = hsr_cmd(*args, timeout=600)
    if not out.get("ok"):
        log(f"switch {name} failed: {out.get('error')}")
        return False
    log(f"switch {name} ok uid={out.get('uid')}")
    return True


def latest_log(log_dir: Path, name: str) -> Path | None:
    files = sorted(log_dir.glob(f"*_{name}.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def run_and_monitor(cfg: dict, name: str, profile: str) -> str:
    """关 app -> 启动 src 档案进程 -> 监控日志到结束 -> 杀进程。返回结束原因。"""
    g = cfg.get("global") or {}
    src_dir = Path(g.get("src_dir") or "/home/user/Desktop/StarRailCopilot")
    vp = g.get("venv_python") or ".venv/bin/python"
    # 保留 venv 解释器 symlink（.venv/bin/python -> uv base python）；.resolve() 会解掉
    # symlink 落到 venv 基座，导致脚本跑在非 venv 环境而缺依赖启动崩溃。
    venv_py = Path(vp) if Path(vp).is_absolute() else src_dir / vp
    log_dir = src_dir / (g.get("log_dir") or "log")
    serial = str(g.get("adb_serial") or "192.168.1.110:16132")
    pkg = str(g.get("package") or "com.miHoYo.hkrpg")
    poll = int(g.get("poll_sec") or POLL_SEC)
    stale = int(g.get("stale_sec") or STALE_SEC)
    timeout = int(g.get("timeout_sec") or TIMEOUT_SEC)

    force_stop(serial, pkg)
    # 记录启动前已有日志文件及其 mtime；接受启动后新建文件，也接受已有文件被继续写入
    # （src.py 通常写当天同名文件而非每次新建，按 mtime 前进才能正确判定 stale/end）
    baseline = {p.resolve(): p.stat().st_mtime for p in log_dir.glob(f"*_{profile}.txt")}
    script = f"{profile}.py"
    cmd = [str(venv_py), script]
    log(f"start {name} ({script}): {' '.join(cmd)}")
    proc = subprocess.Popen(cmd, cwd=src_dir, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    start = time.monotonic()
    last_seen = time.time()
    reason = "timeout"
    try:
        while time.monotonic() - start < timeout:
            time.sleep(poll)
            if proc.poll() is not None:
                reason = f"process_exit_{proc.returncode}"
                log(f"{name} process exited rc={proc.returncode}")
                break
            lf = latest_log(log_dir, profile)
            if lf is not None:
                lp = lf.resolve()
                if lp not in baseline or lf.stat().st_mtime > baseline[lp]:
                    now_m = lf.stat().st_mtime
                    if now_m > last_seen:
                        last_seen = now_m
                    try:
                        tail = lf.read_bytes().decode("utf-8", "replace")[-8000:]
                    except OSError as exc:  # noqa: BLE001
                        log(f"read log tail error: {exc}")
                        continue
                    hit = [m for m in END_MARKERS if m in tail]
                    if hit:
                        reason = "end_marker:" + "|".join(hit)
                        log(f"{name} end marker: {reason}")
                        break
            if time.time() - last_seen > stale:
                reason = "stale_no_update"
                log(f"{name} log stale (no update {stale}s)")
                break
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log(f"{name} finished, reason={reason}")
    return reason


def main() -> int:
    global cfg_path
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    args = ap.parse_args()
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path)
    accounts = [a for a in (cfg.get("accounts") or []) if isinstance(a, dict) and a.get("name")]
    if not accounts:
        log("no accounts in config")
        return 1
    g = cfg.get("global") or {}
    serial = str(g.get("adb_serial") or "192.168.1.110:16132")
    pkg = str(g.get("package") or "com.miHoYo.hkrpg")

    log("=== starrail-rotate start ===")

    # Gate: before picking any account, launch the app and look for the
    # "游戏已有新版本" update popup. If it's up, abort the whole rotation and
    # push a ServerChan notice (same address src uses) — rotation cannot
    # proceed until the client is updated by hand.
    upd = hsr_cmd("check-update", timeout=300)
    if upd.get("update"):
        log("update popup detected -> abort rotation")
        send_notification(
            cfg,
            "星穹铁道需要更新",
            "轮换中止：游戏弹窗「游戏已有新版本，请点击下方按钮下载最新客户端"
            "…获得300星琼奖励」。请先手动更新客户端后再跑轮换。\n"
            f"设备 {serial}，时间 {datetime.now().isoformat(timespec='seconds')}",
        )
        return 1
    log(f"update check: no popup (state={upd.get('state')})")

    matched, detail = current_account()
    log(f"current account: matched={matched} via={detail.get('via')} "
        f"state={detail.get('state')} uid={detail.get('uid')} "
        f"selected={detail.get('selected_digits')}"
        + (f" note={detail['note']}" if detail.get("note") else ""))
    names = [a["name"] for a in accounts]
    if not matched:
        log("cannot identify current account -> default to first account")
        start_idx = 0
    elif matched in names:
        start_idx = names.index(matched)
    else:
        log(f"current '{matched}' not in config -> default to first")
        start_idx = 0
    order = [names[(start_idx + i) % len(names)] for i in range(len(names))]
    log(f"rotation order: {order}")

    results: dict[str, str] = {}
    for i, name in enumerate(order):
        acc = accounts[names.index(name)]
        profile = str(acc.get("src_profile") or name)
        log(f"--- run {i + 1}/{len(order)}: {name} (profile={profile}) ---")
        reason = run_and_monitor(cfg, name, profile)
        results[name] = reason
        if app_running(serial, pkg):
            force_stop(serial, pkg)
        if i < len(order) - 1:
            nxt = order[(i + 1) % len(order)]
            nxt_acc = accounts[names.index(nxt)]
            nxt_uid = str(nxt_acc.get("uid") or "") or None
            if not switch_account(nxt, nxt_uid):
                log("switch failed -> abort rotation")
                return 1
    log(f"rotation complete: {json.dumps(results, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

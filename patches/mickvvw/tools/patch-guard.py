#!/usr/bin/env python3
"""补丁自愈守护 —— 保证 Mickvvw 的自定义补丁不会因重启/重装/被覆盖而丢失。

原理：
  1. 清单（manifest）记录每个补丁文件的 sha256 —— 这是"已知良好"状态，由 `--freeze` 生成
  2. 每次运行比对目标 payload：缺失/被改回原版/被截断 → 从本地 overlay 副本恢复
  3. 恢复前把目标文件备份到 ~/.hermes/backups/patch-guard-<时间>/
  4. 有恢复动作 → 重启网关（延迟几秒，先给你发提示）让代码生效
  5. 基座版本变了（install-stamp.json 的 commit 不同）→ 照常恢复但**大声告警**并留备份

用法：
  patch-guard.py            # 检查（不修）—— 默认
  patch-guard.py --heal     # 检查并自动修复（守护循环用这个）
  patch-guard.py --freeze   # 把当前 payload 状态认定为"已知良好"（更新清单）
  patch-guard.py --watch    # 常驻循环（每 300 秒检查一次）—— pm2 用它
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

PAYLOAD = pathlib.Path(os.environ.get(
    "PATCH_GUARD_PAYLOAD",
    "/home/ubuntu/Applications/xinyuan/squashfs-root/resources/agent-payload/hermes-agent"))
OVERLAY = pathlib.Path(os.environ.get(
    "PATCH_GUARD_OVERLAY", "/home/ubuntu/.hermes/packs/mickvvw-full-pack/overlay"))
HERMES_HOME = pathlib.Path(os.environ.get("HERMES_HOME", "/home/ubuntu/.hermes"))
MANIFEST = pathlib.Path(os.environ.get(
    "PATCH_GUARD_MANIFEST", str(HERMES_HOME / "patch-guard-manifest.json")))
LOGFILE = HERMES_HOME / "logs" / "patch-guard.log"
STAMP = PAYLOAD.parent.parent / "install-stamp.json"      # …/resources/install-stamp.json
INTERVAL = int(os.environ.get("PATCH_GUARD_INTERVAL", "300"))


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        LOGFILE.parent.mkdir(parents=True, exist_ok=True)
        with LOGFILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def sha256(path: pathlib.Path) -> str:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def files_in_overlay() -> list[str]:
    if not OVERLAY.is_dir():
        return []
    return sorted(p.relative_to(OVERLAY).as_posix()
                  for p in OVERLAY.rglob("*") if p.is_file())


def build_manifest() -> dict:
    files = {}
    for rel in files_in_overlay():
        files[rel] = sha256(OVERLAY / rel)
    commit = ""
    try:
        commit = (json.loads(STAMP.read_text(encoding="utf-8")) or {}).get("commit", "")
    except Exception:
        pass
    return {"frozen_at": time.strftime("%Y-%m-%d %H:%M:%S"), "base_commit": commit,
            "payload": str(PAYLOAD), "overlay": str(OVERLAY), "files": files}


def load_manifest() -> dict:
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def notify(text: str) -> None:
    """用机器人给自己发一条提示（失败不影响守护）。"""
    try:
        env = {}
        envfile = HERMES_HOME / ".env"
        for line in envfile.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
        token = env.get("TELEGRAM_BOT_TOKEN", "")
        chat = (env.get("TELEGRAM_ALLOWED_USERS", "") or "").split(",")[0].strip()
        if not token or not chat:
            return
        import urllib.request
        payload = json.dumps({"chat_id": chat, "text": text}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                     data=payload, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception:
        pass


def restart_gateway_later(delay: int = 15) -> None:
    """延迟重启网关（让当前这轮对话/消息先落地）。测试时可设 PATCH_GUARD_NO_RESTART=1 跳过。"""
    if os.environ.get("PATCH_GUARD_NO_RESTART") == "1":
        log("（测试模式：跳过重启与通知）")
        return
    subprocess.Popen(["/bin/bash", "-c",
                      f"sleep {delay}; pm2 restart mickvvw-gateway >/dev/null 2>&1"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def check(heal: bool) -> int:
    manifest = load_manifest()
    if not manifest.get("files"):
        log("清单不存在 → 用当前状态冻结（先跑 --freeze）")
        return 2
    if not OVERLAY.is_dir() or not files_in_overlay():
        log(f"❌ overlay 副本不见了（{OVERLAY}）—— 无法自愈，请从完整包重新安装")
        return 3

    # 基座版本变了？
    commit_now = ""
    try:
        commit_now = (json.loads(STAMP.read_text(encoding="utf-8")) or {}).get("commit", "")
    except Exception:
        pass
    base_changed = bool(manifest.get("base_commit")) and commit_now and commit_now != manifest["base_commit"]

    # 自愈前先自查：镜像里的副本是否还等于清单？不等（镜像陈旧）就绝不拿它覆盖运行版，
    # 否则会把更新的代码改回旧版 —— 这正是「优化被重启/自愈弄丢」的根因。
    stale_overlay: list[str] = []
    if heal:
        for rel, want in (manifest.get("files") or {}).items():
            src = OVERLAY / rel
            if not src.is_file() or sha256(src) != want:
                stale_overlay.append(rel)
        if stale_overlay:
            log(f"⚠️ 补丁镜像已陈旧（{len(stale_overlay)} 个文件与清单不符: "
                f"{', '.join(stale_overlay[:6])}{' …' if len(stale_overlay) > 6 else ''}）"
                f"—— 拒绝用旧镜像覆盖运行版，本次不做任何恢复")
            notify("⚠️ 我发现手里的补丁镜像比清单旧。为免把你的优化改回旧版，这次没有自动恢复。"
                   "请在电脑上跑：patch-publish.sh")

    broken, healed, skipped = [], [], []
    for rel, want in (manifest.get("files") or {}).items():
        target = PAYLOAD / rel
        got = sha256(target) if target.exists() else ""
        if got == want:
            continue
        broken.append(rel)
        if not heal:
            continue
        if rel in stale_overlay:
            skipped.append(rel)          # 镜像不可信 → 宁可不动
            continue
        # 备份现状 → 从 overlay 恢复
        try:
            bdir = HERMES_HOME / "backups" / f"patch-guard-{time.strftime('%Y%m%d-%H%M%S')}"
            if target.exists():
                (bdir / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, bdir / rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(OVERLAY / rel, target)
            if sha256(target) == want:
                healed.append(rel)
            else:
                log(f"  ✗ 恢复后校验不过: {rel}")
        except Exception as exc:
            log(f"  ✗ 恢复失败 {rel}: {type(exc).__name__} {exc}")

    if not broken:
        log(f"✅ 补丁完好（{len(manifest.get('files') or {})} 个文件全部匹配）")
        return 0

    if base_changed:
        log(f"⚠️ 基座版本已变（清单 {manifest.get('base_commit','?')[:8]} → 现在 {commit_now[:8]}）"
            f"—— 补丁可能不适配，已留备份")
    log(f"{'🔧 已自愈' if heal else '❗ 发现'} {len(broken)} 个补丁文件不一致: {', '.join(broken[:6])}"
        + (" …" if len(broken) > 6 else ""))
    if heal and healed:
        log(f"✅ 恢复完成 {len(healed)} 个 → 15 秒后重启网关让代码生效")
    if skipped:
        log(f"⏸ 有 {len(skipped)} 个文件因为镜像陈旧而跳过恢复（不动运行版，等你跑 patch-publish.sh）")
        if os.environ.get("PATCH_GUARD_NO_RESTART") != "1":
            notify("🔧 我检测到自定义补丁被改动/覆盖，已自动修复"
                   + (f"（{len(healed)} 个文件）" if healed else "")
                   + "，15 秒后重启网关生效。")
        restart_gateway_later()
    return 0 if (heal and healed) or not heal else 1


def watch() -> int:
    # 单实例锁：systemd 与 pm2 可能同时想拉起守护，第二个必须安静退出
    lock_path = HERMES_HOME / "patch-guard.lock"
    try:
        import fcntl
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = lock_path.open("w")
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_fh.write(str(os.getpid()))
        lock_fh.flush()
    except BlockingIOError:
        log("已有守护在跑（拿不到锁）→ 本实例退出")
        return 0
    except Exception as exc:
        log(f"拿不到锁（继续跑，不阻塞）: {type(exc).__name__} {exc}")
    log(f"守护启动：每 {INTERVAL}s 检查一次（payload={PAYLOAD}）")
    while True:
        try:
            check(heal=True)
        except Exception as exc:
            log(f"守护异常（继续跑）: {type(exc).__name__} {exc}")
        time.sleep(INTERVAL)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--heal", action="store_true", help="检查并自动修复")
    ap.add_argument("--freeze", action="store_true", help="把当前状态认定为已知良好")
    ap.add_argument("--watch", action="store_true", help="常驻守护循环")
    args = ap.parse_args()
    if args.freeze:
        m = build_manifest()
        MANIFEST.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(MANIFEST, 0o600)
        log(f"已冻结清单：{len(m['files'])} 个文件 → {MANIFEST}（基座 {m['base_commit'][:8]}）")
        return 0
    if args.watch:
        return watch()
    return check(heal=args.heal)


if __name__ == "__main__":
    sys.exit(main())
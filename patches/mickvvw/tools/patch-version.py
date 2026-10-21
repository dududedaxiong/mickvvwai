#!/usr/bin/env python3
"""补丁版本对照 / 自动校验 —— 保证 Mickvvw 的定制「改了不丢、丢了能查、版本可核对」。

三处副本必须逐字节一致，谁落后都算漂移：
  ① repo    = 源码真身（git 仓库，/home/ubuntu/workspace/mickvvwai）
  ② overlay = 补丁包里的镜像（自愈守护的唯一恢复源，~/…/mickvvw-full-pack/overlay）
  ③ payload = 运行中的那份（…/resources/agent-payload/hermes-agent）

指纹（fingerprint）= 对 42 个文件按「路径:sha256」排序后整体哈希，取前 12 位。
一句话核对「我运行的是哪一版」：patch-version.py --fp

用法：
  patch-version.py                 # 三方对照，漂移就退出码 1
  patch-version.py --fp            # 只打印指纹（repo 腿）
  patch-version.py --json          # 机器可读
  patch-version.py --write         # 写 ~/.hermes/patch-version.json，指纹变了追加历史
  patch-version.py --gen-manifest  # 用仓库内容重算 patches/mickvvw/manifest.json
  patch-version.py --check-manifest# CI 用：仓库内容与 manifest 是否一致（不一致退出 1）
退出码：0 一致 / 1 漂移 / 2 用法或环境错误
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time

HERMES_HOME = pathlib.Path(os.environ.get("HERMES_HOME", "/home/ubuntu/.hermes"))
REPO_DEFAULT = os.environ.get("MICKVVW_REPO", "/home/ubuntu/workspace/mickvvwai")
OVERLAY_DEFAULT = os.environ.get(
    "PATCH_GUARD_OVERLAY", str(HERMES_HOME / "packs" / "mickvvw-full-pack" / "overlay"))
PAYLOAD_DEFAULT = os.environ.get(
    "PATCH_GUARD_PAYLOAD",
    "/home/ubuntu/Applications/xinyuan/squashfs-root/resources/agent-payload/hermes-agent")
MANIFEST_DEFAULT = pathlib.Path(os.environ.get(
    "PATCH_GUARD_MANIFEST", str(HERMES_HOME / "patch-guard-manifest.json")))
STAMP_DEFAULT = pathlib.Path(
    "/home/ubuntu/Applications/xinyuan/squashfs-root/resources/install-stamp.json")
PACK_DEFAULT = pathlib.Path(os.environ.get(
    "MICKVVW_PACK", str(HERMES_HOME / "packs" / "mickvvw-full-pack")))
EXTRAS_DEFAULT = pathlib.Path(os.environ.get(
    "PATCH_EXTRAS_MANIFEST", str(HERMES_HOME / "patch-extras.json")))
EXTRAS_DIRS = ("skills", "scripts", "bin")          # 补丁包里的技能/工具，重装靠它们恢复
EXTRAS_SKIP = ("__pycache__", ".pyc", ".zip", ".log", "cache/")


def sha(path: pathlib.Path) -> str:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def fingerprint(hashes: dict[str, str]) -> str:
    blob = "\n".join(f"{rel}:{hashes[rel]}" for rel in sorted(hashes))
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def git(repo: pathlib.Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args],
                           capture_output=True, text=True, timeout=30)
        return r.stdout.strip()
    except Exception:
        return ""


def load_manifest(path: pathlib.Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def file_set(manifest: dict, repo: pathlib.Path, overlay: pathlib.Path) -> list[str]:
    files = list((manifest.get("files") or {}).keys())
    if not files and overlay.is_dir():
        files = [p.relative_to(overlay).as_posix()
                 for p in overlay.rglob("*") if p.is_file()]
    if not files and repo.is_dir():
        files = [p.relative_to(repo).as_posix()
                 for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts]
    return sorted(files)


def leg(root: pathlib.Path, files: list[str], present: bool) -> dict:
    """算一条腿的哈希；present=False 表示这台机器上没有这份副本（CI 里没有 overlay/payload）。"""
    if not present or not root.is_dir():
        return {"root": str(root), "present": False, "hashes": {}, "fingerprint": "",
                "missing": [], "count": 0}
    hashes, missing = {}, []
    for rel in files:
        p = root / rel
        if p.is_file():
            hashes[rel] = sha(p)
        else:
            missing.append(rel)
    return {"root": str(root), "present": True, "hashes": hashes,
            "fingerprint": fingerprint(hashes), "missing": missing, "count": len(hashes)}


def compare(files: list[str], legs: dict[str, dict]) -> list[dict]:
    drift = []
    for rel in files:
        row = {name: ("缺" if not leg["present"] else
                      ("文件不在" if rel not in leg["hashes"] else leg["hashes"][rel]))
               for name, leg in legs.items()}
        present = [v for name, v in row.items() if legs[name]["present"]]
        if len(set(present)) > 1:
            drift.append({"file": rel, **row})
    return drift


def snapshot(args) -> dict:
    repo = pathlib.Path(args.repo).resolve()
    overlay = pathlib.Path(args.overlay).resolve()
    payload = pathlib.Path(args.payload).resolve()
    manifest_path = pathlib.Path(args.manifest)
    if not manifest_path.exists():
        alt = pathlib.Path(args.repo) / "patches" / "mickvvw" / "manifest.json"
        if alt.exists():
            manifest_path = alt          # CI / 别的机器：用仓库里那份清单
    manifest = load_manifest(manifest_path)
    files = file_set(manifest, repo, overlay)
    legs = {
        "repo": leg(repo, files, True),
        "overlay": leg(overlay, files, not args.no_overlay),
        "payload": leg(payload, files, not args.no_payload),
    }
    drift = compare(files, legs)
    git_status = git(repo, "status", "--porcelain")
    commit = git(repo, "rev-parse", "HEAD")
    stamp = {}
    try:
        stamp = json.loads(STAMP_DEFAULT.read_text(encoding="utf-8")) or {}
    except Exception:
        pass
    return {
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files": len(files),
        "commit": commit,
        "commit_short": commit[:8],
        "commit_subject": git(repo, "log", "-1", "--format=%s"),
        "worktree_dirty": bool(git_status),
        "base_commit": (manifest.get("base_commit") or "")[:12],
        "installed_commit": (stamp.get("commit") or "")[:12],
        "fingerprints": {k: v["fingerprint"] for k, v in legs.items()},
        "missing": {k: v["missing"] for k, v in legs.items() if v["missing"]},
        "legs": {k: {"root": v["root"], "present": v["present"], "count": v["count"]}
                 for k, v in legs.items()},
        "drift": drift,
        "consistent": not drift,
    }


def repo_hashes(repo: pathlib.Path, files: list[str]) -> dict[str, str]:
    return {rel: sha(repo / rel) for rel in files if (repo / rel).is_file()}


def gen_manifest(args) -> int:
    repo = pathlib.Path(args.repo).resolve()
    old = load_manifest(pathlib.Path(args.manifest))
    files = file_set(old, repo, pathlib.Path(args.overlay))
    hashes = repo_hashes(repo, files)
    if len(hashes) != len(files):
        print(f"❌ 有 {len(files) - len(hashes)} 个清单文件在仓库里不存在，先补齐再生成")
        return 2
    commit = git(repo, "rev-parse", "HEAD")
    new = {
        "schema": "mickvvw-patch-manifest/1",
        "frozen_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "repo_commit": commit,
        "base_commit": old.get("base_commit", ""),
        "fingerprint": fingerprint(hashes),
        "file_count": len(files),
        "files": hashes,
    }
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(new, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"✅ 已按仓库内容重算清单：{len(files)} 个文件，指纹 {new['fingerprint']}，"
          f"commit {commit[:8]}\n   → {out}")
    return 0


def check_manifest(args) -> int:
    repo = pathlib.Path(args.repo).resolve()
    path = pathlib.Path(args.out)
    want = load_manifest(path)
    if not want.get("files"):
        print(f"❌ 找不到清单 {path}")
        return 2
    files = sorted(want["files"])
    now = repo_hashes(repo, files)
    changed = [rel for rel in files
               if rel not in now or now[rel] != want["files"][rel]]
    fp_now = fingerprint(now) if len(now) == len(files) else "—"
    print(f"清单指纹 {want.get('fingerprint','?')} ｜ 仓库指纹 {fp_now} ｜ 文件 {len(files)}")
    if changed:
        print(f"❌ {len(changed)} 个补丁文件与清单不一致（改了代码没刷新清单）：")
        for rel in changed[:20]:
            print("   -", rel)
        print("   修法：python3 patches/mickvvw/tools/patch-version.py --gen-manifest")
        return 1
    print("✅ 仓库内容与清单一致")
    return 0


def write_state(snap: dict) -> pathlib.Path:
    HERMES_HOME.mkdir(parents=True, exist_ok=True)
    state = HERMES_HOME / "patch-version.json"
    state.write_text(json.dumps(snap, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    try:
        os.chmod(state, 0o600)
    except Exception:
        pass
    hist = HERMES_HOME / "patch-history.jsonl"
    fp = snap["fingerprints"]["repo"]
    last = ""
    if hist.exists():
        try:
            last = (json.loads(hist.read_text(encoding="utf-8").strip().splitlines()[-1])
                    .get("fingerprint", ""))
        except Exception:
            last = ""
    if fp != last:
        rec = {"at": snap["checked_at"], "fingerprint": fp,
               "commit": snap["commit_short"], "files": snap["files"],
               "drift": len(snap["drift"]),
               "consistent": snap["consistent"],
               "subject": snap.get("commit_subject", "")}
        with hist.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return state


def extras_files(root: pathlib.Path, dirs: tuple[str, ...] | None = None) -> list[str]:
    out: list[str] = []
    for d in (dirs or EXTRAS_DIRS):
        base = root / d
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if any(s in rel for s in EXTRAS_SKIP):
                continue
            out.append(rel)
    return sorted(out)


def resolve_live(rel: str) -> pathlib.Path | None:
    """本机技能按分类目录存放（skills/security/xxx），补丁包里是扁平的 → 兼容匹配。"""
    direct = HERMES_HOME / rel
    if direct.is_file():
        return direct
    parts = rel.split("/")
    if parts[0] == "skills" and len(parts) >= 2:
        name, rest = parts[1], "/".join(parts[2:])
        pat = f"{name}/{rest}" if rest else name
        hits = [p for p in (HERMES_HOME / "skills").rglob(pat) if p.is_file()]
        if hits:
            return sorted(hits, key=lambda p: len(p.parts))[0]
    return None


def extras_snapshot(args, gen: bool = False) -> dict:
    """技能/工具脚本（非 payload 补丁）：补丁包(交付源) ↔ 本机 对照。重装靠补丁包恢复。

    判据只认补丁包带的东西：补丁包带的文件，本机是否一致；
    另外提醒「本机 scripts/bin 里有、补丁包没带」的 = 重装会丢。
    本机 skills/ 下上游自带的几百个技能不算差异（补丁包不带它们）。
    """
    pack = pathlib.Path(args.pack)
    shipped = extras_files(pack)
    resolved = {rel: resolve_live(rel) for rel in shipped}
    live = {rel: sha(p) for rel, p in resolved.items() if p}
    packed = {rel: sha(pack / rel) for rel in shipped}
    only_pack = [r for r in shipped if r not in live]
    drift = [r for r in shipped if r in live and live[r] != packed[r]]
    own_missing = [r for r in extras_files(HERMES_HOME, ("scripts", "bin"))
                   if r not in shipped]                      # 重装会丢 ⚠️
    skills_upstream = len([r for r in extras_files(HERMES_HOME, ("skills",))
                           if r not in shipped])
    snap = {
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pack": str(pack), "hermes_home": str(HERMES_HOME),
        "shipped": len(shipped), "skills_upstream_extra": skills_upstream,
        "live_fingerprint": fingerprint(live), "pack_fingerprint": fingerprint(packed),
        "only_live": own_missing, "only_pack": only_pack, "drift": drift,
        "consistent": not (own_missing or drift),
    }
    if gen:
        data = {"schema": "mickvvw-extras-manifest/1", **snap,
                "hashes": {r: {"live": live.get(r, ""), "pack": packed.get(r, "")} for r in shipped}}
        pathlib.Path(args.extras_file).write_text(
            json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        snap["manifest"] = args.extras_file
    return snap


def record_repo(args, snap: dict, ex: dict | None) -> list[pathlib.Path]:
    """在仓库 patches/mickvvw/ 留下这次同步的指纹与历史 —— 每次改动可追溯。"""
    base = pathlib.Path(args.repo) / "patches" / "mickvvw"
    base.mkdir(parents=True, exist_ok=True)
    fp_patch = snap["fingerprints"]["repo"]
    fp_extras = (ex or {}).get("pack_fingerprint", "")
    rec = {
        "schema": "mickvvw-fingerprints/1",
        "recorded_at": snap["checked_at"],
        "repo_commit": snap["commit"],
        "repo_commit_short": snap["commit_short"],
        "worktree_dirty": snap["worktree_dirty"],
        "patch_fingerprint": fp_patch,
        "patch_files": snap["files"],
        "extras_fingerprint": fp_extras,
        "extras_files": (ex or {}).get("shipped", 0),
        "base_commit": snap.get("base_commit", ""),
        "consistent": snap["consistent"],
        "drift": [d["file"] for d in snap["drift"]],
    }
    fpfile = base / "fingerprints.json"
    fpfile.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    hist = base / "HISTORY.jsonl"
    last = ""
    if hist.exists():
        try:
            last = json.loads(hist.read_text(encoding="utf-8").strip().splitlines()[-1])
        except Exception:
            last = {}
    line = {
        "at": snap["checked_at"], "patch_fingerprint": fp_patch,
        "extras_fingerprint": fp_extras, "commit": snap["commit_short"],
        "patch_files": snap["files"], "consistent": snap["consistent"],
        "note": snap.get("commit_subject", "")[:80],
    }
    if not last or (last.get("patch_fingerprint"), last.get("extras_fingerprint")) != (fp_patch, fp_extras):
        with hist.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
    return [fpfile, hist]


def report_extras(snap: dict) -> None:
    print(f"技能/工具脚本对照（补丁包 {snap['shipped']} 个文件 ↔ 本机）")
    print(f"  补丁包 {snap['pack_fingerprint'] or '—'} ｜ 本机 {snap['live_fingerprint'] or '—'}")
    if snap.get("manifest"):
        print(f"  清单已写 {snap['manifest']}")
    if snap["only_live"]:
        print(f"  ⚠️ 本机 scripts/bin 里有 {len(snap['only_live'])} 个补丁包没带 —— 重装会丢：")
        for r in snap["only_live"][:15]:
            print("     -", r)
    if snap["drift"]:
        print(f"  ⚠️ 内容不同 {len(snap['drift'])} 个（本机与补丁包不一致）：")
        for r in snap["drift"][:15]:
            print("     -", r)
    if snap["only_pack"]:
        print(f"  ⚠️ 补丁包带了但本机没有 {len(snap['only_pack'])} 个（重装会恢复）")
    if snap["consistent"]:
        print("  ✅ 技能/工具脚本：补丁包带的每个文件本机都有且一致，重装不丢")
    print(f"  ℹ️ 本机另有 {snap['skills_upstream_extra']} 个自带技能/文件不在补丁包里（正常，不是定制）")


def report(snap: dict) -> None:
    print(f"补丁版本核对  {snap['checked_at']}")
    print(f"  仓库提交  {snap['commit_short']}  {snap['commit_subject'][:60]}")
    if snap["worktree_dirty"]:
        print("  ⚠️ 仓库工作区有未提交改动（指纹算的是当前文件内容）")
    for name, label in (("repo", "源码仓库"), ("overlay", "补丁镜像"), ("payload", "运行中")):
        leg = snap["legs"][name]
        fp = snap["fingerprints"][name] or "—"
        if not leg["present"]:
            print(f"  {label:<5} 不在这台机器上（跳过）")
            continue
        miss = len(snap["missing"].get(name, []))
        flag = "✅" if not snap["drift"] else ("✅" if not any(name in d and
               d[name] not in (d.get("repo"),) for d in snap["drift"]) else "❌")
        print(f"  {label:<5} {fp}  {leg['count']} 个文件"
              + (f"（缺 {miss}）" if miss else "") + f"  {flag}")
    if snap["consistent"]:
        print(f"✅ 三方一致：{snap['files']} 个定制文件逐字节相同，指纹 {snap['fingerprints']['repo']}")
    elif snap["drift"]:
        print(f"❌ 发现漂移 {len(snap['drift'])} 个文件（谁落后见下）：")
        for d in snap["drift"][:20]:
            print(f"   - {d['file']}")
        print("   修法：patch-publish.sh（把仓库版本推到镜像+运行版）")
    else:
        print("⚠️ 源码/镜像/运行版三方一致；差异在技能或工具脚本那条腿（见下）")


def main() -> int:
    ap = argparse.ArgumentParser(description="Mickvvw 补丁三方版本对照 / 指纹")
    ap.add_argument("--repo", default=REPO_DEFAULT)
    ap.add_argument("--overlay", default=OVERLAY_DEFAULT)
    ap.add_argument("--payload", default=PAYLOAD_DEFAULT)
    ap.add_argument("--manifest", default=str(MANIFEST_DEFAULT))
    ap.add_argument("--no-overlay", action="store_true", help="跳过镜像腿（CI/别的机器）")
    ap.add_argument("--no-payload", action="store_true", help="跳过运行版腿")
    ap.add_argument("--fp", action="store_true", help="只打印仓库腿指纹")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--write", action="store_true",
                    help="写 ~/.hermes/patch-version.json，指纹变化时追加历史")
    ap.add_argument("--gen-manifest", action="store_true",
                    help="用仓库内容重算清单（默认写仓库 patches/mickvvw/manifest.json）")
    ap.add_argument("--check-manifest", action="store_true", help="CI：校验清单与仓库一致")
    ap.add_argument("--out", default="", help="--gen-manifest/--check-manifest 的清单路径")
    ap.add_argument("--pack", default=str(PACK_DEFAULT), help="补丁包目录（技能/脚本恢复源）")
    ap.add_argument("--extras-file", default=str(EXTRAS_DEFAULT), help="技能/脚本清单路径")
    ap.add_argument("--extras", action="store_true", help="一并核对技能/脚本（本机 ↔ 补丁包）")
    ap.add_argument("--gen-extras", action="store_true", help="用当前状态重算技能/脚本清单")
    ap.add_argument("--record-repo", action="store_true",
                    help="在仓库 patches/mickvvw/ 记下本次指纹与历史（每次改动可追溯）")
    args = ap.parse_args()

    if args.gen_manifest or args.check_manifest:
        args.out = args.out or str(pathlib.Path(args.repo) / "patches" / "mickvvw" / "manifest.json")
        return gen_manifest(args) if args.gen_manifest else check_manifest(args)
    if args.gen_extras:
        report_extras(extras_snapshot(args, gen=True))
        return 0

    snap = snapshot(args)
    if not snap["files"]:
        print(f"❌ 找不到补丁清单：--manifest {args.manifest} 和 "
              f"{args.repo}/patches/mickvvw/manifest.json 都没有")
        return 2
    ex = extras_snapshot(args) if args.extras else None
    if ex:
        snap["extras"] = ex
        snap["consistent"] = snap["consistent"] and ex["consistent"]
    if args.fp:
        print(snap["fingerprints"]["repo"] or "—")
        return 0
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=1))
    else:
        report(snap)
        if ex:
            print()
            report_extras(ex)
    if args.write:
        print(f"   状态已写：{write_state(snap)}")
    if args.record_repo:
        for p in record_repo(args, snap, ex):
            print(f"   已记入仓库：{p}")
    return 0 if snap["consistent"] else 1


if __name__ == "__main__":
    sys.exit(main())
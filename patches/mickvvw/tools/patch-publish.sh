#!/usr/bin/env bash
# ============================================================================
# patch-publish.sh —— 一条命令把「仓库里的源码」推到「补丁镜像」和「运行中的那份」
#
# 解决什么：以前改补丁要手工 "payload→overlay 复制 + 重新冻结清单"，容易漏步，
#           漏一步就会被自愈守护当成篡改、把改动改回旧版（实测踩过 3 次）。
#           现在方向是单向的：仓库(repo) → 镜像(overlay) → 运行版(payload)，
#           全程自动停/起守护 + 重新冻结 + 版本指纹校验 + 记历史。
#
# 用法：
#   patch-publish.sh              # 同步 + 校验（改了运行版就提示需要重启网关）
#   patch-publish.sh --dry-run    # 只看会动哪些文件，不落盘
#   patch-publish.sh --restart    # 同步后顺手重启网关让代码生效
#   patch-publish.sh --commit     # 同步前先把仓库改动提交（信息自动带指纹）
#   patch-publish.sh --status     # 只看当前三方是否一致
# ============================================================================
set -uo pipefail
H="${HERMES_HOME:-/home/ubuntu/.hermes}"
REPO="${MICKVVW_REPO:-/home/ubuntu/workspace/mickvvwai}"
PAYLOAD="${PATCH_GUARD_PAYLOAD:-/home/ubuntu/Applications/xinyuan/squashfs-root/resources/agent-payload/hermes-agent}"
OVERLAY="${PATCH_GUARD_OVERLAY:-$H/packs/mickvvw-full-pack/overlay}"
MANIFEST="$H/patch-guard-manifest.json"
PY=/usr/bin/python3
VER="$H/scripts/patch-version.py"
EDIT="$H/scripts/patch-edit.sh"
SVC="mickvvw-patch-guard"
MARK="$H/.patch-edit-in-progress"
DO=1; RESTART=0; COMMIT=0
for a in "$@"; do case "$a" in
  --dry-run) DO=0;; --restart) RESTART=1;; --commit) COMMIT=1;;
  --status) "$PY" "$VER"; exit $?;;
  -h|--help) sed -n '2,20p' "$0"; exit 0;;
  *) echo "未知参数: $a"; exit 2;;
esac; done

[ -d "$REPO" ] || { echo "❌ 仓库不存在: $REPO"; exit 2; }
[ -d "$OVERLAY" ] || { echo "❌ 补丁镜像不存在: $OVERLAY（先装完整包）"; exit 2; }
[ -d "$PAYLOAD" ] || { echo "❌ 运行版不存在: $PAYLOAD"; exit 2; }

mapfile -t FILES < <("$PY" - "$MANIFEST" <<'PY'
import json,sys
d=json.load(open(sys.argv[1],encoding="utf-8"))
for k in sorted(d.get("files") or {}): print(k)
PY
)
[ "${#FILES[@]}" -gt 0 ] || { echo "❌ 清单是空的，先跑 patch-guard.py --freeze"; exit 2; }
echo "补丁文件 ${#FILES[@]} 个 ｜ 仓库 $REPO"

if [ "$COMMIT" = 1 ]; then
  git -C "$REPO" add -A >/dev/null 2>&1
  FP=$("$PY" "$VER" --repo "$REPO" --fp)
  git -C "$REPO" commit -q -m "chore(patches): 同步补丁 [fp:$FP]" >/dev/null 2>&1 \
    && echo "① 仓库已提交（fp:$FP）" || echo "① 仓库无改动可提交"
else
  echo "① 仓库改动是否已提交：$(git -C "$REPO" status --porcelain | wc -l) 个未提交文件（不改仓库，只做同步）"
fi

changed_overlay=0; changed_payload=0
for rel in "${FILES[@]}"; do
  src="$REPO/$rel"
  [ -f "$src" ] || { echo "   ⚠️ 仓库缺 $rel（跳过）"; continue; }
  for dst_root in "$OVERLAY" "$PAYLOAD"; do
    dst="$dst_root/$rel"
    if ! cmp -s "$src" "$dst" 2>/dev/null; then
      if [ "$dst_root" = "$OVERLAY" ]; then changed_overlay=$((changed_overlay+1)); else changed_payload=$((changed_payload+1)); fi
      if [ "$DO" = 1 ]; then mkdir -p "$(dirname "$dst")"; cp -p "$src" "$dst"; fi
    fi
  done
done
echo "② 需要同步：镜像 $changed_overlay 个 ｜ 运行版 $changed_payload 个$([ "$DO" = 1 ] && echo "（已复制）" || echo "（dry-run，没落盘）")"
[ "$DO" = 1 ] || { echo "dry-run 结束"; exit 0; }

# 守护安全窗口：停守护 → 冻结清单 → 校验 → 起守护
echo "③ 停守护（避免自愈守护在同步中途乱恢复）"
[ -f "$MARK" ] && { echo "   ⚠️ 已有未完成的编辑标记，先 patch-edit.sh done"; }
sudo -n systemctl stop "$SVC" 2>/dev/null; date '+%F %T(patch-publish)' > "$MARK"
echo "④ 重新冻结清单"
"$PY" "$H/scripts/patch-guard.py" --freeze | tail -1
echo "⑤ 用仓库内容刷新版本清单（patches/mickvvw/manifest.json）"
"$PY" "$VER" --repo "$REPO" --gen-manifest >/dev/null 2>&1 \
  && echo "   指纹 $( "$PY" "$VER" --repo "$REPO" --fp )" || echo "   （仓库里还没有 patches/mickvvw/，跳过）"
echo "⑥ 把工具同步进仓库 patches/mickvvw/tools/（版本对照随代码走）"
mkdir -p "$REPO/patches/mickvvw/tools"
for f in patch-version.py patch-publish.sh patch-edit.sh patch-guard.py; do
  [ -f "$H/scripts/$f" ] && cp -p "$H/scripts/$f" "$REPO/patches/mickvvw/tools/$f" && echo "   tools/$f"
done
echo "⑦ 版本校验（源码/镜像/运行版 + 技能/工具）并记指纹与历史"
"$PY" "$VER" --extras --write --record-repo
rc=$?
rm -f "$MARK"
echo "⑧ 起守护 + 自检一次"
sudo -n systemctl start "$SVC" 2>/dev/null; sleep 3
echo "   守护: $(systemctl is-active "$SVC")"
"$PY" "$H/scripts/patch-guard.py" | tail -1

if [ $rc -ne 0 ]; then echo "❌ 校验没过，看上面漂移列表"; exit 1; fi
if [ "$RESTART" = 1 ] && [ "$changed_payload" -gt 0 ]; then
  echo "⑨ 重启网关让新代码生效"
  hermes -p default gateway restart 2>&1 | tail -3
elif [ "$changed_payload" -gt 0 ]; then
  echo "ℹ️ 运行版有 $changed_payload 个文件变了 → 要生效请再跑：patch-publish.sh --restart"
fi
echo "✅ 完成：仓库 = 镜像 = 运行版"
echo "   补丁指纹 $( "$PY" "$VER" --repo "$REPO" --fp )  ｜ 技能/工具指纹 $( "$PY" "$VER" --extras | sed -n '2p' | awk '{print $4}' )"
echo "   提醒：仓库里 patches/mickvvw/ 的清单+历史有新内容，记得提交："
git -C "$REPO" status --short patches/ | head -6
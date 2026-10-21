#!/usr/bin/env bash
# ============================================================================
# patch-edit.sh —— 改补丁的安全流程包装（防止被自愈守护回退自己的改动）
#
# 背景：自愈守护每 120 秒检查 payload 文件与"冻结清单"是否一致，
#       不一致就当篡改，从 overlay 副本恢复 → 会把你自己正在写的新代码修回旧版。
#       实测踩过 3 次（16:13 / 16:27 / 18:06）。
#
# 用法：
#   patch-edit.sh begin   # 动手改之前：停掉守护（记下标记）
#   patch-edit.sh done    # 改完：payload → overlay 同步 + 重新冻结清单 + 起守护
#   patch-edit.sh status  # 看当前状态
#   patch-edit.sh check   # 立刻检查一次（不改动任何东西）
# ============================================================================
set -uo pipefail
H="${HERMES_HOME:-/home/ubuntu/.hermes}"
PAYLOAD="${PATCH_GUARD_PAYLOAD:-/home/ubuntu/Applications/xinyuan/squashfs-root/resources/agent-payload/hermes-agent}"
OVERLAY="${PATCH_GUARD_OVERLAY:-$H/packs/mickvvw-full-pack/overlay}"
GUARD="$H/scripts/patch-guard.py"
SVC="mickvvw-patch-guard"
MARK="$H/.patch-edit-in-progress"

case "${1:-status}" in
  begin)
    if [ -f "$MARK" ]; then
      echo "⚠️ 上一轮 begin 还没 done（$(cat "$MARK")），先 done 一次再改"
      exit 1
    fi
    sudo -n systemctl stop "$SVC" 2>/dev/null
    date '+%F %T' > "$MARK"
    echo "① 守护已停（编辑中标记：$MARK）"
    echo "   改完发：patch-edit.sh done"
    ;;
  done)
    echo "① 同步 payload → overlay（$(cd "$OVERLAY" && find . -type f | wc -l) 个文件）"
    ( cd "$OVERLAY" && find . -type f | sed 's|^\./||' ) | while read -r rel; do
      [ -f "$PAYLOAD/$rel" ] && cp -p "$PAYLOAD/$rel" "$OVERLAY/$rel"
    done
    echo "② 重新冻结清单（把当前状态认定为'已知良好'）"
    /usr/bin/python3 "$GUARD" --freeze | tail -1
    echo "③ 起守护"
    sudo -n systemctl start "$SVC" 2>/dev/null
    sleep 4
    echo "   守护: $(systemctl is-active "$SVC")"
    rm -f "$MARK"
    tail -1 "$H/logs/patch-guard.log"
    ;;
  check)
    /usr/bin/python3 "$GUARD" --heal | tail -2
    ;;
  status|*)
    echo "守护: $(systemctl is-active "$SVC")｜开机自启: $(systemctl is-enabled "$SVC" 2>/dev/null)"
    [ -f "$MARK" ] && echo "⚠️ 有未完成的编辑（$(cat "$MARK")）"
    /usr/bin/python3 - <<PY
import json, pathlib
m = pathlib.Path("$H/patch-guard-manifest.json")
if m.exists():
    d = json.loads(m.read_text(encoding="utf-8"))
    print(f"清单: {len(d.get('files') or {})} 个文件，冻结于 {d.get('frozen_at','?')}")
else:
    print("清单: 未冻结")
PY
    tail -1 "$H/logs/patch-guard.log"
    ;;
esac
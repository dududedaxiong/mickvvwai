# Mickvvw 定制补丁 · 版本对照

这个目录是 **Mickvvw 定制补丁的账本**。目的只有一个：让本机装好的那套定制
「改了不丢、丢了能查、版本能核对」，不依赖某台机器的记忆。

## 一、补丁集是什么

42 个文件，就是本仓库相对上游 Hermes Agent 的全部自研改动（清单见 `manifest.json`）：

- `hermes_cli/commands.py` 等 —— 中文命令菜单层（`/pmenu` `/psoul` `/pmodels` `/pgateway` `/pbackup` `/pusers` …）
- `gateway/*` —— 网关守护、真禁言、家庭成员管理、按钮菜单、安全启动
- `plugins/provider-access`、`plugins/soul-access`、`plugins/backup-access` —— 供应商 / 灵魂 / 备份接入
- `agent/context_compressor.py`、`agent/system_prompt.py` 等 —— 上下文压缩与提示词的稳定性修补

## 二、三份副本必须一致

同一份代码在机器上存在三处，任何一处落后都叫**漂移**：

| 副本 | 位置 | 作用 |
| --- | --- | --- |
| 源码仓库 repo | 本仓库（可换机器、可回滚） | 真身 |
| 补丁镜像 overlay | `~/.hermes/packs/mickvvw-full-pack/overlay` | 自愈守护的恢复源 |
| 运行版 payload | `…/resources/agent-payload/hermes-agent` | 正在跑的代码 |

`overlay` 落后是最危险的情况：自愈守护会拿旧镜像把新代码改回旧版
（历史上真发生过）。所以本机守护**恢复前会先校验镜像是否等于清单，陈旧就拒绝覆盖并告警**，
宁可不动也不回退。

## 三、指纹

指纹 = 对 42 个文件按「路径:sha256」排序后整体哈希取前 12 位。
一句话核对「我运行的是哪一版」：

```bash
python3 patches/mickvvw/tools/patch-version.py --fp
```

`fingerprints.json` 记录最近一次同步的补丁指纹 + 技能/工具指纹 + 对应提交；
`HISTORY.jsonl` 每次指纹变化追加一行 —— 这就是「每次改动可追溯」。

## 四、本机常用命令

```bash
~/.hermes/scripts/patch-version.py                 # 三方对照，漂移则退出码 1
~/.hermes/scripts/patch-version.py --extras        # 连技能/工具脚本一起核对
~/.hermes/scripts/patch-publish.sh                 # 仓库 → 镜像 → 运行版（一键，自动停/起守护）
~/.hermes/scripts/patch-publish.sh --restart       # 同步并重启网关让代码生效
~/.hermes/scripts/patch-guard.py --heal            # 手动自愈一次（镜像陈旧时会拒绝）
python3 patches/mickvvw/tools/patch-version.py --gen-manifest   # 改完补丁刷新清单
```

正常改动流程：**改代码 → 提交 → `patch-publish.sh --restart`**。
同步时会自动刷新 `manifest.json`、写 `fingerprints.json`、追加 `HISTORY.jsonl`。

## 五、CI 会替你看着

`.github/workflows/mickvvw-patch-check.yml`：补丁文件与 `manifest.json` 不一致就红
（防「改了代码忘了刷新清单」导致本机判定漂移）；并把当前指纹打进构建摘要。

## 六、技能与工具也纳入账本

中文命令层之外，`~/.hermes/skills/*` 里的自研技能（`model-health-check` 模型检测、
`mickvvw-gateway-customization`、`maskit-gateway`、`henc-local-secrets`）和
`~/.hermes/scripts|bin` 的自研工具，都随补丁包一起交付，并单独有一条指纹
（`--extras` 核对「补丁包 ↔ 本机」）。重装后靠补丁包恢复，本机与包不一致会立刻发现。
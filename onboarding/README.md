# mickvvwai 快速接入页（Altare 部署）

mickvvwai 快速接入页的静态部署镜像（Altare Docker App 用），放在
`dududedaxiong/mickvvwai` 仓库的 `onboarding/` 目录下（本仓库已有
fine-grained PAT 授权；单独的 `mickvvwai-onboarding` 仓库不在授权列表里，
推送报 403，所以改放这里）。

- `index.html`：快速接入表单页（纯前端，密钥只在浏览器里算，不上传、不存服务器）。
- `install.sh`：通用安装脚本，**不含任何密钥**；配置由接入页生成的短命令以 base64 参数传入，1 小时过期。
- `Dockerfile` + `nginx.conf`：nginx:alpine 静态托管，`/` 是接入页，`/install.sh` 按纯文本提供。

构建由 `.github/workflows/onboarding-ghcr-build.yml` 走 GitHub Actions 完成，
只在 `onboarding/**` 有改动时触发，镜像
`ghcr.io/dududedaxiong/mickvvwai-onboarding:altare`（另有 `sha-<sha>` tag）。
注意包名是 `mickvvwai-onboarding`，不要盖掉已有的 `mickvvwai:altare`。

Altare 部署：Docker 应用，镜像填上面这个，端口 80，无需数据目录、无需启动命令。

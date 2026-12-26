# Pulse 部署与版本管理

## 首次部署

用支持 Compose v2 的 Docker 主机执行以下命令。端口默认只绑定本机，数据存放在独立的 `pulse_state` 卷中。保留项目目录和 Compose 项目名，避免重新部署时误用其他数据卷。

```sh
git clone https://github.com/chengup00/Pulse.git
cd Pulse
umask 077
test -f .env || printf 'PULSE_PASSWORD=%s\n' "$(openssl rand -hex 24)" > .env
docker compose up -d --build
docker compose ps
```

首次构建需访问 Docker Hub、PyPI 和 raw.githubusercontent.com（校验固定的指纹参考库）。服务在服务器上只监听回环地址的 18967 端口。以下转发示例使用你电脑上的 18968 端口，可同时保留原有的本机实例。

从服务器的 `.env` 安全读取初始化口令，妥善保存。通过 SSH 转发访问管理界面。

```sh
ssh -N -L 18968:127.0.0.1:18967 user@server
```

访问 [Pulse](http://127.0.0.1:18968/) 后创建管理员，再到“系统管理 → 用户管理”给其他用户创建登录账号。使用反向代理时，在 `.env` 中设置 `PULSE_HOST` 为访问域名，设置 `PULSE_COOKIE_SECURE=1`，代理保留 Host，使用 HTTPS 并限制管理入口来源。部署初始化口令至少 14 位，管理员和普通用户的登录密码至少 6 位。

无需 Docker 时见 [README](README.md) 中的 Python 安装说明。使用固定启动器 `launch.py`，直接运行 `app.py` 时在线更新不可用。

## 将本机数据迁入服务器（可选）

直接部署时服务器使用空卷。若要沿用本机原账号、站点、密钥和历史记录，先在本机暂停自动任务，确认无检测或临时分组任务后停止本机进程。完整备份实际的 `PULSE_DATA` 目录，含 `master.key`、SQLite 及其附属文件和已有的 `updates`。外部配置的 `PULSE_KEY` 需从原环境单独迁移。仅通过加密通道传输，切勿放入代码仓或网站目录。

使用与原实例相同的基础版本。先在服务器新项目中配置 `.env` 并构建镜像，**在首次启动之前**把备份目录挂载到临时容器中复制。只允许导入空卷。以下命令中的 `/secure/pulse-data` 指直接包含 `pulse.sqlite` 的目录。

```sh
docker compose build
docker compose run --rm --no-deps -v /secure/pulse-data:/restore:ro pulse \
  sh -ec 'test -f /restore/pulse.sqlite && test -z "$(ls -A /data)" && cp -R /restore/. /data/'
docker compose up -d
docker compose ps
```

备份目录应只允许受信任的用户和容器内 UID 10001 读取。已有用户时直接使用原密码登录。核对站点、管理员、分组和最近记录，确保旧实例已停止，再恢复新实例的巡检。若要撤回迁移，先停服务器实例，再恢复本机实例。

## 管理员更新与回退

1. 进入 **系统管理 → 版本管理**，点“检查更新”。Pulse 通过 GitHub Releases 获取比当前版本更高、带齐三个发布文件的正式版本。普通提交和预发布版本不会出现在列表中。
2. 选定版本，点击“更新到此版本”并确认。切换期间暂停接收新请求。若有任务、临时绑定或待核查迁移，先完成清理再重试。成功时服务重启，请重新登录并检查版本号。
3. **回退版本** 中列出本机成功运行过的历史版本。回退仅切换应用程序，使用当前数据，保留新建用户和检测记录。首次安装时没有历史版本。
4. 试启动未通过健康检查时，启动器会恢复切换前备份并启动原版本。请查看版本页和服务日志。

更新包需与基础环境使用相同的依赖清单、运行环境版本和数据库兼容版本。主机的固定启动器、依赖、指纹库、Compose 和信任公钥不会通过在线更新替换。运行服务期间请勿覆盖基础代码或对部署目录直接执行 `git pull`。

完整备份应包含 `PULSE_DATA` 及外部配置的 `PULSE_KEY`。切换备份位于 `updates/backups`，安装缓存位于 `updates/versions`。备份包含敏感信息，请严格限制访问并预留磁盘空间。更换基础镜像前先停机并备份，另建数据卷在副本中测试兼容性。若要用新镜像作为新的基础版本，请在副本中归档原 `updates` 目录并确认新版本可以读取数据库。新基础版本不能沿用旧的回退链。

## 维护者发布

初始信任信息位于 `update-trust.json`，包含仓库 `chengup00/Pulse` 和 Ed25519 公钥。签名私钥只保存在发布电脑的 `~/.pulse-signing/chengup00-Pulse.key` 或 `PULSE_SIGNING_KEY_FILE` 指定的位置。请离线安全备份，切勿提交私钥、上传到 Actions、放入容器或发送给其他用户。丢失私钥后须通过可信渠道重新部署新公钥。

每次发布修改根目录 `VERSION`，例如改为 `v1.0.1`。确保工作树只含计划发布的改动，使用 Python 3.12 执行以下命令。签名后不要再修改运行时代码。

```sh
python -B -m unittest discover -q
python -B release_tool.py sign
python -B release_tool.py verify
git add -u
git status
git commit -m "Release v1.0.1"
git tag v1.0.1
git push origin main v1.0.1
```

如有新文件，需明确将其加入 Git。包内新增 Python 模块还需要基础启动器支持。GitHub Actions 在收到版本标签后重建并验证签名包、执行测试，再发布 `pulse.zip`、`pulse.json`、`pulse.sig`。签名和仓库、版本、包内容绑定。仓库需启用 Actions 并允许发布作业写入 Releases。也可以将本机 `release/` 中三个已验证文件手动附到同名正式 Release，禁止覆写已有版本。

公开仓库无需令牌。需要时可在服务端设置只读 `PULSE_UPDATE_TOKEN`。支持环境变量 `PULSE_UPDATE_REPO` 和 `PULSE_UPDATE_PUBLIC_KEY`，仅应由主机管理员配置。在线版本管理不接受用户输入的下载地址。

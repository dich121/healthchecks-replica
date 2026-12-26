# Healthchecks 部署与数据迁移

> 通知重试（最多 3 次尝试，60s / 300s 退避）、Webhook HMAC 签名和测试说明见 [README.md](README.md)。

## 本机启动

在项目目录用 Python 3.12 执行一次 `python -m pip install -r requirements.txt`，之后双击 `Healthchecks.cmd`，或执行 `python start.py`。启动器仅监听本机 8000 端口，运行 Waitress 和监控线程。首次安装按提示创建管理员。保留运行窗口，按 Ctrl+C 可停止。已有正常服务时再次双击会打开浏览器。

访问 http://127.0.0.1:8000/healthz/ 可检查服务。扫描进程超过 30 秒没有更新时，接口返回 503。后台每 5 秒检查到期任务，监控面板每 15 秒更新。SQLite 表结构升级前会在 .local 目录中生成带时间戳的备份。此目录还保存本机密钥和数据库选择，勿对外分享。

## Windows 迁移快捷入口

先停掉本项目的全部服务。准备好本机 MySQL 的空库后在 PowerShell 运行 `.\Healthchecks.cmd --import-mysql`。默认连接 127.0.0.1:3306，按提示输入库名、账号、密码。成功后启动器会在 .local/mysql.json 记住连接目标，密码只供本次使用。以后双击会提示重新输入密码，或读取 HC_MYSQL_PASSWORD。要切回 SQLite，停止服务后将 .local/mysql.json 改名，并清除 HC_MYSQL_* 环境变量。切回前请保留 MySQL 上新增的记录。

下方手动命令使用环境变量，适用于独立运行的 Web 与监控进程。请勿同时启动两套服务。

默认使用项目目录的 SQLite 文件。Web 和后台进程需使用同一份数据库设置。

## 从 SQLite 迁移到本机 MySQL

1. 停止本项目的 Web 和 sendalerts 进程，确保待发通知均已处理。先让 SQLite 执行 `python manage.py migrate`，保存一份 db.sqlite3 备份。
2. 准备一个空的 utf8mb4 数据库和有建表、读写权限的项目账号。为当前终端配置 `HC_MYSQL_HOST`、`HC_MYSQL_DATABASE`、`HC_MYSQL_USER`、`HC_MYSQL_PASSWORD` 和可选的 `HC_MYSQL_PORT`（默认 3306）。使用本机环境变量管理密码。
3. 在同一 PowerShell 窗口执行以下命令，逐步检查是否成功。

```powershell
python manage.py migrate --noinput
$env:HC_SQLITE_SOURCE = (Resolve-Path .\db.sqlite3).Path
python manage.py import_sqlite
Remove-Item Env:HC_SQLITE_SOURCE
```

导入命令只读打开源库，复制用户、组、权限关联、管理日志及全部监控业务表，保留 ID、密码散列和心跳地址。目标已有业务记录或源库有待发通知时停止。会话需重新登录。切换后，启动 Web 和监控进程的终端都需要上述 MySQL 变量。恢复 SQLite 时先停止两个进程，再移除 MySQL 变量并重启。切换后产生的 MySQL 数据需另行保留。

## Docker Compose

部署文件包含 MySQL、迁移任务、Gunicorn Web 服务和 sendalerts 进程。容器数据库独立存储在 mysql-data 卷。主机端口为 127.0.0.1:8000，启动前释放此端口并停掉此前使用同一批检查项的监控进程。

首次部署生成独立的密钥和数据库密码，妥善保留供以后启动使用。以下命令在当前 PowerShell 目录创建新的 .env，已有文件时会停止。

```powershell
python -c "import secrets; print('HC_SECRET_KEY='+secrets.token_urlsafe(48), 'HC_MYSQL_PASSWORD='+secrets.token_urlsafe(32), sep=chr(10), file=open('.env','x'))"
docker compose config --quiet
docker compose build
docker compose run --rm migrate
```

若从现有 SQLite 导入，请在首次启动 Web 前执行以下命令。

```powershell
docker compose run --rm --no-deps -v "${PWD}/db.sqlite3:/source.sqlite3:ro" -e HC_SQLITE_SOURCE=/source.sqlite3 web python manage.py import_sqlite
```

全新安装可用 `docker compose run --rm --no-deps web python manage.py createsuperuser` 创建账号。随后执行 `docker compose up -d`，通过 `docker compose ps` 查看运行状态，通过 `docker compose logs worker` 查看监控输出。浏览器访问 http://127.0.0.1:8000/ 。

未配置 HC_SMTP_HOST 时邮件保存为本地预览。使用真实邮件需同时配置 HC_SMTP_PORT、HC_SMTP_USER、HC_SMTP_PASSWORD、HC_FROM_EMAIL。默认使用 STARTTLS，若使用隐式 TLS 设置 HC_SMTP_SSL=1。

使用 HTTPS 时，让可信反向代理终止 TLS 并覆盖 X-Forwarded-Proto，限制后端仅接受代理流量。随后将 HC_HTTPS 设为 1，在 HC_ALLOWED_HOSTS 中填入域名和 127.0.0.1。启用后会使用安全 Cookie 和 HTTPS 重定向。默认本机访问使用 HTTP。

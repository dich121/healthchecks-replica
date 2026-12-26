"""Start the local dashboard and monitor together on 127.0.0.1."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import webbrowser
from contextlib import closing
from datetime import datetime
from getpass import getpass
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

from waitress import create_server
from monitor.local import DATA, local_key


ROOT = Path(__file__).resolve().parent
ADDRESS = "http://127.0.0.1:8000/"
PROFILE = DATA / "mysql.json"


def already_running():
    try:
        with build_opener(ProxyHandler({})).open(ADDRESS + "healthz/", timeout=2) as response:
            return response.read(100) == b'{"status": "ok"}'
    except HTTPError as error:
        raise SystemExit("8000 端口已有服务，请先检查其运行状态。") from error
    except URLError:
        return False


def configure_mysql():
    env = os.environ
    if PROFILE.exists() and not env.get("HC_MYSQL_HOST"):
        profile = json.loads(PROFILE.read_text(encoding="utf-8"))
        for name in ("HOST", "PORT", "DATABASE", "USER"):
            env["HC_MYSQL_" + name] = profile[name]
    if not env.get("HC_MYSQL_HOST"):
        env["HC_MYSQL_HOST"] = "127.0.0.1"
    for variable, label in [("HC_MYSQL_DATABASE", "数据库名"), ("HC_MYSQL_USER", "用户名")]:
        if not env.get(variable):
            env[variable] = input(f"MySQL {label}：").strip()
    if not env.get("HC_MYSQL_PASSWORD"):
        if not sys.stdin.isatty():
            raise SystemExit("请在交互式终端中运行，或设置 HC_MYSQL_PASSWORD。")
        env["HC_MYSQL_PASSWORD"] = getpass("MySQL 密码：")
    if not all(env.get("HC_MYSQL_" + key) for key in ("DATABASE", "USER", "PASSWORD")):
        raise SystemExit("连接信息不完整，已停止启动。")


def backup_sqlite():
    source = ROOT / "db.sqlite3"
    backup = DATA / datetime.now().strftime("backup-%Y%m%d-%H%M%S-%f.sqlite3")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
            if copy.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise SystemExit("备份校验失败，已停止。")
    print(f"SQLite 备份已保存至 {backup}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysql", action="store_true", help="使用已有的 MySQL 库")
    parser.add_argument("--import-mysql", action="store_true", help="将本地数据复制到指定的空 MySQL 库并启动")
    parser.add_argument("--no-browser", action="store_true", help="仅启动服务")
    args = parser.parse_args()
    os.chdir(ROOT)
    if already_running():
        if args.import_mysql or args.mysql or args.no_browser:
            raise SystemExit("已有实例运行，切换数据库前请先停止原实例。")
        webbrowser.open(ADDRESS)
        return
    DATA.mkdir(exist_ok=True, mode=0o700)
    if args.mysql or args.import_mysql or os.getenv("HC_MYSQL_HOST") or PROFILE.exists():
        configure_mysql()
    os.environ["DJANGO_SETTINGS_MODULE"] = "monitor.settings"
    os.environ["HC_DEBUG"] = "0"
    if not os.getenv("HC_SECRET_KEY"):
        os.environ["HC_SECRET_KEY"] = local_key()
    if args.import_mysql:
        os.environ["HC_SQLITE_SOURCE"] = str(ROOT / "db.sqlite3")

    import django
    django.setup()
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from django.db import connection, connections
    from django.db.migrations.executor import MigrationExecutor
    from checks.management.commands.sendalerts import Command

    call_command("collectstatic", interactive=False, verbosity=0)
    server = create_server(get_wsgi_application(), host="127.0.0.1", port=8000)
    stop = Event()
    try:
        if args.import_mysql:
            if connection.introspection.table_names():
                raise SystemExit("目标库已有数据表，请使用空库。")
            backup_sqlite()
            source_env = {key: value for key, value in os.environ.items() if not key.startswith("HC_MYSQL_")}
            subprocess.run([sys.executable, "manage.py", "migrate", "--noinput"], env=source_env, check=True)
        executor = MigrationExecutor(connection)
        if executor.migration_plan(executor.loader.graph.leaf_nodes()):
            if connection.vendor == "sqlite" and connection.introspection.table_names():
                backup_sqlite()
            call_command("migrate", interactive=False)
        if args.import_mysql:
            call_command("import_sqlite")
            profile = {key: connection.settings_dict[key] for key in ("HOST", "PORT", "USER")}
            profile["DATABASE"] = connection.settings_dict["NAME"]
            PROFILE.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
        if not args.no_browser:
            from django.contrib.auth import get_user_model
            if not get_user_model().objects.exists():
                print("首次启动，请先创建管理员账号。")
                call_command("createsuperuser")
        print(f"Healthchecks · {connection.vendor} · {ADDRESS}", flush=True)
        connections.close_all()
        worker = Thread(target=Command().run_loop, args=(stop,), name="monitor")
        worker.start()
        try:
            if not args.no_browser:
                webbrowser.open(ADDRESS)
            server.run()
        finally:
            stop.set()
            worker.join()
    finally:
        server.close()


if __name__ == "__main__":
    main()

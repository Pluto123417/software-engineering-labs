"""启动校园二手交易系统，管理数据库连接和超时检查。"""

import argparse
import sqlite3
import sys
from contextlib import closing
from getpass import getpass
from pathlib import Path
from threading import Event, Thread

from accounts import AccountError, AccountService
from database import connect, initialize
from reservations import ReservationService
from terminal import Terminal


def configure_admin(connection):
    """首次启动时由本机使用者设置管理员账号。"""
    if connection.execute("SELECT 1 FROM users WHERE role = 'ADMIN' LIMIT 1").fetchone():
        return
    print("首次启动，请配置初始管理员。账号留空可以暂时跳过。")
    account = input("管理员账号：").strip()
    if not account:
        return
    password = getpass("管理员密码：")
    if getpass("再次输入密码：") != password:
        raise AccountError("两次输入的密码不同，请重新启动后再设置")
    nickname = input("管理员昵称（回车使用默认值）：").strip() or "管理员"
    AccountService(connection).setup_admin(account, password, nickname)
    print("初始管理员已创建，请在菜单里登录。")


def watch_expiry(database_path, stop):
    """每分钟扫描一次预约，用独立连接执行写事务。"""
    with closing(connect(database_path)) as connection:
        reservations = ReservationService(connection)
        while not stop.wait(60):
            try:
                reservations.expire_due()
            except sqlite3.Error as error:
                # 数据库临时繁忙时留待下个周期重试。
                print(f"暂未完成预约超时检查：{error}", file=sys.stderr)


def run(data_dir):
    """初始化数据库，启动终端菜单和超时检查线程。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    database_path = data_dir / "market.db"
    with closing(connect(database_path)) as connection:
        initialize(connection)
        # 重启后先补处理到期预约，再显示主菜单。
        ReservationService(connection).expire_due()
        configure_admin(connection)
        stop = Event()
        worker = Thread(target=watch_expiry, args=(database_path, stop), daemon=True)
        worker.start()
        try:
            Terminal(connection, data_dir / "images").run()
        finally:
            stop.set()
            worker.join()


def main():
    """读取可选的数据目录参数并运行程序。"""
    parser = argparse.ArgumentParser(description="校园二手交易系统")
    parser.add_argument(
        "--data-dir", type=Path, default=Path(__file__).resolve().parent / "data",
        help="保存 SQLite 数据库和商品图片的目录",
    )
    args = parser.parse_args()
    try:
        run(args.data_dir)
    except (EOFError, KeyboardInterrupt):
        print("\n已退出程序。")
    except (AccountError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"启动失败：{error}\n")


if __name__ == "__main__":
    main()

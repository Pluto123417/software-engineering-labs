"""用临时数据库演示注册、登录失败锁定和管理员邀请。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from accounts import AccountError, AccountService
from database import connect, initialize


def demonstrate_lockout(service, account, correct_password):
    """连续输入错误密码，再尝试使用正确密码登录。"""
    for attempt in range(1, 6):
        try:
            service.login(account, "wrong-password")
        except AccountError as error:
            print(f"第 {attempt} 次登录：{error}")

    try:
        service.login(account, correct_password)
    except AccountError as error:
        print(f"锁定期间输入正确密码：{error}")


def main():
    """在临时库中依次验证普通账号及管理员相关操作。"""
    password = "Lab3-demo-pass"
    with TemporaryDirectory() as directory:
        database_path = Path(directory) / "market.db"
        with closing(connect(database_path)) as connection:
            initialize(connection)
            service = AccountService(connection)
            service.register("seller", password, "同学甲", "13800000001")
            seller = service.login("seller", password)
            print(f"登录成功：{seller.nickname} | {seller.role} | {seller.masked_phone}")

            admin = service.setup_admin("administrator", password, "管理员")
            invite = service.create_invite(admin.user_id)
            invited = service.register("reviewer", password, "审核员", invite_code=invite)
            print(f"使用邀请码注册：{invited.nickname} | {invited.role}")

            try:
                service.register("reviewer2", password, "另一位审核员", invite_code=invite)
            except AccountError as error:
                print(f"再次使用同一邀请码：{error}")

            demonstrate_lockout(service, seller.account, password)


if __name__ == "__main__":
    main()

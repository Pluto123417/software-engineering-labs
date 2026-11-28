"""在临时数据库验证一次完整的商品审核。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from accounts import AccountService
from database import connect, initialize
from products import ProductError, ProductForm, ProductService


def add_demo_users(connection):
    """通过账号模块注册并登录演示使用的三个账号。"""
    accounts = AccountService(connection)
    password = "Lab3-demo-pass"
    accounts.register("seller", password, "同学甲", "13800000001")
    accounts.register("other", password, "同学乙", "13800000002")
    accounts.setup_admin("administrator", password, "管理员")
    return (
        accounts.login("seller", password),
        accounts.login("other", password),
        accounts.login("administrator", password),
    )


def show_product(product):
    """显示商品当前状态和版本。"""
    print(f"{product.title} | {product.status} | 版本 {product.version}")


def main():
    """运行草稿、送审、审核和重新打开数据库的过程。"""
    # 从脚本位置回到项目根目录，取 UML 图片作为商品图片的测试样本。
    image_file = Path(__file__).resolve().parent.parent / "UML" / "UML类图.png"
    # 演示把数据库和图片放到临时目录，退出 with 时会自动清理。
    with TemporaryDirectory() as directory:
        root = Path(directory)
        database_path = root / "market.db"
        image_dir = root / "images"
        # closing 会在清理临时目录之前关闭 SQLite 连接，释放数据库文件。
        with closing(connect(database_path)) as connection:
            initialize(connection)
            seller, other, admin = add_demo_users(connection)
            service = ProductService(connection, image_dir)
            form = ProductForm(
                title="数据结构教材", description="书页完整，有少量批注。",
                category="教材书籍", price="35.00", condition="九成新", location="图书馆门口",
            )
            draft = service.save_draft(seller.user_id, form, image_files=[image_file])
            show_product(draft)
            # 每一步使用上一步返回的版本号，以便服务检查这个版本是否仍然有效。
            pending = service.submit_review(seller.user_id, draft.product_id, draft.version)
            show_product(pending)
            try:
                service.review(other.user_id, pending.product_id, pending.version, approved=True)
            except ProductError as error:
                print(f"普通用户尝试审核：{error}")
            published = service.review(admin.user_id, pending.product_id, pending.version, approved=True)
            show_product(published)

        # 关闭原连接后重开数据库，核对已发布的商品和操作日志是否已保存。
        with closing(connect(database_path)) as connection:
            service = ProductService(connection, image_dir)
            products = service.search_public(keyword="教材", category="教材书籍")
            print("重新打开数据库后，访客查到：" + products[0]["title"])
            logs = connection.execute("SELECT action FROM operation_logs ORDER BY log_id")
            print("操作日志：" + " → ".join(row["action"] for row in logs))


# 直接运行这个文件时才启动演示，其他模块可以导入其中的函数。
if __name__ == "__main__":
    main()

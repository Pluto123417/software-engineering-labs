"""在临时数据库验证一次完整的商品审核。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from database import connect, initialize
from products import ProductError, ProductForm, ProductService


def add_demo_users(connection):
    """准备三个只用于演示的账号。"""
    connection.executemany(
        """INSERT INTO users (user_id, account, password_hash, nickname, phone, role)
           VALUES (?, ?, '', ?, ?, ?)""",
        [
            (1, "seller", "同学甲", "13800000001", "USER"),
            (2, "other", "同学乙", "13800000002", "USER"),
            (3, "administrator", "管理员", "", "ADMIN"),
        ],
    )


def show_product(product):
    """显示商品当前状态和版本。"""
    print(f"{product.title} | {product.status} | 版本 {product.version}")


def main():
    """运行草稿、送审、审核和重新打开数据库的过程。"""
    image_file = Path(__file__).resolve().parent.parent / "UML" / "UML类图.png"
    with TemporaryDirectory() as directory:
        root = Path(directory)
        database_path = root / "market.db"
        image_dir = root / "images"
        with closing(connect(database_path)) as connection:
            initialize(connection)
            add_demo_users(connection)
            service = ProductService(connection, image_dir)
            form = ProductForm(
                title="数据结构教材", description="书页完整，有少量批注。",
                category="教材书籍", price="35.00", condition="九成新", location="图书馆门口",
            )
            draft = service.save_draft(1, form, image_files=[image_file])
            show_product(draft)
            pending = service.submit_review(1, draft.product_id, draft.version)
            show_product(pending)
            try:
                service.review(2, pending.product_id, pending.version, approved=True)
            except ProductError as error:
                print(f"普通用户尝试审核：{error}")
            published = service.review(3, pending.product_id, pending.version, approved=True)
            show_product(published)

        with closing(connect(database_path)) as connection:
            service = ProductService(connection, image_dir)
            products = service.search_public(keyword="教材", category="教材书籍")
            print("重新打开数据库后，访客查到：" + products[0]["title"])
            logs = connection.execute("SELECT action FROM operation_logs ORDER BY log_id")
            print("操作日志：" + " → ".join(row["action"] for row in logs))


if __name__ == "__main__":
    main()

"""演示一次从商品草稿到线下交易完成的完整流程。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from database import connect, initialize
from demo_product import add_demo_users
from management import ManagementService
from products import ProductForm, ProductService
from reservations import ReservationService
from terminal import yuan


def run_demo(database_path, image_dir, input_image):
    """用演示账号完成一笔交易，返回供重启验证的记录编号。"""
    with closing(connect(database_path)) as connection:
        initialize(connection)
        seller, buyer, admin = add_demo_users(connection)
        products = ProductService(connection, image_dir)
        reservations = ReservationService(connection)
        form = ProductForm(
            title="数据结构教材", description="书页完整，有少量批注。",
            category="教材书籍", price="35.00", condition="九成新", location="图书馆门口",
        )

        draft = products.save_draft(seller.user_id, form, image_files=[input_image])
        pending = products.submit_review(seller.user_id, draft.product_id, draft.version)
        published = products.review(admin.user_id, pending.product_id, pending.version, True)
        print(f"商品 {published.product_id} | {draft.status} → {pending.status} → {published.status}")

        # 原请求使用同一编号和版本重试，检查返回的预约编号是否相同。
        args = (buyer.user_id, published.product_id, published.version, "demo-request")
        first = reservations.reserve(*args)
        repeated = reservations.reserve(*args)
        if first.reservation_id is None or first != repeated:
            raise RuntimeError("预约演示失败")
        print(f"{first.message} | 预约 {first.reservation_id}")
        print(f"重复提交 | 返回同一个预约编号 {repeated.reservation_id}")

        trade = reservations.accept(seller.user_id, first.reservation_id)
        completed = reservations.complete(buyer.user_id, trade.trade_id)
        print(f"交易 {trade.trade_id} | {trade.status} → {completed.status} | 预约价 {yuan(trade.amount_cents)}")
        return published.product_id, first.reservation_id, buyer.user_id, admin.user_id


def show_saved_result(database_path, image_dir, product_id, reservation_id, buyer_id, admin_id):
    """重新打开数据库，读取真实保存的商品、预约、交易和统计。"""
    with closing(connect(database_path)) as connection:
        product = ProductService(connection, image_dir).details(product_id)
        reservation, trade = ReservationService(connection).reservation_details(buyer_id, reservation_id)
        print(f"重开数据库 | 商品 {product['status']} | 预约 {reservation.status} | 交易 {trade.status}")
        manager = ManagementService(connection)
        totals = manager.platform_stats(admin_id, category="教材书籍")
        print(f"统计 | 已完成 {totals['sales_count']} 笔 | 合计 {yuan(totals['amount_cents'])}")
        logs = manager.log_entries(admin_id, object_type="trade", object_id=trade.trade_id)
        print("交易日志 | " + " → ".join(row["action"] for row in reversed(logs)))


def main():
    """在独立临时库里运行演示。"""
    input_image = Path(__file__).resolve().parent.parent / "UML" / "UML类图.png"
    with TemporaryDirectory() as directory:
        root = Path(directory)
        database_path = root / "market.db"
        image_dir = root / "images"
        records = run_demo(database_path, image_dir, input_image)
        show_saved_result(database_path, image_dir, *records)


if __name__ == "__main__":
    main()

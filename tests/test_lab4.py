"""实验四：金额子功能、回归测试和二手交易流程。"""
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest
from PIL import Image

from database import connect, initialize
from demo_product import add_demo_users, main as demo_product_main
from demo_workflow import main as demo_workflow_main
from management import ManagementService
from products import ProductError, ProductForm, ProductService, parse_price
from reservations import ReservationService
from terminal import yuan


@pytest.mark.parametrize(("text", "expected"), [
    ("0.01", 1), ("1", 100), ("1.2", 120), ("1.23", 123),
    (" 35.00 ", 3500), ("9999.99", 999999), ("0001.01", 101),
    ("", None), ("0", None), ("10000", None), ("-1", None),
    ("1.234", None), ("1.", None), ("1e2", None), ("１", None),
])
def test_parse_price(text, expected):
    if expected is None:
        with pytest.raises(ProductError):
            parse_price(text)
    else:
        assert parse_price(text) == expected


def test_signed_yuan():
    actual = yuan(-1).split()[0]
    assert Decimal(actual) == Decimal("-0.01")


def test_demo_entrypoints(capsys):
    demo_product_main()
    demo_workflow_main()
    output = capsys.readouterr().out
    assert "访客查到：数据结构教材" in output
    assert "已完成 1 笔" in output


def test_sale_and_restart(tmp_path):
    db = tmp_path / "market.db"
    images = tmp_path / "images"
    input_image = tmp_path / "cover.png"
    Image.new("RGB", (8, 8), (180, 180, 180)).save(input_image)
    with closing(connect(db)) as conn:
        initialize(conn)
        seller, buyer, admin = add_demo_users(conn)
        products = ProductService(conn, images)
        reservations = ReservationService(conn)
        form = ProductForm("Café 教材", "笔记完整", "教材书籍", "35", "九成新", "图书馆")
        draft = products.save_draft(seller.user_id, form, image_files=[input_image])
        pending = products.submit_review(seller.user_id, draft.product_id, draft.version)
        live = products.review(admin.user_id, pending.product_id, pending.version, True)
        assert [r["product_id"] for r in products.search_public("CAFÉ")] == [live.product_id]
        args = buyer.user_id, live.product_id, live.version, "sale-test"
        first = reservations.reserve(*args)
        assert first.reservation_id is not None
        assert reservations.reserve(*args) == first
        trade = reservations.accept(seller.user_id, first.reservation_id)
        assert trade.amount_cents == 3500
        done = reservations.complete(buyer.user_id, trade.trade_id)
        assert done.status == "已完成"
        assert yuan(done.amount_cents) == "35.00 元"

    with closing(connect(db)) as conn:
        saved = ProductService(conn, images).details(live.product_id)
        assert saved["status"] == "已完成"
        assert saved["images"][0].is_file()
        reservation, saved_trade = ReservationService(conn).reservation_details(
            buyer.user_id, first.reservation_id
        )
        assert (reservation.status, saved_trade.status) == ("已完成", "已完成")
        management = ManagementService(conn)
        stats = management.platform_stats(admin.user_id, category="教材书籍")
        assert (stats["sales_count"], stats["amount_cents"]) == (1, 3500)
        logs = management.log_entries(admin.user_id, object_type="trade", object_id=trade.trade_id)
        assert "确认完成" in [row["action"] for row in logs]

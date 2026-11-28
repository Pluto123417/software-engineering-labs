"""商品草稿、审核和公开查询。"""

import json
import re
import warnings
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from database import now_text, write_transaction


DRAFT = "草稿"
PENDING = "待审核"
PUBLISHED = "已发布"
OFF_SHELF = "已下架"
CATEGORIES = ("教材书籍", "电子产品", "生活用品", "文体用品", "其他")
CONDITIONS = ("全新", "九成新", "八成新", "其他")
PUBLIC_STATES = (PUBLISHED, "已预约", "交易中", "已完成")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
PNG_HEADER = b"\x89PNG\r\n\x1a\n"
PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


class ProductError(ValueError):
    """可直接告诉操作者的商品业务错误。"""


@dataclass
class ProductForm:
    """保存草稿时，表单字段可以为空。"""

    title: str = ""
    description: str = ""
    category: str = ""
    price: str = ""
    condition: str = ""
    location: str = ""


@dataclass
class Product:
    """类图中的商品及商品表里与业务有关的字段。"""

    product_id: int
    seller_id: int
    title: str
    description: str
    category: str
    price_cents: int | None
    condition: str
    location: str
    status: str
    version: int
    public_visible: int
    violation_flag: int
    review_reason: str
    created_at: str
    first_published_at: str | None
    published_at: str | None


def parse_price(price):
    """把用户输入的元换算为整数分。"""
    price = price.strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", price):
        raise ProductError("价格须为正数，最多保留两位小数")
    amount = Decimal(price)
    if not Decimal("0.01") <= amount <= Decimal("9999.99"):
        raise ProductError("价格须在 0.01 到 9999.99 元之间")
    return int(amount * 100)


def read_image(file_path):
    """检查文件大小、扩展名以及 PNG 或 JPEG 的基本文件标记。"""
    file_path = Path(file_path)
    suffix = file_path.suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg"):
        raise ProductError("图片只支持 JPG 和 PNG")
    try:
        with file_path.open("rb") as image_file:
            content = image_file.read(MAX_IMAGE_BYTES + 1)
    except OSError as error:
        raise ProductError(f"无法读取图片：{file_path.name}") from error
    if len(content) > MAX_IMAGE_BYTES:
        raise ProductError("每张图片不得超过 5 MB")
    if suffix == ".png":
        valid = (
            len(content) >= 45
            and content.startswith(PNG_HEADER)
            and content[12:16] == b"IHDR"
            and content.endswith(PNG_END)
        )
    else:
        valid = (
            len(content) > 5
            and content.startswith(b"\xff\xd8\xff")
            and content.endswith(b"\xff\xd9")
        )
    if not valid:
        raise ProductError(f"图片文件内容和扩展名不符或文件不完整：{file_path.name}")
    return suffix, content


class ProductService:
    """从数据库核对身份和版本，并执行商品业务操作。"""

    def __init__(self, connection, image_dir):
        self.connection = connection
        self.image_dir = Path(image_dir)

    def save_draft(self, actor_id, form, product_id=None, version=None, image_files=None):
        """新建或修改草稿。传入图片列表时替换旧图片。"""
        values = self._draft_values(form)
        created_files = []
        replaced_files = []
        try:
            with write_transaction(self.connection):
                self._get_user(actor_id, "USER")
                if product_id is None:
                    previous = None
                    cursor = self.connection.execute(
                        """INSERT INTO products (
                            seller_id, title, description, category, price_cents,
                            condition, location, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (actor_id, *values, DRAFT, now_text()),
                    )
                    product_id = cursor.lastrowid
                else:
                    previous = self._owned_product(actor_id, product_id, version)
                    self._check_status(previous, DRAFT)
                    self.connection.execute(
                        """UPDATE products SET title = ?, description = ?, category = ?,
                           price_cents = ?, condition = ?, location = ?, version = version + 1
                           WHERE product_id = ?""",
                        (*values, product_id),
                    )
                if image_files is not None:
                    replaced_files = self._replace_images(product_id, image_files, created_files)
                product = self._get_product(product_id)
                self._log_change(actor_id, "保存草稿", previous, product)
        except Exception:
            self._remove_files(created_files)
            raise
        self._remove_files(replaced_files)
        return product

    def submit_review(self, actor_id, product_id, version):
        """卖家提交完整的本人草稿。"""
        with write_transaction(self.connection):
            seller = self._get_user(actor_id, "USER")
            product = self._owned_product(actor_id, product_id, version)
            self._check_status(product, DRAFT)
            self._check_complete(product, seller["phone"])
            return self._change_status(actor_id, product, PENDING, "提交审核")

    def review(self, actor_id, product_id, version, approved, reason=""):
        """管理员通过或驳回一条待审核商品。"""
        reason = reason.strip()
        if not approved and not reason:
            raise ProductError("驳回时请填写原因")
        with write_transaction(self.connection):
            self._get_user(actor_id, "ADMIN")
            product = self._get_product(product_id)
            self._check_version(product, version)
            self._check_status(product, PENDING)
            if approved:
                return self._change_status(actor_id, product, PUBLISHED, "审核通过", reason)
            return self._change_status(actor_id, product, DRAFT, "审核驳回", reason)

    def withdraw_review(self, actor_id, product_id, version):
        """卖家撤回本人的待审核商品。"""
        return self._seller_change(actor_id, product_id, version, (PENDING,), DRAFT, "撤回审核")

    def reopen_draft(self, actor_id, product_id, version):
        """卖家把已发布或已下架的商品转为草稿，以便修改和重新送审。"""
        return self._seller_change(
            actor_id, product_id, version, (PUBLISHED, OFF_SHELF), DRAFT, "转回草稿"
        )

    def take_off_shelf(self, actor_id, product_id, version):
        """卖家主动下架本人的已发布商品。"""
        return self._seller_change(
            actor_id, product_id, version, (PUBLISHED,), OFF_SHELF, "卖家下架"
        )

    def list_mine(self, actor_id):
        """列出卖家自己的草稿及其他商品。"""
        self._get_user(actor_id, "USER")
        rows = self.connection.execute(
            "SELECT * FROM products WHERE seller_id = ? ORDER BY product_id DESC", (actor_id,)
        )
        return [Product(**dict(row)) for row in rows]

    def list_pending(self, actor_id):
        """列出管理员可以审核的商品。"""
        self._get_user(actor_id, "ADMIN")
        rows = self.connection.execute(
            "SELECT * FROM products WHERE status = ? ORDER BY product_id", (PENDING,)
        )
        return [Product(**dict(row)) for row in rows]

    def search_public(
        self, keyword="", category="", minimum="", maximum="", status="", order="latest"
    ):
        """公开查询只返回展示所需的字段，多个筛选条件同时生效。"""
        sort_orders = {
            "latest": "p.published_at DESC, p.product_id DESC",
            "low": "p.price_cents ASC, p.product_id DESC",
            "high": "p.price_cents DESC, p.product_id DESC",
        }
        if order not in sort_orders:
            raise ProductError("排序方式无效")
        if category and category not in CATEGORIES:
            raise ProductError("请选择有效的分类")
        if status and status not in PUBLIC_STATES:
            raise ProductError("请选择有效的公开状态")
        min_cents = parse_price(minimum) if minimum.strip() else None
        max_cents = parse_price(maximum) if maximum.strip() else None
        if min_cents is not None and max_cents is not None and min_cents > max_cents:
            raise ProductError("最低价不得高于最高价")

        clauses = ["p.public_visible = 1", "p.status IN (?, ?, ?, ?)"]
        params = list(PUBLIC_STATES)
        keyword = keyword.strip()
        if keyword:
            clauses.append(
                "(instr(lower(p.title), lower(?)) OR instr(lower(p.description), lower(?)))"
            )
            params.extend((keyword, keyword))
        for column, operator, value in (
            ("category", "=", category or None),
            ("price_cents", ">=", min_cents),
            ("price_cents", "<=", max_cents),
            ("status", "=", status or None),
        ):
            if value is not None:
                clauses.append(f"p.{column} {operator} ?")
                params.append(value)
        query = """SELECT p.product_id, p.title, p.description, p.category, p.price_cents,
                          p.condition, p.location, p.status, p.version, p.published_at,
                          u.nickname AS seller_nickname
                   FROM products p JOIN users u ON p.seller_id = u.user_id"""
        query += " WHERE " + " AND ".join(clauses) + " ORDER BY " + sort_orders[order]
        return [dict(row) for row in self.connection.execute(query, params)]

    def _draft_values(self, form):
        if form.category and form.category not in CATEGORIES:
            raise ProductError("请选择有效的分类")
        if form.condition and form.condition not in CONDITIONS:
            raise ProductError("请选择有效的成色")
        return (
            form.title.strip(), form.description.strip(), form.category,
            parse_price(form.price) if form.price.strip() else None,
            form.condition, form.location.strip(),
        )

    def _replace_images(self, product_id, image_files, created_files):
        if len(image_files) > 5:
            raise ProductError("商品最多可以保存 5 张图片")
        old_rows = self.connection.execute(
            "SELECT file_path FROM product_images WHERE product_id = ?", (product_id,)
        )
        replaced_files = [self.image_dir / row["file_path"] for row in old_rows]
        self.connection.execute("DELETE FROM product_images WHERE product_id = ?", (product_id,))
        for sort_order, source_path in enumerate(image_files, start=1):
            suffix, content = read_image(source_path)
            self.image_dir.mkdir(parents=True, exist_ok=True)
            name = uuid4().hex + suffix
            target = self.image_dir / name
            created_files.append(target)
            target.write_bytes(content)
            self.connection.execute(
                "INSERT INTO product_images (product_id, file_path, sort_order) VALUES (?, ?, ?)",
                (product_id, name, sort_order),
            )
        return replaced_files

    def _remove_files(self, file_paths):
        for file_path in file_paths:
            try:
                file_path.unlink(missing_ok=True)
            except OSError as error:
                warnings.warn(f"图片文件清理失败：{error}", stacklevel=2)

    def _check_complete(self, product, phone):
        required = {
            "标题": product.title,
            "商品描述": product.description,
            "分类": product.category,
            "价格": product.price_cents,
            "成色": product.condition,
            "校内交易地点": product.location,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ProductError("送审前请填写：" + "、".join(missing))
        if not re.fullmatch(r"[0-9]{11}", phone):
            raise ProductError("送审前请填写 11 位手机号")
        images = list(self.connection.execute(
            "SELECT file_path FROM product_images WHERE product_id = ?", (product.product_id,)
        ))
        if not 1 <= len(images) <= 5:
            raise ProductError("送审前请保存 1 到 5 张商品图片")
        for image in images:
            read_image(self.image_dir / image["file_path"])

    def _seller_change(self, actor_id, product_id, version, allowed, status, action):
        with write_transaction(self.connection):
            self._get_user(actor_id, "USER")
            product = self._owned_product(actor_id, product_id, version)
            self._check_status(product, *allowed)
            return self._change_status(actor_id, product, status, action)

    def _change_status(self, actor_id, product, status, action, reason=""):
        self.connection.execute(
            """UPDATE products SET status = ?, version = version + 1,
               public_visible = ?, review_reason = ? WHERE product_id = ?""",
            (status, int(status == PUBLISHED), reason, product.product_id),
        )
        if status == PUBLISHED:
            published_at = now_text()
            self.connection.execute(
                """UPDATE products SET first_published_at = COALESCE(first_published_at, ?),
                   published_at = ? WHERE product_id = ?""",
                (published_at, published_at, product.product_id),
            )
        updated = self._get_product(product.product_id)
        self._log_change(actor_id, action, product, updated, reason)
        return updated

    def _get_user(self, actor_id, role):
        user = self.connection.execute(
            "SELECT role, phone FROM users WHERE user_id = ?", (actor_id,)
        ).fetchone()
        if user is None or user["role"] != role:
            raise ProductError("当前用户无权执行此操作")
        return user

    def _get_product(self, product_id):
        row = self.connection.execute(
            "SELECT * FROM products WHERE product_id = ?", (product_id,)
        ).fetchone()
        if row is None:
            raise ProductError("商品不存在")
        return Product(**dict(row))

    def _owned_product(self, actor_id, product_id, version):
        product = self._get_product(product_id)
        if product.seller_id != actor_id:
            raise ProductError("只能操作自己发布的商品")
        self._check_version(product, version)
        return product

    def _check_status(self, product, *allowed):
        if product.status not in allowed:
            raise ProductError(f"商品当前为{product.status}，无法执行此操作")

    def _check_version(self, product, version):
        if product.version != version:
            raise ProductError("商品信息已更新，请刷新后重试")

    def _log_change(self, actor_id, action, before, after, reason=""):
        def snapshot(product):
            if product is None:
                return None
            return json.dumps({
                "title": product.title,
                "price_cents": product.price_cents,
                "status": product.status,
                "version": product.version,
            }, ensure_ascii=False)

        self.connection.execute(
            """INSERT INTO operation_logs (
                   actor_id, object_type, object_id, action, before_data, after_data, reason,
                   created_at
               ) VALUES (?, 'product', ?, ?, ?, ?, ?, ?)""",
            (actor_id, after.product_id, action, snapshot(before), snapshot(after), reason, now_text()),
        )

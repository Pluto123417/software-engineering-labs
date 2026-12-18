"""商品草稿、审核和公开查询。"""

import re
import warnings
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from database import now_text, record_log, write_transaction


DRAFT = "草稿"
PENDING = "待审核"
PUBLISHED = "已发布"
OFF_SHELF = "已下架"
CATEGORIES = ("教材书籍", "电子产品", "生活用品", "文体用品", "其他")
CONDITIONS = ("全新", "九成新", "八成新", "其他")
PUBLIC_STATES = (PUBLISHED, "已预约", "交易中", "已完成")
PRODUCT_STATES = (DRAFT, PENDING, *PUBLIC_STATES, OFF_SHELF)
MAX_IMAGE_BYTES = 5 * 1024 * 1024
# PNG 文件的固定开头和结尾标记，用来检查图片的基本格式。
PNG_HEADER = b"\x89PNG\r\n\x1a\n"
PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


class ProductError(ValueError):
    """可直接告诉操作者的商品业务错误。"""


# dataclass 根据字段定义自动生成构造函数，方便用表单值创建对象。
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
    # 整段输入须是整数，或小数点后带一到两位数字的金额。
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", price):
        raise ProductError("价格须为正数，最多保留两位小数")
    # Decimal 按十进制计算金额，乘以 100 后可准确得到整数分。
    amount = Decimal(price)
    if not Decimal("0.01") <= amount <= Decimal("9999.99"):
        raise ProductError("价格须在 0.01 到 9999.99 元之间")
    return int(amount * 100)


def read_image(file_path):
    """检查图片的大小和基本格式，返回小写扩展名和文件内容。"""
    file_path = Path(file_path)
    suffix = file_path.suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg"):
        raise ProductError("图片只支持 JPG 和 PNG")
    try:
        with file_path.open("rb") as image_file:
            # 多读一个字节即可判断是否超出上限，避免把大文件全部读进内存。
            content = image_file.read(MAX_IMAGE_BYTES + 1)
    except OSError as error:
        raise ProductError(f"无法读取图片：{file_path.name}") from error
    if len(content) > MAX_IMAGE_BYTES:
        raise ProductError("每张图片不得超过 5 MB")
    if suffix == ".png":
        # PNG 签名后应是 IHDR 图像头，文件末尾应是 IEND。
        valid = (
            len(content) >= 45
            and content.startswith(PNG_HEADER)
            and content[12:16] == b"IHDR"
            and content.endswith(PNG_END)
        )
    else:
        # JPEG 具有固定的开头字节和结束标记。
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
        """记录商品模块所用的数据库连接和图片保存目录。"""
        self.connection = connection
        self.image_dir = Path(image_dir)

    def save_draft(self, actor_id, form, product_id=None, version=None, image_files=None):
        """按商品编号新建或修改草稿，传入图片列表时替换旧图片。"""
        values = self._draft_values(form)
        # 新旧文件分别记录，便于根据事务结果决定清理哪一组文件。
        created_files = []
        replaced_files = []
        try:
            with write_transaction(self.connection):
                self._get_user(actor_id, "USER")
                if product_id is None:
                    previous = None
                    # *values 把表单字段依次展开，对应 SQL 中的问号占位符。
                    cursor = self.connection.execute(
                        """INSERT INTO products (
                            seller_id, title, description, category, price_cents,
                            condition, location, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (actor_id, *values, DRAFT, now_text()),
                    )
                    # lastrowid 是 SQLite 刚分配的商品编号，用来关联后面的图片和日志。
                    product_id = cursor.lastrowid
                else:
                    # 修改前同时核对商品的所有者、版本和当前状态。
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
            # SQLite 只回滚数据库记录，本次新写入的图片需要另外清理。
            self._remove_files(created_files)
            raise
        # 事务提交后，数据库已指向新图片，这时可以清理被替换的旧图片。
        self._remove_files(replaced_files)
        return product

    def submit_review(self, actor_id, product_id, version):
        """卖家提交完整的本人草稿。"""
        with write_transaction(self.connection):
            seller = self._get_user(actor_id, "USER")
            product = self._owned_product(actor_id, product_id, version)
            self._check_status(product, DRAFT)
            # 草稿可以缺少字段，送审是检查商品资料是否齐全的时机。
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
            # 此处在事务内重新核对版本和状态，以发现审核前已被撤回的商品。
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
        # 每条数据库记录转成字典后，** 按字段名传给 Product。
        return [Product(**dict(row)) for row in rows]

    def list_pending(self, actor_id):
        """列出管理员可以审核的商品。"""
        self._get_user(actor_id, "ADMIN")
        rows = self.connection.execute(
            "SELECT * FROM products WHERE status = ? ORDER BY product_id", (PENDING,)
        )
        return [Product(**dict(row)) for row in rows]

    def list_for_admin(self, actor_id):
        """列出可以复查或处理违规的商品。"""
        self._get_user(actor_id, "ADMIN")
        rows = self.connection.execute(
            "SELECT * FROM products WHERE status <> ? ORDER BY product_id DESC", (DRAFT,)
        )
        return [Product(**dict(row)) for row in rows]

    def details(self, product_id, actor_id=None):
        """读取公开商品或有权限查看的本人商品，并附带图片路径。"""
        row = self.connection.execute(
            """SELECT p.*, u.nickname AS seller_nickname FROM products p
               JOIN users u ON u.user_id = p.seller_id WHERE p.product_id = ?""",
            (product_id,),
        ).fetchone()
        if row is None:
            raise ProductError("商品不存在或不可查看")

        public = bool(row["public_visible"]) and row["status"] in PUBLIC_STATES
        own = actor_id is not None and row["seller_id"] == actor_id
        admin = False
        if actor_id is not None:
            actor = self.connection.execute(
                "SELECT role FROM users WHERE user_id = ?", (actor_id,)
            ).fetchone()
            admin = actor is not None and actor["role"] == "ADMIN"
        can_manage = own or (admin and row["status"] != DRAFT)
        if not (public or can_manage):
            raise ProductError("商品不存在或不可查看")

        fields = (
            "product_id", "title", "description", "category", "price_cents", "condition",
            "location", "status", "version", "published_at", "seller_nickname",
        )
        result = {field: row[field] for field in fields}
        if can_manage:
            result["review_reason"] = row["review_reason"]
            result["violation_flag"] = row["violation_flag"]
        images = self.connection.execute(
            "SELECT file_path FROM product_images WHERE product_id = ? ORDER BY sort_order",
            (product_id,),
        )
        result["images"] = [self.image_dir / image["file_path"] for image in images]
        return result

    def search_public(
        self, keyword="", category="", minimum="", maximum="", status="", order="latest"
    ):
        """公开查询只返回展示所需的字段，多个筛选条件同时生效。"""
        # 排序字段和方向由程序预设，调用方用短名称选择其中一种。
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

        # clauses 保存查询条件，params 按出现顺序保存每个问号对应的值。
        clauses = ["p.public_visible = 1", "p.status IN (?, ?, ?, ?)"]
        params = list(PUBLIC_STATES)
        keyword = keyword.strip()
        if keyword:
            # 标题和描述有一项包含关键词即可命中，这两个条件用 OR 连接。
            clauses.append(
                "(instr(casefold(p.title), casefold(?)) OR instr(casefold(p.description), casefold(?)))"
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
        # 用 AND 合并各项筛选，保证返回的商品同时满足选中的条件。
        query += " WHERE " + " AND ".join(clauses) + " ORDER BY " + sort_orders[order]
        return [dict(row) for row in self.connection.execute(query, params)]

    def _draft_values(self, form):
        """清理并检查草稿字段，按数据库写入顺序返回各项的值。"""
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
        """更新商品的图片记录，返回提交后可清理的旧文件路径。"""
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
            # 随机文件名可避免两次上传同名图片时覆盖文件。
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
        """清理给定的图片文件，清理失败时发出警告。"""
        for file_path in file_paths:
            try:
                file_path.unlink(missing_ok=True)
            except OSError as error:
                warnings.warn(f"图片文件清理失败：{error}", stacklevel=2)

    def _check_complete(self, product, phone):
        """送审前检查必填字段、卖家手机号和对应的图片文件。"""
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
        # 重新读取文件，确认数据库中的图片记录指向可用的文件。
        for image in images:
            read_image(self.image_dir / image["file_path"])

    def _seller_change(self, actor_id, product_id, version, allowed, status, action):
        """集中处理卖家撤回、转回草稿或下架时共有的检查与状态更新。"""
        with write_transaction(self.connection):
            self._get_user(actor_id, "USER")
            product = self._owned_product(actor_id, product_id, version)
            self._check_status(product, *allowed)
            return self._change_status(actor_id, product, status, action)

    def _change_status(self, actor_id, product, status, action, reason=""):
        """在调用方开启的事务内更新商品状态、版本并写操作日志。"""
        # int 把发布条件的真假转成数据库使用的 1 或 0。
        self.connection.execute(
            """UPDATE products SET status = ?, version = version + 1,
               public_visible = ?, review_reason = ? WHERE product_id = ?""",
            (status, int(status == PUBLISHED), reason, product.product_id),
        )
        if status == PUBLISHED:
            published_at = now_text()
            # COALESCE 优先使用已有的首次发布时间。本次发布时间每次发布都更新。
            self.connection.execute(
                """UPDATE products SET first_published_at = COALESCE(first_published_at, ?),
                   published_at = ? WHERE product_id = ?""",
                (published_at, published_at, product.product_id),
            )
        updated = self._get_product(product.product_id)
        self._log_change(actor_id, action, product, updated, reason)
        return updated

    def _get_user(self, actor_id, role):
        """从数据库读取操作者资料，并检查是否具备要求的角色。"""
        user = self.connection.execute(
            "SELECT role, phone FROM users WHERE user_id = ?", (actor_id,)
        ).fetchone()
        if user is None or user["role"] != role:
            raise ProductError("当前用户无权执行此操作")
        return user

    def _get_product(self, product_id):
        """按编号读取一件商品，找不到时给出业务错误。"""
        row = self.connection.execute(
            "SELECT * FROM products WHERE product_id = ?", (product_id,)
        ).fetchone()
        if row is None:
            raise ProductError("商品不存在")
        return Product(**dict(row))

    def _owned_product(self, actor_id, product_id, version):
        """读取商品，并确认它属于当前卖家且版本仍然有效。"""
        product = self._get_product(product_id)
        if product.seller_id != actor_id:
            raise ProductError("只能操作自己发布的商品")
        self._check_version(product, version)
        return product

    def _check_status(self, product, *allowed):
        """检查商品当前状态是否属于该操作允许的状态。"""
        if product.status not in allowed:
            raise ProductError(f"商品当前为{product.status}，无法执行此操作")

    def _check_version(self, product, version):
        """比较调用者看到的版本和当前版本，提示旧页面刷新。"""
        if product.version != version:
            raise ProductError("商品信息已更新，请刷新后重试")

    def _log_change(self, actor_id, action, before, after, reason=""):
        """将商品修改前后的主要字段和处理原因写入操作日志。"""
        def snapshot(product):
            """摘取商品的主要字段，供日志保存。"""
            if product is None:
                # 新建草稿时没有商品旧记录，日志的修改前字段为空。
                return None
            return {
                "title": product.title,
                "price_cents": product.price_cents,
                "status": product.status,
                "version": product.version,
            }

        record_log(
            self.connection, actor_id, "product", after.product_id, action,
            before=snapshot(before), after=snapshot(after), reason=reason,
        )

"""违规处理、交易备注、统计和日志查询。"""

from datetime import date

from accounts import ADMIN, USER
from database import record_log, write_transaction
from products import CATEGORIES, OFF_SHELF, PRODUCT_STATES
from reservations import CANCELLED, COMPLETED, CONFIRMED, EXPIRED, WAITING, ReservationService


class ManagementError(ValueError):
    """统计、日志或后台操作的业务提示。"""


class ManagementService:
    """用已经保存的业务数据提供管理功能和个人统计。"""

    def __init__(self, connection):
        """共享数据库连接，使违规处理可以同时修改关联记录。"""
        self.connection = connection
        self.reservations = ReservationService(connection)

    def flag_product(self, actor_id, product_id, version, reason):
        """处理违规商品，并保留已经完成的交易历史。"""
        reason = reason.strip()
        if not reason:
            raise ManagementError("请填写违规原因")
        with write_transaction(self.connection):
            self._require_role(actor_id, ADMIN)
            product = self.connection.execute(
                "SELECT * FROM products WHERE product_id = ?", (product_id,)
            ).fetchone()
            if product is None:
                raise ManagementError("商品不存在")
            if product["version"] != version:
                raise ManagementError("商品信息已更新，请刷新后重试")

            current = product["status"]
            status = COMPLETED if current == COMPLETED else OFF_SHELF
            self.reservations.invalidate_for_product(actor_id, product_id, reason)
            self.connection.execute(
                """UPDATE products SET status = ?, public_visible = 0, violation_flag = 1,
                          review_reason = ?, version = version + 1 WHERE product_id = ?""",
                (status, reason, product_id),
            )
            record_log(
                self.connection, actor_id, "product", product_id, "违规处理",
                before={"status": current, "public_visible": product["public_visible"]},
                after={"status": status, "public_visible": 0, "violation_flag": 1}, reason=reason,
            )
            if status == COMPLETED:
                # 完成后的违规说明写进交易日志，买卖双方都能在自己的记录里看到。
                trade = self.connection.execute(
                    """SELECT t.trade_id FROM trades t JOIN reservations r USING (reservation_id)
                       WHERE r.product_id = ? AND t.status = ?""",
                    (product_id, COMPLETED),
                ).fetchone()
                if trade is not None:
                    record_log(self.connection, actor_id, "trade", trade["trade_id"],
                               "商品违规说明", after={"status": COMPLETED}, reason=reason)
            return status

    def add_trade_note(self, actor_id, trade_id, applicant, reason):
        """为已结束的交易追加说明，登记申请人和处理原因。"""
        applicant = applicant.strip()
        reason = reason.strip()
        if not applicant or not reason:
            raise ManagementError("请填写申请人和说明内容")
        with write_transaction(self.connection):
            self._require_role(actor_id, ADMIN)
            trade = self.connection.execute(
                "SELECT status FROM trades WHERE trade_id = ?", (trade_id,)
            ).fetchone()
            if trade is None or trade["status"] not in (COMPLETED, CANCELLED, EXPIRED):
                raise ManagementError("只有已结束的交易可以追加说明")
            record_log(self.connection, actor_id, "trade", trade_id, "追加交易说明",
                       after={"申请人": applicant, "status": trade["status"]}, reason=reason)

    def personal_stats(self, actor_id):
        """汇总普通用户作为买家和卖家时各自的数据。"""
        self._require_role(actor_id, USER)
        buyer_rows = self.connection.execute(
            """SELECT status, COUNT(*) AS count FROM reservations
               WHERE buyer_id = ? AND status IN (?, ?, ?) GROUP BY status""",
            (actor_id, WAITING, CONFIRMED, COMPLETED),
        )
        buyer_counts = {row["status"]: row["count"] for row in buyer_rows}
        product_rows = self.connection.execute(
            "SELECT status, COUNT(*) AS count FROM products WHERE seller_id = ? GROUP BY status",
            (actor_id,),
        )
        product_counts = {row["status"]: row["count"] for row in product_rows}
        sales = self.connection.execute(
            """SELECT COUNT(*) AS count, COALESCE(SUM(t.amount_cents), 0) AS total
               FROM trades t JOIN reservations r USING (reservation_id)
               WHERE r.seller_id = ? AND t.status = ?""",
            (actor_id, COMPLETED),
        ).fetchone()
        return {
            "buyer_counts": {
                "待卖家确认": buyer_counts.get(WAITING, 0),
                "交易中": buyer_counts.get(CONFIRMED, 0),
                "已完成": buyer_counts.get(COMPLETED, 0),
            },
            "product_counts": {state: product_counts.get(state, 0) for state in PRODUCT_STATES},
            "sales_count": sales["count"],
            "amount_cents": sales["total"],
        }

    def platform_stats(self, actor_id, category="", start="", end=""):
        """按当前商品分类及历史成交分类查询指定日期范围的统计。"""
        self._require_role(actor_id, ADMIN)
        if category and category not in CATEGORIES:
            raise ManagementError("请选择有效的分类")
        product_filters, product_params = self._date_filters("p.created_at", start, end)
        trade_filters, trade_params = self._date_filters("t.completed_at", start, end)
        if category:
            product_filters.append("p.category = ?")
            product_params.append(category)
            # 成交按预约时的分类归档，后续改商品不会影响历史统计。
            trade_filters.append("json_extract(r.snapshot, '$.category') = ?")
            trade_params.append(category)

        products = self.connection.execute(
            "SELECT p.status, COUNT(*) AS count FROM products p WHERE "
            + " AND ".join(["1 = 1", *product_filters]) + " GROUP BY p.status",
            product_params,
        )
        counts = {row["status"]: row["count"] for row in products}
        sales = self.connection.execute(
            """SELECT COUNT(*) AS count, COALESCE(SUM(t.amount_cents), 0) AS total
               FROM trades t JOIN reservations r USING (reservation_id) WHERE """
            + " AND ".join(["t.status = ?", *trade_filters]),
            [COMPLETED, *trade_params],
        ).fetchone()
        return {
            "product_counts": {state: counts.get(state, 0) for state in PRODUCT_STATES},
            "product_total": sum(counts.values()),
            "sales_count": sales["count"],
            "amount_cents": sales["total"],
        }

    def log_entries(self, actor_id, start="", end="", operator_id=None, object_type="", object_id=None):
        """查询符合日期及编号条件的日志，并按用户角色限制范围。"""
        role = self._role(actor_id)
        conditions, values = self._date_filters("l.created_at", start, end)
        if role == USER:
            # 普通用户只看到自己参与的记录，追加说明也归属相应的交易记录。
            conditions.append("""(
                (l.object_type = 'product' AND EXISTS (
                    SELECT 1 FROM products p
                    WHERE p.product_id = l.object_id AND p.seller_id = ?
                )) OR (l.object_type = 'reservation' AND EXISTS (
                    SELECT 1 FROM reservations r WHERE r.reservation_id = l.object_id
                    AND ? IN (r.buyer_id, r.seller_id)
                )) OR (l.object_type = 'trade' AND EXISTS (
                    SELECT 1 FROM trades t JOIN reservations r USING (reservation_id)
                    WHERE t.trade_id = l.object_id AND ? IN (r.buyer_id, r.seller_id)
                ))
            )""")
            values.extend((actor_id, actor_id, actor_id))
            conditions.append("""(
                json_extract(l.before_data, '$.status') IS NOT json_extract(l.after_data, '$.status')
                OR l.action IN ('违规处理', '追加交易说明', '商品违规说明')
            )""")
        if operator_id == 0:
            conditions.append("l.actor_id IS NULL")
        elif operator_id is not None:
            conditions.append("l.actor_id = ?")
            values.append(operator_id)
        if object_type:
            if object_type not in ("product", "reservation", "trade", "user"):
                raise ManagementError("日志对象类型无效")
            conditions.append("l.object_type = ?")
            values.append(object_type)
        if object_id is not None:
            conditions.append("l.object_id = ?")
            values.append(object_id)

        query = "SELECT l.* FROM operation_logs l WHERE " + " AND ".join(["1 = 1", *conditions])
        rows = self.connection.execute(query + " ORDER BY l.log_id DESC", values)
        return [dict(row) for row in rows]

    def _role(self, actor_id):
        """根据已经登录的编号查找角色。"""
        row = self.connection.execute(
            "SELECT role FROM users WHERE user_id = ?", (actor_id,)
        ).fetchone()
        if row is None:
            raise ManagementError("请登录后使用该功能")
        return row["role"]

    def _require_role(self, actor_id, role):
        """检查当前角色能否使用指定功能。"""
        if self._role(actor_id) != role:
            raise ManagementError("当前用户无权执行此操作")

    def _date_filters(self, field, start, end):
        """生成含首尾两天的日期条件，空输入表示省略该条件。"""
        conditions = []
        values = []
        for value in (start, end):
            if value:
                try:
                    normalized = date.fromisoformat(value).isoformat()
                except ValueError as error:
                    raise ManagementError("日期格式应为 YYYY-MM-DD") from error
                if normalized != value:
                    raise ManagementError("日期格式应为 YYYY-MM-DD")
        if start and end and start > end:
            raise ManagementError("开始日期不得晚于结束日期")
        if start:
            conditions.append(f"substr({field}, 1, 10) >= ?")
            values.append(start)
        if end:
            conditions.append(f"substr({field}, 1, 10) <= ?")
            values.append(end)
        return conditions, values

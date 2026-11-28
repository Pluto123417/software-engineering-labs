"""处理预约、线下交易状态和预约超时。"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from accounts import USER
from database import now_text, record_log, write_transaction
from products import PUBLISHED


RESERVED = "已预约"
TRADING = "交易中"
WAITING = "待卖家确认"
CONFIRMED = "已确认"
CANCELLED = "已取消"
COMPLETED = "已完成"
EXPIRED = "已失效"


class ReservationError(ValueError):
    """预约或交易涉及业务冲突时向操作者显示的错误。"""


@dataclass
class RequestResult:
    """同一次预约请求可以取回初次处理时的提示和预约编号。"""

    message: str
    reservation_id: int | None = None


@dataclass
class Reservation:
    """用于展示的预约记录，快照中的联系方式按业务阶段返回。"""

    reservation_id: int
    product_id: int
    buyer_id: int
    seller_id: int
    status: str
    created_at: str
    expires_at: str
    snapshot: dict
    message: str
    reason: str
    close_action: str


@dataclass
class Trade:
    """卖家接受预约后生成的交易记录。"""

    trade_id: int
    reservation_id: int
    amount_cents: int
    status: str
    confirmed_at: str
    completed_at: str | None


class ReservationService:
    """把商品、预约、交易和日志的相关修改放进同一个事务。"""

    def __init__(self, connection):
        """使用主程序传入的数据库连接。"""
        self.connection = connection

    def reserve(self, buyer_id, product_id, version, request_id, message=""):
        """创建预约，重试时直接返回该请求第一次保存的结果。"""
        request_id = request_id.strip()
        message = message.strip()
        if not 1 <= len(request_id) <= 80:
            raise ReservationError("请提供 1 到 80 位的请求编号")
        if len(message) > 200:
            raise ReservationError("预约留言最多 200 个字符")

        # 把影响这次预约的输入保存为固定顺序的 JSON，便于之后比对内容。
        fingerprint = json.dumps((product_id, version, message), ensure_ascii=False)
        with write_transaction(self.connection):
            buyer = self.connection.execute(
                "SELECT role, phone FROM users WHERE user_id = ?", (buyer_id,)
            ).fetchone()
            if buyer is None or buyer["role"] != USER:
                raise ReservationError("请用普通账号登录后预约")
            previous = self.connection.execute(
                "SELECT * FROM request_results WHERE request_id = ?", (request_id,)
            ).fetchone()
            if previous is not None:
                if previous["user_id"] != buyer_id or previous["payload_fingerprint"] != fingerprint:
                    raise ReservationError("请求编号与本次内容不匹配，请重新发起预约")
                return RequestResult(previous["message"], previous["reservation_id"])

            # 先补处理过期预约，再检查最新商品。旧版本仍需刷新后重新预约。
            now = now_text()
            self._expire_due(now, product_id)
            product = self._find_product(product_id)
            problem = self._reservation_problem(product, buyer_id, version, buyer["phone"])
            if problem:
                result = RequestResult(problem)
            else:
                result = self._create_reservation(buyer_id, buyer["phone"], product, message, now)

            # 业务失败也保存结果。SQL 异常会让整个事务回滚，可以用同编号重试。
            self.connection.execute(
                """INSERT INTO request_results (
                       request_id, user_id, product_id, payload_fingerprint, message, reservation_id
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (request_id, buyer_id, product_id, fingerprint, result.message, result.reservation_id),
            )
            return result

    def accept(self, seller_id, reservation_id):
        """由卖家接受待确认预约，返回新生成的交易。"""
        return self._change_waiting(seller_id, reservation_id, "seller_id", "接受预约")

    def reject(self, seller_id, reservation_id, reason):
        """由卖家拒绝待确认预约，并把理由留给买家查看。"""
        reason = self._required_reason(reason)
        self._change_waiting(seller_id, reservation_id, "seller_id", "拒绝预约", reason)

    def cancel(self, buyer_id, reservation_id, reason=""):
        """由买家取消尚未被卖家接受的预约。"""
        self._change_waiting(buyer_id, reservation_id, "buyer_id", "取消预约", reason.strip())

    def complete(self, buyer_id, trade_id):
        """由买家确认线下交易完成。"""
        return self._finish_trade(buyer_id, trade_id, COMPLETED, "确认完成")

    def terminate(self, actor_id, trade_id, reason):
        """交易双方都可以填写原因来终止尚未完成的交易。"""
        return self._finish_trade(
            actor_id, trade_id, CANCELLED, "终止交易", self._required_reason(reason)
        )

    def expire_due(self):
        """将已经到期且仍待卖家确认的预约置为失效。"""
        with write_transaction(self.connection):
            return self._expire_due(now_text())

    def invalidate_for_product(self, actor_id, product_id, reason):
        """供管理模块在违规事务内调用，使未完成的预约和交易同步失效。"""
        reservation = self.connection.execute(
            "SELECT * FROM reservations WHERE product_id = ? AND status IN (?, ?)",
            (product_id, WAITING, CONFIRMED),
        ).fetchone()
        if reservation is None:
            return
        if reservation["status"] == CONFIRMED:
            trade = self._trade_for_reservation(reservation["reservation_id"])
            if trade is None or trade["status"] != TRADING:
                raise ReservationError("关联交易状态异常，违规处理已撤销")
            self._set_trade_status(actor_id, trade, EXPIRED, "违规失效", reason)
        self._close_reservation(actor_id, reservation, EXPIRED, "违规失效", reason)

    def list_reservations(self, actor_id, side):
        """按买家或卖家身份列出登录用户自己的预约。"""
        columns = {"buyer": "buyer_id", "seller": "seller_id"}
        if side not in columns:
            raise ReservationError("预约列表只能按买方或卖方查看")
        # 列名来自固定选项，用户编号仍通过问号传给 SQLite。
        rows = self.connection.execute(
            f"SELECT * FROM reservations WHERE {columns[side]} = ? ORDER BY reservation_id DESC",
            (actor_id,),
        )
        return [self._reservation_view(row, show_contacts=False) for row in rows]

    def reservation_details(self, actor_id, reservation_id):
        """返回本人的预约详情及关联交易，确认后才展示双方联系方式。"""
        reservation = self._get_reservation(reservation_id)
        if actor_id not in (reservation["buyer_id"], reservation["seller_id"]):
            raise ReservationError("只有预约双方可以查看详情")
        trade = self._trade_for_reservation(reservation_id)
        return self._reservation_view(reservation, show_contacts=trade is not None), self._trade_view(trade)

    def _reservation_problem(self, product, buyer_id, version, phone):
        """在写事务里核对预约权限、商品状态和页面版本。"""
        if product is None or not product["public_visible"]:
            return "商品不存在或已下架，请刷新查看"
        if product["seller_id"] == buyer_id:
            return "不能预约自己发布的商品"
        if re.fullmatch(r"[0-9]{11}", phone) is None:
            return "请先在个人资料中填写 11 位手机号"
        if product["status"] in (RESERVED, TRADING):
            return "商品已被预约，请刷新查看"
        if product["version"] != version:
            return "商品信息已更新，请刷新后重试"
        if product["status"] != PUBLISHED:
            return "商品当前状态不可预约"
        if re.fullmatch(r"[0-9]{11}", product["seller_phone"]) is None:
            return "卖家暂未提供有效手机号，请稍后再预约"
        return ""

    def _create_reservation(self, buyer_id, phone, product, message, now):
        """保存预约时的价格和联系方式快照，同时把商品置为已预约。"""
        snapshot = {
            field: product[field]
            for field in ("title", "description", "category", "price_cents", "condition", "location")
        }
        snapshot["buyer_phone"] = phone
        snapshot["seller_phone"] = product["seller_phone"]
        expires = (datetime.fromisoformat(now) + timedelta(hours=24)).isoformat(timespec="seconds")
        cursor = self.connection.execute(
            """INSERT INTO reservations (
                   product_id, buyer_id, seller_id, status, created_at, expires_at, snapshot, message
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (product["product_id"], buyer_id, product["seller_id"], WAITING, now, expires,
             json.dumps(snapshot, ensure_ascii=False), message),
        )
        reservation_id = cursor.lastrowid
        self._move_product(buyer_id, product, RESERVED, "预约商品")
        record_log(self.connection, buyer_id, "reservation", reservation_id, "创建预约",
                   after={"status": WAITING, "product_id": product["product_id"]})
        return RequestResult("预约成功，等待卖家确认", reservation_id)

    def _change_waiting(self, actor_id, reservation_id, side, action, reason=""):
        """处理待确认预约的接受、拒绝或取消，并核对截止时间。"""
        with write_transaction(self.connection):
            reservation = self._get_reservation(reservation_id)
            if reservation[side] != actor_id:
                raise ReservationError("无权处理这条预约")
            if reservation["status"] != WAITING:
                raise ReservationError(f"预约当前为{reservation['status']}，无法执行此操作")
            product = self._product_in_state(reservation["product_id"], RESERVED)
            now = now_text()
            if reservation["expires_at"] <= now:
                self._expire_one(reservation, product)
            elif action == "接受预约":
                return self._accept_reservation(actor_id, reservation, product, now)
            else:
                self._close_reservation(actor_id, reservation, CANCELLED, action, reason)
                self._move_product(actor_id, product, PUBLISHED, action)
                return None

        # 过期记录先提交，再报告这次人工操作已经来晚了。
        raise ReservationError("预约已失效，请刷新查看")

    def _accept_reservation(self, actor_id, reservation, product, now):
        """确认预约，并使用预约时的价格创建唯一一条交易。"""
        reservation_id = reservation["reservation_id"]
        amount = json.loads(reservation["snapshot"])["price_cents"]
        self.connection.execute(
            "UPDATE reservations SET status = ? WHERE reservation_id = ?", (CONFIRMED, reservation_id)
        )
        cursor = self.connection.execute(
            """INSERT INTO trades (reservation_id, amount_cents, status, confirmed_at)
               VALUES (?, ?, ?, ?)""",
            (reservation_id, amount, TRADING, now),
        )
        self._move_product(actor_id, product, TRADING, "接受预约")
        record_log(self.connection, actor_id, "reservation", reservation_id, "接受预约",
                   before={"status": WAITING}, after={"status": CONFIRMED})
        record_log(self.connection, actor_id, "trade", cursor.lastrowid, "创建交易",
                   after={"status": TRADING, "amount_cents": amount})
        return self._trade_view(self._trade_for_reservation(reservation_id))

    def _finish_trade(self, actor_id, trade_id, status, action, reason=""):
        """完成或终止交易，同步关闭预约并更新商品。"""
        with write_transaction(self.connection):
            trade = self.connection.execute(
                "SELECT * FROM trades WHERE trade_id = ?", (trade_id,)
            ).fetchone()
            if trade is None:
                raise ReservationError("交易不存在")
            reservation = self._get_reservation(trade["reservation_id"])
            if actor_id not in (reservation["buyer_id"], reservation["seller_id"]):
                raise ReservationError("无权处理这条交易")
            if status == COMPLETED and actor_id != reservation["buyer_id"]:
                raise ReservationError("只有买家可以确认交易完成")
            if reservation["status"] != CONFIRMED or trade["status"] != TRADING:
                raise ReservationError(f"交易当前为{trade['status']}，无法执行此操作")
            product = self._product_in_state(reservation["product_id"], TRADING)
            self._set_trade_status(actor_id, trade, status, action, reason)
            self._close_reservation(actor_id, reservation, status, action, reason)
            self._move_product(actor_id, product, COMPLETED if status == COMPLETED else PUBLISHED, action)
            return self._trade_view(self._trade_for_reservation(reservation["reservation_id"]))

    def _set_trade_status(self, actor_id, trade, status, action, reason):
        """修改交易状态，成交时另存完成时间。"""
        completed = now_text() if status == COMPLETED else None
        self.connection.execute(
            "UPDATE trades SET status = ?, completed_at = ? WHERE trade_id = ?",
            (status, completed, trade["trade_id"]),
        )
        record_log(self.connection, actor_id, "trade", trade["trade_id"], action,
                   before={"status": trade["status"]}, after={"status": status}, reason=reason)

    def _close_reservation(self, actor_id, reservation, status, action, reason):
        """保存预约的终态、结束方、结束时间和原因。"""
        self.connection.execute(
            """UPDATE reservations SET status = ?, closed_by = ?, closed_at = ?, close_action = ?,
                      reason = ? WHERE reservation_id = ?""",
            (status, actor_id, now_text(), action, reason, reservation["reservation_id"]),
        )
        record_log(self.connection, actor_id, "reservation", reservation["reservation_id"], action,
                   before={"status": reservation["status"]}, after={"status": status}, reason=reason)

    def _expire_due(self, now, product_id=None):
        """在已有事务中检查到期项目，既可扫描全库也可检查某件商品。"""
        query = "SELECT * FROM reservations WHERE status = ? AND expires_at <= ?"
        params = [WAITING, now]
        if product_id is not None:
            query += " AND product_id = ?"
            params.append(product_id)
        rows = self.connection.execute(query, params).fetchall()
        expired = 0
        for row in rows:
            product = self._find_product(row["product_id"])
            if product is not None and product["status"] == RESERVED and product["public_visible"]:
                self._expire_one(row, product)
                expired += 1
        return expired

    def _expire_one(self, reservation, product):
        """关闭过期预约，并让关联商品恢复为可预约状态。"""
        reason = "卖家在 24 小时内未确认"
        self._close_reservation(None, reservation, EXPIRED, "预约超时", reason)
        self._move_product(None, product, PUBLISHED, "预约超时")

    def _move_product(self, actor_id, product, status, action):
        """同步商品状态并增加版本，保留原来的发布时间。"""
        self.connection.execute(
            "UPDATE products SET status = ?, version = version + 1 WHERE product_id = ?",
            (status, product["product_id"]),
        )
        record_log(self.connection, actor_id, "product", product["product_id"], action,
                   before={"status": product["status"], "version": product["version"]},
                   after={"status": status, "version": product["version"] + 1})

    def _find_product(self, product_id):
        """按编号读取商品和与预约有关的卖家手机号。"""
        return self.connection.execute(
            """SELECT p.*, u.phone AS seller_phone FROM products p
               JOIN users u ON u.user_id = p.seller_id WHERE p.product_id = ?""",
            (product_id,),
        ).fetchone()

    def _product_in_state(self, product_id, status):
        """确认关联商品处于与当前预约或交易匹配的状态。"""
        product = self._find_product(product_id)
        if product is None or product["status"] != status or not product["public_visible"]:
            raise ReservationError("关联商品状态已变化，请刷新查看")
        return product

    def _get_reservation(self, reservation_id):
        """按编号读取预约，找不到时给出明确提示。"""
        row = self.connection.execute(
            "SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)
        ).fetchone()
        if row is None:
            raise ReservationError("预约不存在")
        return row

    def _trade_for_reservation(self, reservation_id):
        """读取卖家确认预约时生成的交易，尚未确认时返回空值。"""
        return self.connection.execute(
            "SELECT * FROM trades WHERE reservation_id = ?", (reservation_id,)
        ).fetchone()

    def _reservation_view(self, row, show_contacts):
        """把数据库行转换成适合显示的记录，必要时去掉联系方式。"""
        snapshot = json.loads(row["snapshot"])
        if not show_contacts:
            snapshot.pop("buyer_phone", None)
            snapshot.pop("seller_phone", None)
        return Reservation(
            row["reservation_id"], row["product_id"], row["buyer_id"], row["seller_id"], row["status"],
            row["created_at"], row["expires_at"], snapshot,
            row["message"], row["reason"], row["close_action"],
        )

    def _trade_view(self, row):
        """把交易查询结果转换为展示对象。"""
        return Trade(**dict(row)) if row is not None else None

    def _required_reason(self, reason):
        """拒绝预约和终止交易都要求填写原因。"""
        reason = reason.strip()
        if not reason:
            raise ReservationError("请填写处理原因")
        return reason

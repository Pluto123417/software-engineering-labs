"""校园二手交易系统的终端菜单和输入输出。"""

import sqlite3
from getpass import getpass
from uuid import uuid4

from accounts import ADMIN, USER, AccountService
from management import ManagementService
from products import (
    CATEGORIES, CONDITIONS, DRAFT, PUBLIC_STATES, PUBLISHED, ProductError, ProductForm, ProductService,
)
from reservations import ReservationError, ReservationService


def yuan(cents):
    """把整数分显示为两位小数的元。"""
    if cents is None:
        return "未填写"
    sign = "-" if cents < 0 else ""
    whole, remainder = divmod(abs(cents), 100)
    return f"{sign}{whole}.{remainder:02d} 元"


def confirm(prompt):
    """输入 y 表示确认，回车表示返回。"""
    return input(prompt + " [y/回车返回] ").strip().lower() == "y"


def number(prompt, optional=False, allow_zero=False):
    """读取记录编号，允许按需留空或用 0 表示系统。"""
    text = input(prompt).strip()
    if optional and not text:
        return None
    if not text.isascii() or not text.isdigit() or len(text) > 18:
        raise ValueError("请输入有效的数字编号")
    result = int(text)
    if not allow_zero and result == 0:
        raise ValueError("编号须大于 0")
    return result


def field(label, old=""):
    """新建时输入内容，编辑时回车沿用原字段。"""
    hint = f" [{old}]" if old else ""
    value = input(f"{label}{hint}：").strip()
    return value or old


def choose_option(label, options, old=""):
    """由数字选择固定分类或状态，留空沿用原选项。"""
    print("  ".join(f"{index}.{value}" for index, value in enumerate(options, 1)))
    index = number(f"{label}（回车留空或保留原值）：", optional=True)
    if index is None:
        return old
    if not 1 <= index <= len(options):
        raise ValueError("请选择列表内的编号")
    return options[index - 1]


def choose_menu(title, items, back):
    """显示菜单，返回选中的函数。"""
    print(f"\n{title}")
    for index, (name, _) in enumerate(items, 1):
        print(f"{index}. {name}")
    print(f"0. {back}")
    index = number("请选择：", allow_zero=True)
    if index == 0:
        return None
    if index > len(items):
        raise ValueError("请选择菜单内的编号")
    return items[index - 1][1]


def show_product_details(product):
    """展示商品详情及可见的审核意见。"""
    print(f"\n商品 {product['product_id']}  {product['title']}  {yuan(product['price_cents'])}")
    print(f"状态 {product['status']}  版本 {product['version']}  卖家 {product['seller_nickname']}")
    print(f"分类 {product['category']}  成色 {product['condition']}  地点 {product['location']}")
    if product["published_at"]:
        print("发布时间", product["published_at"])
    print("描述", product["description"])
    for path in product["images"]:
        print("图片", path)
    if product.get("review_reason"):
        print("处理意见", product["review_reason"])
    if product.get("violation_flag"):
        print("该商品曾有违规处理记录")


def show_reservation(reservation, trade):
    """展示预约快照、处理结果及有权限查看的交易信息。"""
    snapshot = reservation.snapshot
    print(f"\n预约 {reservation.reservation_id}  {snapshot['title']}  {reservation.status}")
    print(f"预约价 {yuan(snapshot['price_cents'])}  交易地点 {snapshot['location']}")
    print("成色", snapshot["condition"], "描述", snapshot["description"])
    print("创建时间", reservation.created_at, "确认截止", reservation.expires_at)
    if reservation.message:
        print("买家留言", reservation.message)
    if reservation.close_action:
        print("处理结果", reservation.close_action, reservation.reason)
    if trade is not None:
        print(f"交易 {trade.trade_id}  {trade.status}  预约价 {yuan(trade.amount_cents)}")
        print("买家手机号", snapshot["buyer_phone"], "卖家手机号", snapshot["seller_phone"])
        if trade.completed_at:
            print("完成时间", trade.completed_at)


class Terminal:
    """根据当前登录身份展示菜单，并调用对应业务模块。"""

    def __init__(self, connection, image_dir):
        """让各业务模块使用相同的连接，并把当前操作者设为访客。"""
        self.accounts = AccountService(connection)
        self.products = ProductService(connection, image_dir)
        self.reservations = ReservationService(connection)
        self.management = ManagementService(connection)
        self.user = None

    def run(self):
        """按登录角色反复显示主菜单，直到用户退出。"""
        while True:
            title = f"校园二手交易系统 | {self.user.nickname if self.user else '访客'}"
            items = [("查找商品", self.browse)]
            if self.user is None:
                items.extend((("注册", self.register), ("登录", self.login)))
            else:
                if self.user.role == USER:
                    items.extend((
                        ("我的商品", self.seller_menu),
                        ("我的预约与交易", self.reservation_menu),
                    ))
                else:
                    items.append(("管理员菜单", self.admin_menu))
                items.extend((
                    ("个人资料与处理消息", self.profile_menu),
                    ("业务统计", self.statistics),
                    ("操作日志", self.logs),
                    ("退出登录", self.logout),
                ))
            try:
                action = choose_menu(title, items, "退出程序")
                if action is None:
                    return
                action()
            except ValueError as error:
                print("提示", error)
            except sqlite3.Error as error:
                print("数据库操作失败，请重试", error)

    def register(self):
        """向访客收集提交给账号模块的注册资料。"""
        account = field("账号")
        password = getpass("密码：")
        nickname = field("昵称")
        phone = field("手机号（可稍后填写）")
        invite = field("管理员邀请码（普通用户留空）")
        user = self.accounts.register(account, password, nickname, phone, invite)
        print(f"{user.nickname} 注册成功，请登录。")

    def login(self):
        """登录成功后用返回的用户对象作为本次会话的身份。"""
        account = field("账号")
        self.user = self.accounts.login(account, getpass("密码："))
        print("登录成功。")

    def logout(self):
        """回到访客身份。"""
        self.user = None
        print("已退出登录。")

    def browse(self):
        """查询公开商品、选择详情页，并在详情页发起预约。"""
        keyword = field("关键词（可留空）")
        category = choose_option("分类", CATEGORIES)
        minimum = field("最低价（元，可留空）")
        maximum = field("最高价（元，可留空）")
        status = choose_option("商品状态", PUBLIC_STATES)
        order = choose_option("排序", ("最新发布", "价格升序", "价格降序"), "最新发布")
        sort_orders = {"最新发布": "latest", "价格升序": "low", "价格降序": "high"}
        rows = self.products.search_public(keyword, category, minimum, maximum, status, sort_orders[order])
        if not rows:
            print("暂无符合条件的商品，请调整筛选条件。再次查找时可清空筛选。")
            return
        for row in rows:
            print(f"{row['product_id']:>3}  {row['title']}  {yuan(row['price_cents'])}  {row['status']}")
        product_id = number("输入商品编号查看详情（回车返回）：", optional=True)
        if product_id is None:
            return
        # 公开详情入口始终使用访客可见的数据，个人草稿通过卖家菜单进入。
        product = self.products.details(product_id)
        show_product_details(product)
        if self.user and self.user.role == USER and product["status"] == PUBLISHED:
            if confirm("预约这件商品吗？"):
                note = field("留言（可留空）")
                self._send_reservation(product_id, product["version"], uuid4().hex, note)

    def seller_menu(self):
        """展示新建草稿和本人商品管理入口。"""
        items = [("新建商品草稿", self.new_draft), ("查看并处理已有商品", self.manage_own_product)]
        action = choose_menu("我的商品", items, "返回")
        if action is not None:
            action()

    def new_draft(self):
        """保存商品草稿，可继续在本次操作中提交审核。"""
        form, images = self._product_form()
        draft = self.products.save_draft(self.user.user_id, form, image_files=images)
        print(f"草稿已保存，商品编号 {draft.product_id}。")
        if confirm("现在提交审核吗？"):
            result = self.products.submit_review(self.user.user_id, draft.product_id, draft.version)
            print("商品状态", result.status)

    def manage_own_product(self):
        """让卖家根据自己商品的当前状态选择处理方式。"""
        user_id = self.user.user_id
        rows = self.products.list_mine(user_id)
        if not rows:
            print("你还没有商品。")
            return
        own = {row.product_id: row for row in rows}
        for row in rows:
            print(f"{row.product_id:>3}  {row.title or '未命名'}  {row.status}")
        product_id = number("商品编号（回车返回）：", optional=True)
        if product_id is None:
            return
        if product_id not in own:
            raise ProductError("请选择自己的商品")
        row = own[product_id]
        show_product_details(self.products.details(product_id, user_id))

        args = (user_id, product_id, row.version)
        if row.status == DRAFT:
            items = [
                ("修改草稿", lambda: self.edit_draft(row)),
                ("提交审核", lambda: self.products.submit_review(*args)),
            ]
        elif row.status == "待审核":
            items = [("撤回审核", lambda: self.products.withdraw_review(*args))]
        elif row.status == PUBLISHED:
            items = [
                ("转回草稿修改", lambda: self.products.reopen_draft(*args)),
                ("下架", lambda: self.products.take_off_shelf(*args)),
            ]
        elif row.status == "已下架":
            items = [("转回草稿整改", lambda: self.products.reopen_draft(*args))]
        else:
            print("请到预约与交易菜单查看相关记录。")
            return
        action = choose_menu("处理商品", items, "返回")
        if action is not None:
            result = action()
            print("商品状态", result.status)

    def edit_draft(self, product):
        """收集新表单，提交时带上打开编辑页面时的版本。"""
        form, images = self._product_form(product)
        return self.products.save_draft(
            self.user.user_id, form, product.product_id, product.version, images,
        )

    def _product_form(self, product=None):
        """收集商品字段，图片可用分号输入多条本地文件路径。"""
        old = product
        prefix = "编辑草稿，回车沿用旧值。" if old else "新建草稿，各项可稍后补齐。"
        print(prefix)
        price = yuan(old.price_cents).split()[0] if old and old.price_cents is not None else ""
        form = ProductForm(
            title=field("标题", old.title if old else ""),
            description=field("描述", old.description if old else ""),
            category=choose_option("分类", CATEGORIES, old.category if old else ""),
            price=field("价格（元）", price),
            condition=choose_option("成色", CONDITIONS, old.condition if old else ""),
            location=field("校内交易地点", old.location if old else ""),
        )
        path_text = field("图片路径，用分号分隔。回车沿用，- 表示清空")
        if path_text == "-":
            return form, []
        if path_text:
            return form, [part.strip().strip('"') for part in path_text.split(";") if part.strip()]
        return form, None

    def reservation_menu(self):
        """按身份进入买家列表、卖家列表或重试预约。"""
        items = [
            ("查看我作为买家的预约", lambda: self.show_reservations("buyer")),
            ("查看买家发给我的预约", lambda: self.show_reservations("seller")),
            ("用原请求编号重试预约", self.retry_reservation),
        ]
        action = choose_menu("我的预约与交易", items, "返回")
        if action is not None:
            action()

    def show_reservations(self, side):
        """列出本人的预约，并按状态展示可进行的操作。"""
        actor_id = self.user.user_id
        rows = self.reservations.list_reservations(actor_id, side)
        if not rows:
            print("暂无预约。")
            return
        for row in rows:
            print(f"{row.reservation_id:>3}  {row.snapshot['title']}  {row.status}")
        reservation_id = number("预约编号（回车返回）：", optional=True)
        if reservation_id is None:
            return
        if reservation_id not in {row.reservation_id for row in rows}:
            raise ReservationError("请选择当前列表里的预约")
        reservation, trade = self.reservations.reservation_details(actor_id, reservation_id)
        show_reservation(reservation, trade)
        self._reservation_actions(actor_id, reservation, trade, side)

    def _reservation_actions(self, actor_id, reservation, trade, side):
        """按预约状态和当前一方的身份显示处理命令。"""
        args = (actor_id, reservation.reservation_id)
        if reservation.status == "待卖家确认" and side == "seller":
            items = [
                ("接受预约", lambda: self.reservations.accept(*args)),
                ("拒绝预约", lambda: self.reservations.reject(*args, field("拒绝原因"))),
            ]
        elif reservation.status == "待卖家确认":
            items = [("取消预约", lambda: self.reservations.cancel(*args, field("取消原因（选填）")))]
        elif trade is not None and trade.status == "交易中":
            items = [("终止交易", lambda: self.reservations.terminate(actor_id, trade.trade_id, field("终止原因")))]
            if side == "buyer":
                items.append(("确认交易完成", lambda: self._confirm_trade(actor_id, trade.trade_id)))
        else:
            return
        action = choose_menu("处理预约或交易", items, "返回")
        if action is not None:
            action()
            updated, current_trade = self.reservations.reservation_details(
                actor_id, reservation.reservation_id,
            )
            show_reservation(updated, current_trade)

    def _confirm_trade(self, actor_id, trade_id):
        """由买家二次确认后才提交交易完成。"""
        if confirm("确定线下付款和交付已完成吗？"):
            self.reservations.complete(actor_id, trade_id)

    def retry_reservation(self):
        """收集上次记下的请求信息，并按原编号向服务重试。"""
        product_id = number("上次使用的商品编号：")
        version = number("上次使用的商品版本：")
        request_id = field("原请求编号")
        message = field("原留言（可留空）")
        self._send_reservation(product_id, version, request_id, message)

    def _send_reservation(self, product_id, version, request_id, message):
        """发送预约前打印重试所需的编号，之后显示服务返回的结果。"""
        print(f"本次操作 商品 {product_id}，版本 {version}，请求编号 {request_id}", flush=True)
        result = self.reservations.reserve(self.user.user_id, product_id, version, request_id, message)
        print(result.message)
        if result.reservation_id is not None:
            print("预约编号", result.reservation_id)

    def admin_menu(self):
        """汇总审核、违规处理和管理员维护入口。"""
        items = [
            ("审核待审核商品", self.review_product),
            ("处理违规商品", self.flag_product),
            ("追加交易说明", self.add_note),
            ("生成管理员邀请码", self.create_invite),
            ("查看用户资料", self.view_other_profile),
        ]
        action = choose_menu("管理员菜单", items, "返回")
        if action is not None:
            action()

    def review_product(self):
        """选择待审核商品并作出通过或驳回决定。"""
        actor_id = self.user.user_id
        items = {row.product_id: row for row in self.products.list_pending(actor_id)}
        for row in items.values():
            print(f"{row.product_id:>3}  {row.title}  {yuan(row.price_cents)}")
        if not items:
            print("暂无待审核商品。")
            return
        product_id = number("需要审核的商品编号（回车返回）：", optional=True)
        if product_id is None:
            return
        if product_id not in items:
            raise ProductError("请选择待审核列表中的商品")
        show_product_details(self.products.details(product_id, actor_id))
        version = items[product_id].version
        choice = choose_option("审核结果", ("通过", "驳回"))
        if choice:
            approved = choice == "通过"
            reason = "" if approved else field("驳回原因")
            product = self.products.review(actor_id, product_id, version, approved, reason)
            print("商品状态", product.status)

    def flag_product(self):
        """显示后台可见商品，让管理员选定商品及违规原因。"""
        actor_id = self.user.user_id
        rows = {row.product_id: row for row in self.products.list_for_admin(actor_id)}
        for row in rows.values():
            print(f"{row.product_id:>3}  {row.title}  {row.status}")
        if not rows:
            print("暂无可处理的商品。")
            return
        product_id = number("违规商品编号（回车返回）：", optional=True)
        if product_id is None:
            return
        if product_id not in rows:
            raise ProductError("请选择管理列表中的商品")
        reason = field("违规原因")
        status = self.management.flag_product(actor_id, product_id, rows[product_id].version, reason)
        print("违规处理已记录。商品状态", status)

    def add_note(self):
        """为用户指定的历史交易填写一条说明。"""
        trade_id = number("交易编号：")
        self.management.add_trade_note(self.user.user_id, trade_id, field("申请人"), field("说明内容"))
        print("已追加说明。")

    def create_invite(self):
        """将新生成的注册码显示给当前管理员。"""
        print("一次性邀请码", self.accounts.create_invite(self.user.user_id))

    def view_other_profile(self):
        """查看管理员指定的用户资料。"""
        target = self.accounts.view_profile(self.user.user_id, number("用户编号："))
        print(target.user_id, target.account, target.nickname, target.phone or "未填写", target.role)

    def profile_menu(self):
        """展示本人资料，并允许修改或查看本人业务消息。"""
        user_id = self.user.user_id
        current = self.accounts.view_profile(user_id, user_id)
        print("账号", current.account, "昵称", current.nickname, "手机号", current.masked_phone or "未填写")
        items = [
            ("修改资料", self.edit_profile),
            ("查看商品、预约和交易的处理消息", self.show_messages),
        ]
        action = choose_menu("个人资料", items, "返回")
        if action is not None:
            action()

    def edit_profile(self):
        """按当前资料预填昵称，校验并保存用户输入的手机号。"""
        current = self.accounts.view_profile(self.user.user_id, self.user.user_id)
        nickname = field("昵称", current.nickname)
        phone = field("新手机号（回车沿用，- 清空）")
        if not phone:
            phone = current.phone
        self.user = self.accounts.update_profile(current.user_id, nickname, "" if phone == "-" else phone)
        print("资料已更新。")

    def show_messages(self):
        """从有权查看的业务日志中筛选有处理结果的条目。"""
        actions = ("审核驳回", "取消预约", "拒绝预约", "预约超时", "终止交易",
                   "违规处理", "违规失效", "追加交易说明", "商品违规说明")
        rows = [row for row in self.management.log_entries(self.user.user_id) if row["action"] in actions]
        self._show_log_rows(rows)

    def statistics(self):
        """显示当前账号能够访问的统计和预约价口径。"""
        user_id = self.user.user_id
        if self.user.role == ADMIN:
            category = choose_option("分类筛选", CATEGORIES)
            start, end = self._date_range()
            data = self.management.platform_stats(user_id, category, start, end)
            print("商品总数", data["product_total"])
        else:
            data = self.management.personal_stats(user_id)
            print("我的购买预约", data["buyer_counts"])
        print("商品状态统计", data["product_counts"])
        print("已完成销售交易数", data["sales_count"], "金额", yuan(data["amount_cents"]))
        print("金额按预约价格计算，仅供交易记录参考。")

    def logs(self):
        """通过日期、操作者及对象编号筛选当前账号可见的日志。"""
        start, end = self._date_range()
        actor = number("操作者编号（0 为系统，回车不限）：", optional=True, allow_zero=True)
        labels = {"商品": "product", "预约": "reservation", "交易": "trade", "用户": "user", "": ""}
        label = choose_option("对象类型", tuple(labels)[:-1])
        object_id = number("对象编号（可留空）：", optional=True)
        rows = self.management.log_entries(self.user.user_id, start, end, actor, labels[label], object_id)
        self._show_log_rows(rows, verbose=True)

    def _date_range(self):
        """读取统计和日志共用的日期区间。"""
        return field("开始日期（UTC，YYYY-MM-DD，可空）"), field("结束日期（UTC，YYYY-MM-DD，可空）")

    def _show_log_rows(self, rows, verbose=False):
        """展示日志和原因，详细模式下同时列出修改前后内容。"""
        if not rows:
            print("没有符合条件的记录。")
            return
        labels = {"product": "商品", "reservation": "预约", "trade": "交易", "user": "用户"}
        for row in rows:
            operator = str(row["actor_id"]) if row["actor_id"] is not None else "系统"
            subject = f"{labels[row['object_type']]} {row['object_id']}"
            print(f"{row['created_at']}  {subject}  {row['action']}  操作者 {operator}")
            if row["reason"]:
                print("  原因", row["reason"])
            if verbose:
                print("  修改前", row["before_data"] or "—", "修改后", row["after_data"] or "—")

"""账号注册、登录、管理员邀请码和个人资料。"""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil

from database import now_text, write_transaction


USER = "USER"
ADMIN = "ADMIN"
PASSWORD_ITERATIONS = 600_000
MAX_ATTEMPTS = 5
LOCK_MINUTES = 10


class AccountError(ValueError):
    """账号操作失败时，可向当前操作者显示的错误。"""


@dataclass(frozen=True)
class User:
    """账号操作返回的用户资料。"""

    user_id: int
    account: str
    nickname: str
    phone: str
    role: str

    @property
    def masked_phone(self):
        """在只需要识别号码的场合，显示前三位和后四位。"""
        if not self.phone:
            return ""
        return self.phone[:3] + "****" + self.phone[-4:]


def hash_password(password):
    """生成随机盐和密码摘要，拼成数据库保存的字符串。"""
    # 每次注册都生成独立的盐，同样的密码也会存成不同的摘要。
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS
    )
    return f"{PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password, saved_hash):
    """取回原来的盐和计算次数，检查这次输入的密码。"""
    try:
        iterations, salt_hex, digest_hex = saved_hash.split("$")
        count = int(iterations)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except ValueError:
        return False
    if count <= 0 or len(salt) != 16 or len(expected) != 32:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, count)
    return hmac.compare_digest(actual, expected)


class AccountService:
    """用 SQLite 保存账号，并检查资料和管理员操作的权限。"""

    def __init__(self, connection):
        """使用调用方提供的数据库连接。"""
        self.connection = connection

    def register(self, account, password, nickname, phone="", invite_code=""):
        """注册普通账号，或者使用一次性邀请码注册管理员。"""
        account, nickname, phone = self._registration_fields(account, password, nickname, phone)
        password_hash = hash_password(password)
        invite_code = invite_code.strip()
        with write_transaction(self.connection):
            if not invite_code:
                return self._create_user(account, password_hash, nickname, phone, USER)

            invite_hash = self._invite_hash(invite_code)
            available = self.connection.execute(
                "SELECT 1 FROM admin_invites WHERE invite_hash = ? AND used_by IS NULL",
                (invite_hash,),
            ).fetchone()
            if available is None:
                raise AccountError("管理员邀请码无效或已使用")

            # 创建管理员和标记邀请码已使用属于同一次操作，一起保存。
            user = self._create_user(account, password_hash, nickname, phone, ADMIN)
            self.connection.execute(
                "UPDATE admin_invites SET used_by = ?, used_at = ? WHERE invite_hash = ?",
                (user.user_id, now_text(), invite_hash),
            )
            return user

    def setup_admin(self, account, password, nickname, phone=""):
        """给应用的初始化入口使用，在数据库首次配置时创建管理员。"""
        account, nickname, phone = self._registration_fields(account, password, nickname, phone)
        password_hash = hash_password(password)
        with write_transaction(self.connection):
            existing = self.connection.execute(
                "SELECT 1 FROM users WHERE role = ? LIMIT 1", (ADMIN,)
            ).fetchone()
            if existing is not None:
                raise AccountError("初始管理员已经配置")
            return self._create_user(account, password_hash, nickname, phone, ADMIN)

    def create_invite(self, actor_id):
        """管理员生成一个只能使用一次的注册邀请码。"""
        with write_transaction(self.connection):
            actor = self._get_user(actor_id)
            if actor.role != ADMIN:
                raise AccountError("只有管理员可以生成邀请码")
            # 生成时把原码交给管理员，数据库保存它的摘要供以后核对。
            code = secrets.token_urlsafe(16)
            self.connection.execute(
                "INSERT INTO admin_invites (invite_hash, created_by, created_at) VALUES (?, ?, ?)",
                (self._invite_hash(code), actor_id, now_text()),
            )
            self._log_action(actor_id, actor_id, "生成管理员邀请码")
            return code

    def login(self, account, password):
        """校验登录凭据，记录连续失败次数，并处理十分钟锁定。"""
        account = account.strip().lower()
        with write_transaction(self.connection):
            row = self.connection.execute(
                "SELECT * FROM users WHERE account = ?", (account,)
            ).fetchone()
            if row is None:
                raise AccountError("账号或密码错误")

            now = datetime.now(timezone.utc)
            locked_until = row["locked_until"]
            if locked_until is not None:
                remaining = (datetime.fromisoformat(locked_until) - now).total_seconds()
                if remaining > 0:
                    raise AccountError(f"账号已锁定，请在 {ceil(remaining)} 秒后重试")

            if len(password) <= 128 and verify_password(password, row["password_hash"]):
                self._save_login_attempt(row["user_id"], 0, None)
                return self._user_from_row(row)

            # 锁定到期后重新计算失败次数，成功登录也会清零。
            failed_attempts = 1 if locked_until is not None else row["failed_attempts"] + 1
            if failed_attempts >= MAX_ATTEMPTS:
                lock_time = now + timedelta(minutes=LOCK_MINUTES)
                self._save_login_attempt(row["user_id"], failed_attempts, lock_time.isoformat())
                message = "连续输错 5 次，账号已锁定 10 分钟"
            else:
                self._save_login_attempt(row["user_id"], failed_attempts, None)
                message = "账号或密码错误"

        # 先让 with 正常退出并提交失败次数，再把错误提示返回给调用方。
        raise AccountError(message)

    def view_profile(self, actor_id, target_id):
        """本人或管理员可查看完整资料，管理员查看他人时写日志。"""
        with write_transaction(self.connection):
            actor = self._get_user(actor_id)
            if actor_id == target_id:
                return actor
            if actor.role == ADMIN:
                target = self._get_user(target_id)
                self._log_action(actor_id, target_id, "管理员查看用户资料")
                return target
            self._log_action(actor_id, target_id, "拒绝查看他人资料")

        # 拒绝访问也有日志，先提交日志再抛出错误。
        raise AccountError("只有本人和管理员可以查看完整资料")

    def update_profile(self, actor_id, nickname, phone):
        """更新当前账号自己的昵称和手机号。"""
        nickname, phone = self._profile_fields(nickname, phone)
        with write_transaction(self.connection):
            self._get_user(actor_id)
            self.connection.execute(
                "UPDATE users SET nickname = ?, phone = ? WHERE user_id = ?",
                (nickname, phone, actor_id),
            )
            self._log_action(actor_id, actor_id, "修改个人资料")
            return self._get_user(actor_id)

    def _registration_fields(self, account, password, nickname, phone):
        """检查注册字段，并把账号统一转成小写保存。"""
        account = account.strip().lower()
        if re.fullmatch(r"[a-z0-9_]{3,24}", account) is None:
            raise AccountError("账号须为 3 到 24 位英文字母、数字或下划线")
        if not 8 <= len(password) <= 128:
            raise AccountError("密码长度须为 8 到 128 个字符")
        nickname, phone = self._profile_fields(nickname, phone)
        return account, nickname, phone

    def _profile_fields(self, nickname, phone):
        """去掉资料两端空格，并检查昵称与可选的手机号。"""
        nickname = nickname.strip()
        phone = phone.strip()
        if not 1 <= len(nickname) <= 30:
            raise AccountError("昵称长度须为 1 到 30 个字符")
        if phone and re.fullmatch(r"[0-9]{11}", phone) is None:
            raise AccountError("手机号须为 11 位数字")
        return nickname, phone

    def _create_user(self, account, password_hash, nickname, phone, role):
        """在调用方的事务内写入一个账号，返回它的用户资料。"""
        exists = self.connection.execute(
            "SELECT 1 FROM users WHERE account = ?", (account,)
        ).fetchone()
        if exists is not None:
            raise AccountError("该账号已注册")
        cursor = self.connection.execute(
            """INSERT INTO users (account, password_hash, nickname, phone, role)
               VALUES (?, ?, ?, ?, ?)""",
            (account, password_hash, nickname, phone, role),
        )
        return self._get_user(cursor.lastrowid)

    def _get_user(self, user_id):
        """按用户编号找到账户资料。"""
        row = self.connection.execute(
            "SELECT user_id, account, nickname, phone, role FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            raise AccountError("用户不存在")
        return self._user_from_row(row)

    def _user_from_row(self, row):
        """读取完成业务所需的资料字段，控制调用方能拿到的数据。"""
        return User(row["user_id"], row["account"], row["nickname"], row["phone"], row["role"])

    def _save_login_attempt(self, user_id, attempts, locked_until):
        """保存账号连续登录失败的次数和锁定截止时间。"""
        self.connection.execute(
            "UPDATE users SET failed_attempts = ?, locked_until = ? WHERE user_id = ?",
            (attempts, locked_until, user_id),
        )

    def _invite_hash(self, code):
        """把随机邀请码转换成用于查找的 SHA-256 摘要。"""
        return hashlib.sha256(code.encode("utf-8")).hexdigest()

    def _log_action(self, actor_id, target_id, action):
        """记录资料访问等操作需要审计的编号、动作和时间。"""
        self.connection.execute(
            """INSERT INTO operation_logs (actor_id, object_type, object_id, action, created_at)
               VALUES (?, 'user', ?, ?, ?)""",
            (actor_id, target_id, action, now_text()),
        )

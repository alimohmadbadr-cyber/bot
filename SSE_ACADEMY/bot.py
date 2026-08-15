import asyncio
import logging
import os
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.helpers import escape_markdown

load_dotenv()
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s", level=logging.INFO
)
log = logging.getLogger(__name__)

GRADES = {"g1": "أولى إعدادي", "g2": "ثانية إعدادي", "g3": "ثالثة إعدادي"}
SUBJECTS = {
    "arabic": "اللغة العربية", "english": "اللغة الإنجليزية", "math": "الرياضيات",
    "social": "الدراسات الاجتماعية", "science": "العلوم", "religion": "التربية الدينية",
    "ai": "البرمجة والذكاء الاصطناعي",
}
CONTENT_TYPES = {
    "video": "فيديوهات", "book": "كتب PDF", "quiz": "كويزات", "exam": "امتحانات", "live": "لايفات",
}
PAGE_SIZE = 8

# Conversation states
(T_NAME, T_INFO, T_PHONE, A_TYPE, A_GRADE, A_SUBJECT, A_TITLE, A_LINK,
 S_TEACHER, S_NAME, S_GRADE, S_PHONE, S_PARENT1, S_PARENT2, SEARCH,
 N_AUDIENCE, N_USER_ID, N_MESSAGE, A_CHAPTER, A_LESSON, E_PICK, E_FIELD,
 E_VALUE, PUBLIC_SEARCH, TSUBMIT_KIND, TSUBMIT_DATA, ASSESSMENT_KIND,
 ASSESSMENT_SUBJECT, ASSESSMENT_CHAPTER, ASSESSMENT_LESSON,
 ASSESSMENT_TITLE, ASSESSMENT_MAX_SCORE, ASSESSMENT_CONTENT,
 RESULT_DATA) = range(34)


@dataclass(frozen=True)
class Settings:
    token: str
    admin_ids: frozenset[int]
    database_path: Path


def settings() -> Settings:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or token == "replace_with_a_new_token":
        raise RuntimeError("BOT_TOKEN is missing. Copy .env.example to .env and configure it.")
    try:
        admin_ids = frozenset(int(item.strip()) for item in os.getenv("ADMIN_IDS", "").split(",") if item.strip())
    except ValueError as exc:
        raise RuntimeError("ADMIN_IDS must be comma-separated numeric Telegram IDs.") from exc
    if not admin_ids:
        raise RuntimeError("At least one ADMIN_IDS value is required.")
    return Settings(token, admin_ids, Path(os.getenv("DATABASE_PATH", "academy.db")))


CFG = settings()


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(CFG.database_path)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def initialise_database() -> None:
    with db() as con:
        con.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE IF NOT EXISTS content (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK(kind IN ('video','book','quiz','exam','live')),
            grade TEXT NOT NULL, subject TEXT NOT NULL,
            title TEXT NOT NULL, link TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS teacher_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_user_id INTEGER NOT NULL, name TEXT NOT NULL,
            info TEXT NOT NULL, phone TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS teachers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_id TEXT NOT NULL UNIQUE, telegram_user_id INTEGER NOT NULL UNIQUE,
            name TEXT NOT NULL, info TEXT NOT NULL, phone TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_id TEXT NOT NULL UNIQUE, teacher_id INTEGER NOT NULL REFERENCES teachers(id),
            name TEXT NOT NULL, grade TEXT NOT NULL, phone TEXT NOT NULL,
            parent1 TEXT NOT NULL, parent2 TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS subscribers (
            telegram_user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS favorites (
            telegram_user_id INTEGER NOT NULL,
            content_id INTEGER NOT NULL REFERENCES content(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (telegram_user_id, content_id)
        );
        CREATE TABLE IF NOT EXISTS teacher_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, teacher_id INTEGER NOT NULL REFERENCES teachers(id),
            kind TEXT NOT NULL, grade TEXT NOT NULL, subject TEXT NOT NULL, chapter TEXT NOT NULL,
            lesson TEXT NOT NULL, title TEXT NOT NULL, link TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS attendance (
            teacher_id INTEGER NOT NULL, student_id INTEGER NOT NULL, attendance_date TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('present','absent')),
            PRIMARY KEY(teacher_id, student_id, attendance_date)
        );
        CREATE TABLE IF NOT EXISTS assessments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, teacher_id INTEGER NOT NULL REFERENCES teachers(id),
            kind TEXT NOT NULL CHECK(kind IN ('quiz','exam')), subject TEXT NOT NULL,
            chapter TEXT NOT NULL DEFAULT '', lesson TEXT NOT NULL DEFAULT '', title TEXT NOT NULL,
            max_score REAL NOT NULL DEFAULT 100,
            content_type TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS student_results (
            assessment_id INTEGER NOT NULL REFERENCES assessments(id) ON DELETE CASCADE,
            student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
            score REAL NOT NULL, submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (assessment_id, student_id)
        );
        """)
        # Safe one-time migration for databases created before chapters/lessons.
        columns = {row[1] for row in con.execute("PRAGMA table_info(content)")}
        if "chapter" not in columns:
            con.execute("ALTER TABLE content ADD COLUMN chapter TEXT NOT NULL DEFAULT ''")
        if "lesson" not in columns:
            con.execute("ALTER TABLE content ADD COLUMN lesson TEXT NOT NULL DEFAULT ''")
        assessment_columns = {row[1] for row in con.execute("PRAGMA table_info(assessments)")}
        if "content_type" not in assessment_columns:
            con.execute("ALTER TABLE assessments ADD COLUMN content_type TEXT NOT NULL DEFAULT ''")
        if "content" not in assessment_columns:
            con.execute("ALTER TABLE assessments ADD COLUMN content TEXT NOT NULL DEFAULT ''")


def public_id(prefix: str) -> str:
    # 48 bits of randomness; checked against the DB unique constraint on insert.
    return f"{prefix}-{secrets.token_hex(6).upper()}"


def admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in CFG.admin_ids)


async def deny_if_not_admin(update: Update) -> bool:
    if admin(update):
        return False
    if update.callback_query:
        await update.callback_query.answer("غير مسموح لك بهذا الإجراء.", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text("غير مسموح لك بهذا الإجراء.")
    return True


def main_keyboard(is_admin: bool, teacher_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(label, callback_data=f"grade:{key}")] for key, label in GRADES.items()]
    rows.append([InlineKeyboardButton("👨‍🏫 تسجيل مدرس", callback_data="teacher:apply")])
    if teacher_id is not None:  # approved teachers only
        rows.append([InlineKeyboardButton("👨‍🏫 لوحة المدرس", callback_data="teacher:panel")])
    rows.append([InlineKeyboardButton("🔎 بحث", callback_data="public:search"), InlineKeyboardButton("⭐ المفضلة", callback_data="favorites:list")])
    if is_admin:
        rows.append([InlineKeyboardButton("⚙️ لوحة الإدارة", callback_data="admin:home")])
    return InlineKeyboardMarkup(rows)


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إضافة محتوى", callback_data="admin:add"), InlineKeyboardButton("✏️ تعديل", callback_data="admin:edit")],
        [InlineKeyboardButton("🗑 حذف محتوى", callback_data="admin:delete"), InlineKeyboardButton("📥 مراجعة المحتوى", callback_data="admin:submissions")],
        [InlineKeyboardButton("📋 طلبات المدرسين", callback_data="admin:requests")],
        [InlineKeyboardButton("👨‍🏫 المدرسون", callback_data="admin:teachers"), InlineKeyboardButton("🪪 إضافة طالب", callback_data="admin:student")],
        [InlineKeyboardButton("🔎 بحث طالب", callback_data="admin:search"), InlineKeyboardButton("📊 الإحصاءات", callback_data="admin:stats")],
        [InlineKeyboardButton("📢 إرسال إشعار", callback_data="admin:notify")],
        [InlineKeyboardButton("🏠 الرئيسية", callback_data="home")],
    ])



def remember_subscriber(update: Update) -> None:
    user = update.effective_user
    if not user: return
    with db() as con:
        con.execute(
            "INSERT INTO subscribers(telegram_user_id,username,first_name,active,last_seen_at) VALUES(?,?,?,?,CURRENT_TIMESTAMP) "
            "ON CONFLICT(telegram_user_id) DO UPDATE SET username=excluded.username,first_name=excluded.first_name,active=1,last_seen_at=CURRENT_TIMESTAMP",
            (user.id,user.username,user.first_name,1),
        )

async def notifications_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await deny_if_not_admin(update): return ConversationHandler.END
    q=update.callback_query; await q.answer()
    await q.edit_message_text("اختر مستلمي الإشعار. بعدها أرسل نصًا أو صورة أو صوتًا.", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("📣 كل مستخدمي البوت",callback_data="notice:all")],
        [InlineKeyboardButton("👨‍🏫 المدرسون المعتمدون",callback_data="notice:teachers")],
        [InlineKeyboardButton("👤 شخص واحد برقم Telegram ID",callback_data="notice:one")],
        [InlineKeyboardButton("⬅️ رجوع",callback_data="admin:home")],
    ]))
    return N_AUDIENCE

async def notifications_audience(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await deny_if_not_admin(update): return ConversationHandler.END
    q=update.callback_query; await q.answer(); target=q.data.split(":",1)[1]
    if target=="one":
        await q.edit_message_text("أرسل Telegram ID للشخص. يجب أن يكون قد ضغط /start في البوت.")
        return N_USER_ID
    context.user_data["notice_target"]=target
    await q.edit_message_text("أرسل الآن النص أو الصورة أو الرسالة الصوتية أو ملف الصوت.")
    return N_MESSAGE

async def notifications_one_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await deny_if_not_admin(update): return ConversationHandler.END
    value=update.message.text.strip()
    if not value.isdigit():
        await update.message.reply_text("الـ Telegram ID يجب أن يكون أرقامًا فقط، أو اكتب /cancel."); return N_USER_ID
    context.user_data["notice_target"]="one"; context.user_data["notice_user_id"]=int(value)
    await update.message.reply_text("أرسل الآن النص أو الصورة أو الرسالة الصوتية أو ملف الصوت.")
    return N_MESSAGE

def notification_recipients(context: ContextTypes.DEFAULT_TYPE) -> list[int]:
    target=context.user_data.get("notice_target")
    if target=="one": return [context.user_data["notice_user_id"]]
    with db() as con:
        if target=="all": rows=con.execute("SELECT telegram_user_id FROM subscribers WHERE active=1").fetchall()
        elif target=="teachers": rows=con.execute("SELECT t.telegram_user_id FROM teachers t JOIN subscribers s ON s.telegram_user_id=t.telegram_user_id WHERE s.active=1").fetchall()
        else: rows=[]
    return [x["telegram_user_id"] for x in rows]

async def notifications_send(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await deny_if_not_admin(update): return ConversationHandler.END
    msg=update.effective_message
    audio_doc=bool(msg.document and (msg.document.mime_type or "").startswith("audio/"))
    if not (msg.text or msg.photo or msg.voice or msg.audio or audio_doc):
        await msg.reply_text("أرسل نصًا أو صورة أو رسالة صوتية أو ملفًا صوتيًا فقط، أو اكتب /cancel."); return N_MESSAGE
    recipients=notification_recipients(context)
    if not recipients:
        await msg.reply_text("لا يوجد مستلمون متاحون.",reply_markup=admin_keyboard()); return ConversationHandler.END
    sent=failed=0
    for chat_id in recipients:
        try:
            await context.bot.copy_message(chat_id=chat_id,from_chat_id=msg.chat_id,message_id=msg.message_id)
            sent+=1; await asyncio.sleep(.04)
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after)+1)
            try:
                await context.bot.copy_message(chat_id=chat_id,from_chat_id=msg.chat_id,message_id=msg.message_id); sent+=1
            except (Forbidden,BadRequest): failed+=1
        except Forbidden:
            failed+=1
            with db() as con: con.execute("UPDATE subscribers SET active=0 WHERE telegram_user_id=?",(chat_id,))
        except BadRequest: failed+=1
        except Exception: failed+=1; log.exception("Notification failed for %s",chat_id)
    await msg.reply_text(f"✅ تم إرسال الإشعار.\nنجح: {sent}\nلم يصل: {failed}",reply_markup=admin_keyboard())
    context.user_data.pop("notice_target",None); context.user_data.pop("notice_user_id",None)
    return ConversationHandler.END

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    remember_subscriber(update)
    with db() as con: teacher = con.execute("SELECT id FROM teachers WHERE telegram_user_id=?", (update.effective_user.id,)).fetchone()
    await update.effective_message.reply_text(
        "أهلًا بك في أكاديمية SSE التعليمية. اختر صفك الدراسي:",
        reply_markup=main_keyboard(admin(update), teacher['id'] if teacher else None),
    )


async def home_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    with db() as con: teacher = con.execute("SELECT id FROM teachers WHERE telegram_user_id=?", (update.effective_user.id,)).fetchone()
    await q.edit_message_text("أهلًا بك في أكاديمية SSE التعليمية. اختر صفك الدراسي:", reply_markup=main_keyboard(admin(update), teacher['id'] if teacher else None))


async def browse_grade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    grade = q.data.split(":", 1)[1]
    context.user_data["browse_grade"] = grade
    keyboard = [[InlineKeyboardButton(label, callback_data=f"subject:{key}")] for key, label in SUBJECTS.items()]
    keyboard.append([InlineKeyboardButton("⬅️ رجوع", callback_data="home")])
    await q.edit_message_text(f"الصف: {GRADES[grade]}\nاختر المادة:", reply_markup=InlineKeyboardMarkup(keyboard))


async def browse_subject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    subject = q.data.split(":", 1)[1]
    context.user_data["browse_subject"] = subject
    keyboard = [[InlineKeyboardButton(label, callback_data=f"content:{key}")] for key, label in CONTENT_TYPES.items()]
    keyboard.append([InlineKeyboardButton("⬅️ رجوع", callback_data=f"grade:{context.user_data['browse_grade']}")])
    await q.edit_message_text(f"المادة: {SUBJECTS[subject]}\nاختر نوع المحتوى:", reply_markup=InlineKeyboardMarkup(keyboard))


# Replace the existing browse_content function in bot.py with this one.
# It deliberately uses plain text: Telegram MarkdownV2 rejects unescaped
# characters such as ( ) . - that can occur in Arabic headings and URLs.

async def browse_content(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    data_parts = q.data.split(":")
    kind = data_parts[1]
    try:
        page = max(0, int(data_parts[2])) if len(data_parts) > 2 else 0
    except ValueError:
        page = 0
    grade = context.user_data.get("browse_grade")
    subject = context.user_data.get("browse_subject")

    if grade not in GRADES or subject not in SUBJECTS:
        await home_callback(update, context)
        return

    with db() as con:
        rows = con.execute(
            "SELECT id, title, link, chapter, lesson FROM content "
            "WHERE kind=? AND grade=? AND subject=? "
            "ORDER BY chapter COLLATE NOCASE, lesson COLLATE NOCASE, id",
            (kind, grade, subject),
        ).fetchall()

    total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, total_pages - 1)
    visible_rows = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    text = f"{CONTENT_TYPES[kind]} — {SUBJECTS[subject]} ({GRADES[grade]})\n"
    text += f"الصفحة {page + 1} من {total_pages}\n\n"
    text += "ستظهر عناصر المحتوى أسفل هذه الرسالة." if rows else "لا يوجد محتوى مضاف حتى الآن."

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ السابق", callback_data=f"content:{kind}:{page-1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("التالي ▶️", callback_data=f"content:{kind}:{page+1}"))
    keyboard = [nav] if nav else []
    keyboard.append([InlineKeyboardButton("⬅️ رجوع", callback_data=f"subject:{subject}")])

    await q.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )
    # Telegram file IDs stay available to the bot and let students download the
    # original PDF without an external link.
    for row in (r for r in visible_rows if r['link'].startswith('telegram_file:')):
        await context.bot.send_document(
            chat_id=update.effective_chat.id,
            document=row['link'].removeprefix('telegram_file:'),
            caption=f"الشابتر: {row['chapter'] or '-'} | الدرس: {row['lesson'] or '-'}\n{row['title']}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⭐ إضافة للمفضلة", callback_data=f"fav:add:{row['id']}")]]),
        )
    for row in (r for r in visible_rows if not r['link'].startswith('telegram_file:')):
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"الشابتر: {row['chapter'] or '-'} | الدرس: {row['lesson'] or '-'}\n{row['title']}\n{row['link']}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⭐ إضافة للمفضلة", callback_data=f"fav:add:{row['id']}")]]),
        )


async def teacher_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer()
    await q.edit_message_text("اكتب اسمك الثلاثي:")
    return T_NAME


async def teacher_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["t_name"] = update.message.text.strip()
    await update.message.reply_text("اكتب التخصص والخبرة باختصار:")
    return T_INFO


async def teacher_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["t_info"] = update.message.text.strip()
    await update.message.reply_text("اكتب رقم الهاتف للتواصل:")
    return T_PHONE


async def teacher_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    with db() as con:
        con.execute("DELETE FROM teacher_requests WHERE telegram_user_id=?", (update.effective_user.id,))
        con.execute("INSERT INTO teacher_requests(telegram_user_id,name,info,phone) VALUES(?,?,?,?)", (update.effective_user.id, context.user_data['t_name'], context.user_data['t_info'], update.message.text.strip()))
    await update.message.reply_text("✅ تم إرسال طلبك للإدارة للمراجعة.", reply_markup=main_keyboard(admin(update)))
    return ConversationHandler.END


async def admin_home(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q = update.callback_query; await q.answer()
    await q.edit_message_text("لوحة الإدارة", reply_markup=admin_keyboard())


async def admin_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await deny_if_not_admin(update): return ConversationHandler.END
    q = update.callback_query; await q.answer()
    await q.edit_message_text("اختر نوع المحتوى:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(v, callback_data=f"addtype:{k}")] for k,v in CONTENT_TYPES.items()]))
    return A_TYPE


async def admin_add_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer(); context.user_data['a_kind'] = q.data.split(':')[1]
    await q.edit_message_text("اختر الصف:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(v, callback_data=f"addgrade:{k}")] for k,v in GRADES.items()]))
    return A_GRADE


async def admin_add_grade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer(); context.user_data['a_grade'] = q.data.split(':')[1]
    await q.edit_message_text("اختر المادة:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(v, callback_data=f"addsubject:{k}")] for k,v in SUBJECTS.items()]))
    return A_SUBJECT


async def admin_add_subject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer(); context.user_data['a_subject'] = q.data.split(':')[1]
    await q.edit_message_text("اكتب رقم أو اسم الشابتر (مثال: 1 أو الجبر):")
    return A_CHAPTER


async def admin_add_chapter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['a_chapter'] = update.message.text.strip()
    await update.message.reply_text("اكتب رقم أو اسم الدرس داخل الشابتر:")
    return A_LESSON


async def admin_add_lesson(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['a_lesson'] = update.message.text.strip()
    await update.message.reply_text("أرسل عنوان المحتوى:")
    return A_TITLE


async def admin_add_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['a_title'] = update.message.text.strip()
    await update.message.reply_text("أرسل الرابط أو الوصف، أو أرفق ملف PDF مباشرة:")
    return A_LINK


async def admin_add_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.message.document:
        document = update.message.document
        if document.mime_type != "application/pdf" and not (document.file_name or "").lower().endswith(".pdf"):
            await update.message.reply_text("أرسل ملف PDF فقط، أو أرسل رابطًا/وصفًا كنص.")
            return A_LINK
        value = f"telegram_file:{document.file_id}"
    elif update.message.text:
        value = update.message.text.strip()
    else:
        await update.message.reply_text("أرسل ملف PDF أو رابطًا/وصفًا كنص.")
        return A_LINK
    with db() as con:
        con.execute("INSERT INTO content(kind,grade,subject,title,link,chapter,lesson) VALUES(?,?,?,?,?,?,?)", (context.user_data['a_kind'], context.user_data['a_grade'], context.user_data['a_subject'], context.user_data['a_title'], value, context.user_data['a_chapter'], context.user_data['a_lesson']))
    await update.message.reply_text("✅ تم حفظ المحتوى.", reply_markup=admin_keyboard())
    return ConversationHandler.END


async def admin_requests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q = update.callback_query; await q.answer()
    with db() as con: rows = con.execute("SELECT * FROM teacher_requests ORDER BY id").fetchall()
    if not rows:
        await q.edit_message_text("لا توجد طلبات معلقة.", reply_markup=admin_keyboard()); return
    text = "طلبات المدرسين:\n\n" + "\n\n".join(f"#{r['id']} — {r['name']}\n{r['info']}\n{r['phone']}" for r in rows)
    keys = [[InlineKeyboardButton(f"✅ قبول {r['name'][:20]}", callback_data=f"teacherok:{r['id']}"), InlineKeyboardButton("❌ رفض", callback_data=f"teacherno:{r['id']}")] for r in rows]
    keys.append([InlineKeyboardButton("⬅️ رجوع", callback_data="admin:home")])
    await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keys))


async def admin_teacher_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q = update.callback_query; await q.answer()
    action, raw_id = q.data.split(':'); request_id = int(raw_id)
    with db() as con:
        row = con.execute("SELECT * FROM teacher_requests WHERE id=?", (request_id,)).fetchone()
        if not row:
            await q.answer("هذا الطلب لم يعد موجودًا.", show_alert=True); return
        if action == 'teacherok':
            con.execute(
                "INSERT INTO teachers(public_id,telegram_user_id,name,info,phone) VALUES(?,?,?,?,?) "
                "ON CONFLICT(telegram_user_id) DO UPDATE SET name=excluded.name, info=excluded.info, phone=excluded.phone",
                (public_id('T'), row['telegram_user_id'], row['name'], row['info'], row['phone']),
            )
        con.execute("DELETE FROM teacher_requests WHERE id=?", (request_id,))
    accepted = action == 'teacherok'
    try:
        await context.bot.send_message(
            row['telegram_user_id'],
            "✅ تم قبول طلبك كمدرس. اكتب /start لفتح لوحة المدرس."
            if accepted else "نعتذر، لم يتم قبول طلب التسجيل كمدرس حاليًا."
        )
    except (Forbidden, BadRequest):
        log.info("Could not notify teacher applicant %s", row['telegram_user_id'])
    await q.edit_message_text("✅ تم قبول الطلب." if accepted else "❌ تم رفض الطلب.", reply_markup=admin_keyboard())


async def admin_teachers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q = update.callback_query; await q.answer()
    with db() as con: rows = con.execute("SELECT public_id,name,info,phone FROM teachers ORDER BY name").fetchall()
    text = "المدرسون المعتمدون:\n\n" + ("\n\n".join(f"{r['name']}\nID: {r['public_id']}\n{r['info']}\n{r['phone']}" for r in rows) if rows else "لا يوجد مدرسون معتمدون.")
    await q.edit_message_text(text, reply_markup=admin_keyboard())


async def student_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await deny_if_not_admin(update): return ConversationHandler.END
    q = update.callback_query; await q.answer()
    with db() as con: rows = con.execute("SELECT public_id,name FROM teachers ORDER BY name").fetchall()
    if not rows:
        await q.edit_message_text("اعتمد مدرسًا أولًا قبل إضافة طالب.", reply_markup=admin_keyboard()); return ConversationHandler.END
    names = '\n'.join(f"• {r['name']} — {r['public_id']}" for r in rows)
    await q.edit_message_text(f"أرسل ID المدرس:\n\n{names}")
    return S_TEACHER


async def student_teacher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    with db() as con: row = con.execute("SELECT id FROM teachers WHERE public_id=?", (update.message.text.strip().upper(),)).fetchone()
    if not row:
        await update.message.reply_text("ID غير صحيح. أرسله مرة أخرى أو /cancel."); return S_TEACHER
    context.user_data['s_teacher'] = row['id']; await update.message.reply_text("اكتب اسم الطالب الثلاثي:"); return S_NAME


async def student_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['s_name'] = update.message.text.strip()
    await update.message.reply_text("اختر الصف الدراسي:", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"studentgrade:{key}")] for key, label in GRADES.items()
    ]))
    return S_GRADE

async def student_grade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer()
    grade = q.data.split(':', 1)[1]
    context.user_data['s_grade'] = grade
    await q.edit_message_text("اكتب رقم هاتف الطالب:")
    return S_PHONE

async def student_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['s_phone'] = update.message.text.strip(); await update.message.reply_text("اكتب هاتف ولي الأمر الأول:"); return S_PARENT1

async def student_parent1(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['s_parent1'] = update.message.text.strip(); await update.message.reply_text("اكتب هاتف ولي الأمر الثاني أو لا يوجد:"); return S_PARENT2

async def student_parent2(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    pid = public_id('ST')
    with db() as con:
        con.execute("INSERT INTO students(public_id,teacher_id,name,grade,phone,parent1,parent2) VALUES(?,?,?,?,?,?,?)", (pid, context.user_data['s_teacher'], context.user_data['s_name'], context.user_data['s_grade'], context.user_data['s_phone'], context.user_data['s_parent1'], update.message.text.strip()))
    await update.message.reply_text(f"✅ تم إنشاء الطالب. ID: {pid}", reply_markup=admin_keyboard()); return ConversationHandler.END


async def search_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await deny_if_not_admin(update): return ConversationHandler.END
    q = update.callback_query; await q.answer(); await q.edit_message_text("أرسل ID الطالب:"); return SEARCH

async def search_student(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    with db() as con:
        row = con.execute("SELECT s.*, t.name teacher_name, t.public_id teacher_public_id FROM students s JOIN teachers t ON t.id=s.teacher_id WHERE s.public_id=?", (update.message.text.strip().upper(),)).fetchone()
    if not row:
        await update.message.reply_text("لم يتم العثور على طالب بهذا ID.", reply_markup=admin_keyboard()); return ConversationHandler.END
    grade_label = GRADES.get(row['grade'], row['grade'])
    text = f"الطالب: {row['name']}\nID: {row['public_id']}\nالصف: {grade_label}\nالمدرس: {row['teacher_name']} ({row['teacher_public_id']})\nهاتف الطالب: {row['phone']}\nولي الأمر 1: {row['parent1']}\nولي الأمر 2: {row['parent2']}"
    await update.message.reply_text(text, reply_markup=admin_keyboard()); return ConversationHandler.END


async def delete_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q = update.callback_query; await q.answer()
    with db() as con: rows = con.execute("SELECT id,kind,title FROM content ORDER BY id DESC LIMIT 50").fetchall()
    keys = [[InlineKeyboardButton(f"🗑 {CONTENT_TYPES[r['kind']]}: {r['title'][:30]}", callback_data=f"deleteask:{r['id']}")] for r in rows]
    keys.append([InlineKeyboardButton("⬅️ رجوع", callback_data="admin:home")])
    await q.edit_message_text("اختر محتوى لحذفه:" if rows else "لا يوجد محتوى.", reply_markup=InlineKeyboardMarkup(keys))

async def delete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q = update.callback_query; await q.answer()
    content_id = int(q.data.split(':')[1])
    await q.edit_message_text("⚠️ هل أنت متأكد من حذف هذا المحتوى؟", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ نعم، احذف", callback_data=f"delete:{content_id}"), InlineKeyboardButton("❌ إلغاء", callback_data="admin:delete")]
    ]))


async def delete_content(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q = update.callback_query; await q.answer()
    with db() as con: con.execute("DELETE FROM content WHERE id=?", (int(q.data.split(':')[1]),))
    await q.edit_message_text("✅ تم الحذف.", reply_markup=admin_keyboard())


async def edit_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await deny_if_not_admin(update): return ConversationHandler.END
    q = update.callback_query; await q.answer()
    with db() as con: rows = con.execute("SELECT id,title FROM content ORDER BY id DESC LIMIT 50").fetchall()
    if not rows:
        await q.edit_message_text("لا يوجد محتوى لتعديله.", reply_markup=admin_keyboard()); return ConversationHandler.END
    await q.edit_message_text("اختر المحتوى المطلوب تعديله:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(r['title'][:40], callback_data=f"editpick:{r['id']}")] for r in rows]))
    return E_PICK


async def edit_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer(); context.user_data['edit_id'] = int(q.data.split(':')[1])
    await q.edit_message_text("ماذا تريد تعديله؟", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("العنوان", callback_data="editfield:title")],
        [InlineKeyboardButton("الشابتر", callback_data="editfield:chapter"), InlineKeyboardButton("الدرس", callback_data="editfield:lesson")],
        [InlineKeyboardButton("الرابط أو ملف PDF", callback_data="editfield:link")],
    ]))
    return E_FIELD


async def edit_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer(); context.user_data['edit_field'] = q.data.split(':')[1]
    await q.edit_message_text("أرسل القيمة الجديدة. في حالة الملف، أرفق PDF مباشرة:")
    return E_VALUE


async def edit_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    field = context.user_data['edit_field']
    if field == 'link' and update.message.document:
        doc = update.message.document
        if doc.mime_type != 'application/pdf' and not (doc.file_name or '').lower().endswith('.pdf'):
            await update.message.reply_text("أرسل PDF فقط أو رابطًا نصيًا."); return E_VALUE
        value = f"telegram_file:{doc.file_id}"
    elif update.message.text:
        value = update.message.text.strip()
    else:
        await update.message.reply_text("أرسل نصًا أو PDF."); return E_VALUE
    with db() as con: con.execute(f"UPDATE content SET {field}=? WHERE id=?", (value, context.user_data['edit_id']))
    await update.message.reply_text("✅ تم تعديل المحتوى.", reply_markup=admin_keyboard())
    return ConversationHandler.END


async def favorites_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    content_id = int(q.data.rsplit(':', 1)[1])
    with db() as con:
        con.execute("INSERT OR IGNORE INTO favorites(telegram_user_id,content_id) VALUES(?,?)", (update.effective_user.id, content_id))
    await q.answer("تمت الإضافة للمفضلة ⭐", show_alert=True)


async def favorites_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query; await q.answer()
    with db() as con:
        rows = con.execute("SELECT c.id,c.title,c.link FROM favorites f JOIN content c ON c.id=f.content_id WHERE f.telegram_user_id=? ORDER BY f.created_at DESC", (update.effective_user.id,)).fetchall()
    if not rows:
        await q.edit_message_text("المفضلة فارغة حاليًا.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 الرئيسية", callback_data="home")]])); return
    await q.edit_message_text("⭐ المفضلة الخاصة بك:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 الرئيسية", callback_data="home")]]))
    for row in rows:
        actions = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 إزالة من المفضلة", callback_data=f"fav:remove:{row['id']}")]])
        if row['link'].startswith('telegram_file:'):
            await context.bot.send_document(chat_id=update.effective_chat.id, document=row['link'].removeprefix('telegram_file:'), caption=row['title'], reply_markup=actions)
        else:
            await context.bot.send_message(chat_id=update.effective_chat.id, text=f"{row['title']}\n{row['link']}", reply_markup=actions)


async def favorites_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query; await q.answer()
    with db() as con:
        con.execute("DELETE FROM favorites WHERE telegram_user_id=? AND content_id=?", (update.effective_user.id, int(q.data.rsplit(':', 1)[1])))
    await q.edit_message_text("✅ تمت الإزالة من المفضلة.", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("⭐ عرض المفضلة", callback_data="favorites:list"), InlineKeyboardButton("🏠 الرئيسية", callback_data="home")]
    ]))


async def platform_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q = update.callback_query; await q.answer()
    with db() as con:
        teachers = con.execute("SELECT COUNT(*) FROM teachers").fetchone()[0]
        students = con.execute("SELECT COUNT(*) FROM students").fetchone()[0]
        users = con.execute("SELECT COUNT(*) FROM subscribers WHERE active=1").fetchone()[0]
        content_count = con.execute("SELECT COUNT(*) FROM content").fetchone()[0]
    await q.edit_message_text(f"📊 إحصاءات المنصة\n\n👨‍🏫 المدرسون: {teachers}\n🧑‍🎓 الطلاب: {students}\n👥 مستخدمو البوت: {users}\n📚 عناصر المحتوى: {content_count}", reply_markup=admin_keyboard())


def owned_teacher(update: Update):
    with db() as con:
        return con.execute("SELECT * FROM teachers WHERE telegram_user_id=?", (update.effective_user.id,)).fetchone()


async def teacher_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    teacher = owned_teacher(update)
    if not teacher:
        await q.answer("لوحة المدرس تظهر بعد اعتماد طلبك فقط.", show_alert=True); return
    await q.answer()
    await q.edit_message_text(f"لوحة المدرس — {teacher['name']}\nID: {teacher['public_id']}", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ رفع محتوى للمراجعة", callback_data="teacher:submit")],
        [InlineKeyboardButton("👥 طلابي", callback_data="teacher:students")],
        [InlineKeyboardButton("📋 تسجيل الحضور", callback_data="teacher:attendance")],
        [InlineKeyboardButton("📝 إنشاء كويز أو امتحان", callback_data="teacher:assessment")],
        [InlineKeyboardButton("✍️ إدخال درجات الطلاب", callback_data="teacher:grades")],
        [InlineKeyboardButton("📊 تقرير حضور اليوم", callback_data="teacher:report")],
        [InlineKeyboardButton("🏠 الرئيسية", callback_data="home")],
    ]))


async def teacher_submit_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer()
    if not owned_teacher(update): return ConversationHandler.END
    await q.edit_message_text("اختر نوع المحتوى:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(v, callback_data=f"tskind:{k}")] for k,v in CONTENT_TYPES.items()]))
    return TSUBMIT_KIND


async def teacher_submit_kind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer(); context.user_data['ts_kind']=q.data.split(':')[1]
    context.user_data['ts_step'] = 'grade'
    await q.edit_message_text("اختر الصف:", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"tsgrade:{key}")] for key, label in GRADES.items()
    ]))
    return TSUBMIT_DATA


async def teacher_submit_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer()
    if not owned_teacher(update): return ConversationHandler.END
    prefix, value = q.data.split(':', 1)
    if prefix == 'tsgrade' and value in GRADES:
        context.user_data['ts_grade'] = value
        context.user_data['ts_step'] = 'subject'
        await q.edit_message_text("اختر المادة:", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(label, callback_data=f"tssubject:{key}")] for key, label in SUBJECTS.items()
        ]))
        return TSUBMIT_DATA
    if prefix == 'tssubject' and value in SUBJECTS:
        context.user_data['ts_subject'] = value
        context.user_data['ts_step'] = 'details'
        await q.edit_message_text(
            "أرسل باقي البيانات في رسالة واحدة:\n"
            "الشابتر | الدرس | العنوان | الرابط\n\n"
            "مثال: الجبر | المعادلات | شرح الدرس الأول | https://example.com"
        )
        return TSUBMIT_DATA
    await q.edit_message_text("الاختيار غير صحيح. ابدأ من لوحة المدرس.")
    return ConversationHandler.END


async def teacher_submit_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    teacher=owned_teacher(update); parts=[x.strip() for x in update.message.text.split('|')]
    if not teacher or context.user_data.get('ts_step') != 'details' or len(parts)!=4 or not all(parts):
        await update.message.reply_text("الصيغة غير صحيحة. أرسل 4 خانات: الشابتر | الدرس | العنوان | الرابط، أو /cancel."); return TSUBMIT_DATA
    with db() as con:
        con.execute("INSERT INTO teacher_submissions(teacher_id,kind,grade,subject,chapter,lesson,title,link) VALUES(?,?,?,?,?,?,?,?)", (teacher['id'], context.user_data['ts_kind'], context.user_data['ts_grade'], context.user_data['ts_subject'], *parts))
    await update.message.reply_text("✅ تم إرسال المحتوى للإدارة. سيصلك إشعار عند القبول أو الرفض.", reply_markup=main_keyboard(False, teacher['id']))
    return ConversationHandler.END


async def assessment_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer()
    if not owned_teacher(update): return ConversationHandler.END
    await q.edit_message_text(
        "اختر نوع الاختبار:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📝 كويز", callback_data="assessmentkind:quiz")],
            [InlineKeyboardButton("📄 امتحان", callback_data="assessmentkind:exam")],
        ]),
    )
    return ASSESSMENT_KIND


async def assessment_kind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer()
    kind = q.data.split(":", 1)[1]
    if kind not in ("quiz", "exam") or not owned_teacher(update):
        return ConversationHandler.END
    context.user_data["assessment_kind"] = kind
    await q.edit_message_text("اختر المادة:", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"assesssubject:{key}")] for key, label in SUBJECTS.items()
    ]))
    return ASSESSMENT_SUBJECT


async def assessment_subject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer()
    subject = q.data.split(':', 1)[1]
    if subject not in SUBJECTS: return ASSESSMENT_SUBJECT
    context.user_data["assessment_subject"] = subject
    await q.edit_message_text("اكتب الشابتر أو الوحدة (أو اكتب - إذا غير موجود):")
    return ASSESSMENT_CHAPTER


async def assessment_chapter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["assessment_chapter"] = update.message.text.strip()
    await update.message.reply_text("اكتب الدرس (أو اكتب - إذا غير موجود):")
    return ASSESSMENT_LESSON


async def assessment_lesson(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["assessment_lesson"] = update.message.text.strip()
    await update.message.reply_text("اكتب عنوان الكويز أو الامتحان:")
    return ASSESSMENT_TITLE


async def assessment_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["assessment_title"] = update.message.text.strip()
    await update.message.reply_text("اكتب الدرجة النهائية (مثال: 20):")
    return ASSESSMENT_MAX_SCORE


async def assessment_max_score(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        maximum = float(update.message.text.strip())
        if maximum <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("الدرجة النهائية يجب أن تكون رقمًا أكبر من صفر.")
        return ASSESSMENT_MAX_SCORE
    context.user_data["assessment_max_score"] = maximum
    await update.message.reply_text(
        "اكتب أسئلة الكويز أو الامتحان في رسالة واحدة، أو أرسل صورة واضحة للأسئلة الآن.\n"
        "يمكنك الإلغاء في أي وقت عبر /cancel."
    )
    return ASSESSMENT_CONTENT


async def assessment_content(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    teacher = owned_teacher(update)
    if not teacher:
        return ConversationHandler.END

    if update.message.text:
        content_type, content = "text", update.message.text.strip()
    elif update.message.photo:
        content_type, content = "photo", update.message.photo[-1].file_id
    else:
        await update.message.reply_text("اكتب الأسئلة أو أرسل صورة فقط، أو اكتب /cancel.")
        return ASSESSMENT_CONTENT

    if not content:
        await update.message.reply_text("المحتوى لا يمكن أن يكون فارغًا.")
        return ASSESSMENT_CONTENT

    with db() as con:
        con.execute(
            "INSERT INTO assessments(teacher_id,kind,subject,chapter,lesson,title,max_score,content_type,content) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                teacher["id"], context.user_data["assessment_kind"],
                context.user_data["assessment_subject"], context.user_data["assessment_chapter"],
                context.user_data["assessment_lesson"], context.user_data["assessment_title"],
                context.user_data["assessment_max_score"], content_type, content,
            ),
        )
    for key in ("assessment_kind", "assessment_subject", "assessment_chapter", "assessment_lesson", "assessment_title", "assessment_max_score"):
        context.user_data.pop(key, None)
    await update.message.reply_text(
        "✅ تم حفظ الاختبار ومحتواه. استخدم زر إدخال الدرجات لتسجيل نتائج الطلاب.",
        reply_markup=main_keyboard(False, teacher["id"]),
    )
    return ConversationHandler.END


async def grade_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q=update.callback_query; await q.answer(); teacher=owned_teacher(update)
    if not teacher: return ConversationHandler.END
    with db() as con:
        students=con.execute("SELECT id,name,public_id FROM students WHERE teacher_id=?",(teacher['id'],)).fetchall()
        tests=con.execute("SELECT id,kind,title,max_score FROM assessments WHERE teacher_id=? ORDER BY id DESC",(teacher['id'],)).fetchall()
    if not students or not tests:
        await q.edit_message_text("أضف طلابًا واختبارات أولًا.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ لوحة المدرس", callback_data="teacher:panel")]]))
        return ConversationHandler.END
    context.user_data['grade_tests'] = [dict(x) for x in tests]
    await q.edit_message_text("اختر الطالب:", reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🧑‍🎓 {s['name']}", callback_data=f"resultstudent:{s['id']}")] for s in students]
        + [[InlineKeyboardButton("⬅️ لوحة المدرس", callback_data="teacher:panel")]]
    ))
    return RESULT_DATA


async def grade_pick_student(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer(); teacher = owned_teacher(update)
    if not teacher: return ConversationHandler.END
    student_id = int(q.data.split(':', 1)[1])
    with db() as con:
        student = con.execute("SELECT name FROM students WHERE id=? AND teacher_id=?", (student_id, teacher['id'])).fetchone()
    if not student: return ConversationHandler.END
    context.user_data['result_student_id'] = student_id
    tests = context.user_data.get('grade_tests', [])
    await q.edit_message_text(f"الطالب: {student['name']}\nاختر الكويز أو الامتحان:", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{'🧪' if x['kind']=='quiz' else '📄'} {x['title']} / {x['max_score']}", callback_data=f"resulttest:{x['id']}")] for x in tests
    ]))
    return RESULT_DATA


async def grade_pick_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer(); teacher = owned_teacher(update)
    if not teacher: return ConversationHandler.END
    test_id = int(q.data.split(':', 1)[1])
    with db() as con:
        test = con.execute("SELECT title,max_score FROM assessments WHERE id=? AND teacher_id=?", (test_id, teacher['id'])).fetchone()
    if not test: return ConversationHandler.END
    context.user_data['result_test_id'] = test_id
    await q.edit_message_text(f"الاختبار: {test['title']}\nاكتب الدرجة من {test['max_score']}:")
    return RESULT_DATA


async def grade_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    teacher=owned_teacher(update)
    student_id = context.user_data.get('result_student_id'); test_id = context.user_data.get('result_test_id')
    try: score=float(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("اكتب الدرجة كرقم فقط."); return RESULT_DATA
    if not teacher or not student_id or not test_id:
        await update.message.reply_text("انتهت الجلسة. ابدأ من لوحة المدرس."); return ConversationHandler.END
    with db() as con:
        test=con.execute("SELECT max_score FROM assessments WHERE id=? AND teacher_id=?",(test_id,teacher['id'])).fetchone()
        student=con.execute("SELECT 1 FROM students WHERE id=? AND teacher_id=?",(student_id,teacher['id'])).fetchone()
        if not test or not student or score<0 or score>test['max_score']:
            await update.message.reply_text("تأكد من الأرقام وأن الدرجة لا تتجاوز الدرجة النهائية."); return RESULT_DATA
        con.execute("INSERT INTO student_results(assessment_id,student_id,score) VALUES(?,?,?) ON CONFLICT(assessment_id,student_id) DO UPDATE SET score=excluded.score",(test_id,student_id,score))
    await update.message.reply_text("✅ تم حفظ الدرجة.", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إدخال درجة أخرى", callback_data="teacher:grades")],
        [InlineKeyboardButton("⬅️ لوحة المدرس", callback_data="teacher:panel")]
    ]))
    return ConversationHandler.END


async def teacher_students(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q=update.callback_query; await q.answer(); teacher=owned_teacher(update)
    if not teacher: return
    with db() as con: rows=con.execute("SELECT public_id,name,grade FROM students WHERE teacher_id=? ORDER BY name",(teacher['id'],)).fetchall()
    text=f"👥 طلابي ({len(rows)})\n\n" + ("\n".join(f"• {r['name']} — {r['grade']} — {r['public_id']}" for r in rows) if rows else "لا يوجد طلاب مربوطون بك.")
    await q.edit_message_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ لوحة المدرس",callback_data="teacher:panel")]]))


async def teacher_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q=update.callback_query; await q.answer(); teacher=owned_teacher(update)
    if not teacher: return
    from datetime import date
    with db() as con:
        rows=con.execute(
            "SELECT s.id,s.name,a.status FROM students s LEFT JOIN attendance a "
            "ON a.student_id=s.id AND a.teacher_id=? AND a.attendance_date=? "
            "WHERE s.teacher_id=? ORDER BY s.name", (teacher['id'], date.today().isoformat(), teacher['id'])
        ).fetchall()
    keys=[]
    for r in rows:
        present = "✅ حاضر" if r['status']=='present' else "☑️ حاضر"
        absent = "❌ غائب" if r['status']=='absent' else "☐ غائب"
        keys.append([InlineKeyboardButton(f"{r['name'][:18]} | {present}",callback_data=f"att:p:{r['id']}"), InlineKeyboardButton(absent,callback_data=f"att:a:{r['id']}")])
    keys.append([InlineKeyboardButton("📊 التقرير",callback_data="teacher:report")])
    keys.append([InlineKeyboardButton("⬅️ لوحة المدرس",callback_data="teacher:panel")])
    await q.edit_message_text("سجّل حضور اليوم:",reply_markup=InlineKeyboardMarkup(keys))


async def mark_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from datetime import date
    q=update.callback_query
    teacher=owned_teacher(update)
    if not teacher:
        await q.answer("غير مسموح.", show_alert=True); return
    _, code, raw_id=q.data.split(':'); status='present' if code=='p' else 'absent'
    with db() as con:
        student = con.execute("SELECT 1 FROM students WHERE id=? AND teacher_id=?", (int(raw_id), teacher['id'])).fetchone()
        if not student:
            await q.answer("غير مسموح بتعديل هذا الطالب.", show_alert=True); return
        con.execute("INSERT INTO attendance(teacher_id,student_id,attendance_date,status) VALUES(?,?,?,?) ON CONFLICT(teacher_id,student_id,attendance_date) DO UPDATE SET status=excluded.status",(teacher['id'],int(raw_id),date.today().isoformat(),status))
    await q.answer("تم التسجيل")
    # Refresh the same keyboard so the selected status is immediately visible.
    with db() as con:
        rows=con.execute(
            "SELECT s.id,s.name,a.status FROM students s LEFT JOIN attendance a "
            "ON a.student_id=s.id AND a.teacher_id=? AND a.attendance_date=? "
            "WHERE s.teacher_id=? ORDER BY s.name", (teacher['id'], date.today().isoformat(), teacher['id'])
        ).fetchall()
    keys=[]
    for r in rows:
        present = "✅ حاضر" if r['status']=='present' else "☑️ حاضر"
        absent = "❌ غائب" if r['status']=='absent' else "☐ غائب"
        keys.append([InlineKeyboardButton(f"{r['name'][:18]} | {present}",callback_data=f"att:p:{r['id']}"), InlineKeyboardButton(absent,callback_data=f"att:a:{r['id']}")])
    keys.extend([[InlineKeyboardButton("📊 التقرير",callback_data="teacher:report")], [InlineKeyboardButton("⬅️ لوحة المدرس",callback_data="teacher:panel")]])
    await q.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(keys))


async def attendance_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from datetime import date
    q=update.callback_query; await q.answer(); teacher=owned_teacher(update)
    if not teacher: return
    with db() as con: rows=con.execute("SELECT s.name,a.status FROM attendance a JOIN students s ON s.id=a.student_id WHERE a.teacher_id=? AND a.attendance_date=? ORDER BY s.name",(teacher['id'],date.today().isoformat())).fetchall()
    present=sum(r['status']=='present' for r in rows); absent=sum(r['status']=='absent' for r in rows)
    details="\n".join(f"{'✅' if r['status']=='present' else '❌'} {r['name']}" for r in rows) or "لم يتم تسجيل حضور بعد."
    await q.edit_message_text(f"📊 تقرير اليوم\nحاضر: {present} | غائب: {absent}\n\n{details}",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ لوحة المدرس",callback_data="teacher:panel")]]))


async def admin_submissions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q=update.callback_query; await q.answer()
    with db() as con: rows=con.execute("SELECT x.*,t.name teacher_name FROM teacher_submissions x JOIN teachers t ON t.id=x.teacher_id WHERE x.status='pending' ORDER BY x.id").fetchall()
    if not rows: await q.edit_message_text("لا توجد محتويات معلقة.",reply_markup=admin_keyboard()); return
    text="طلبات المحتوى:\n\n"+"\n\n".join(f"#{r['id']} — {r['teacher_name']}\n{r['kind']} | {r['title']}\n{r['link']}" for r in rows)
    keys=[[InlineKeyboardButton("✅ قبول",callback_data=f"subok:{r['id']}"),InlineKeyboardButton("❌ رفض",callback_data=f"subno:{r['id']}")] for r in rows]
    await q.edit_message_text(text,reply_markup=InlineKeyboardMarkup(keys))


async def admin_submission_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny_if_not_admin(update): return
    q=update.callback_query; await q.answer(); action,raw=q.data.split(':'); sid=int(raw)
    with db() as con:
        row=con.execute("SELECT x.*,t.telegram_user_id FROM teacher_submissions x JOIN teachers t ON t.id=x.teacher_id WHERE x.id=?",(sid,)).fetchone()
        if not row: return
        if action=='subok': con.execute("INSERT INTO content(kind,grade,subject,title,link,chapter,lesson) VALUES(?,?,?,?,?,?,?)",(row['kind'],row['grade'],row['subject'],row['title'],row['link'],row['chapter'],row['lesson']))
        con.execute("UPDATE teacher_submissions SET status=? WHERE id=?",('approved' if action=='subok' else 'rejected',sid))
    verdict='تمت الموافقة ونشر' if action=='subok' else 'تم رفض'
    await context.bot.send_message(row['telegram_user_id'],f"{verdict} المحتوى: {row['title']}")
    await q.edit_message_text(f"✅ {verdict} المحتوى.",reply_markup=admin_keyboard())


async def public_search_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query; await q.answer()
    await q.edit_message_text("اكتب اسم مدرس أو عنوان درس أو فيديو أو كويز أو امتحان:")
    return PUBLIC_SEARCH


async def public_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    term = update.message.text.strip()
    with db() as con:
        content = con.execute("SELECT id,title,kind,chapter,lesson,link FROM content WHERE title LIKE ? OR chapter LIKE ? OR lesson LIKE ? LIMIT 15", (f"%{term}%",)*3).fetchall()
        teachers = con.execute("SELECT name,info FROM teachers WHERE name LIKE ? OR info LIKE ? LIMIT 10", (f"%{term}%",)*2).fetchall()
    parts = []
    if teachers: parts.append("👨‍🏫 مدرسون:\n" + "\n".join(f"• {r['name']} — {r['info']}" for r in teachers))
    if content: parts.append("📚 محتوى:\n" + "\n".join(f"• {r['title']} ({CONTENT_TYPES[r['kind']]}) — شابتر {r['chapter'] or '-'}، درس {r['lesson'] or '-'}" for r in content))
    if not parts: parts.append("لا توجد نتائج مطابقة.")
    keys = []
    for r in content:
        row = [InlineKeyboardButton(f"⭐ {r['title'][:22]}", callback_data=f"fav:add:{r['id']}")]
        if r['link'].startswith(('http://', 'https://')):
            row.insert(0, InlineKeyboardButton("🔗 فتح", url=r['link']))
        keys.append(row)
    keys.append([InlineKeyboardButton("🏠 الرئيسية", callback_data="home")])
    await update.message.reply_text("\n\n".join(parts), reply_markup=InlineKeyboardMarkup(keys))
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.effective_message.reply_text("تم إلغاء العملية.", reply_markup=main_keyboard(admin(update)))
    return ConversationHandler.END


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Unhandled exception while processing update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        await update.effective_message.reply_text("حدث خطأ مؤقت. حاول مرة أخرى أو اكتب /start.")


def conversation(entry, states):
    return ConversationHandler(entry_points=entry, states=states, fallbacks=[CommandHandler('cancel', cancel), CommandHandler('start', start)], allow_reentry=True)


def build_application() -> Application:
    app = Application.builder().token(CFG.token).build()
    app.add_handler(CommandHandler('start', start))
    app.add_handler(CommandHandler('cancel', cancel))
    app.add_handler(conversation([CallbackQueryHandler(teacher_start, pattern=r'^teacher:apply$')], {T_NAME:[MessageHandler(filters.TEXT & ~filters.COMMAND, teacher_name)], T_INFO:[MessageHandler(filters.TEXT & ~filters.COMMAND, teacher_info)], T_PHONE:[MessageHandler(filters.TEXT & ~filters.COMMAND, teacher_phone)]}))
    app.add_handler(conversation([CallbackQueryHandler(admin_add_start, pattern=r'^admin:add$')], {A_TYPE:[CallbackQueryHandler(admin_add_type, pattern=r'^addtype:')], A_GRADE:[CallbackQueryHandler(admin_add_grade, pattern=r'^addgrade:')], A_SUBJECT:[CallbackQueryHandler(admin_add_subject, pattern=r'^addsubject:')], A_CHAPTER:[MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_chapter)], A_LESSON:[MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_lesson)], A_TITLE:[MessageHandler(filters.TEXT & ~filters.COMMAND, admin_add_title)], A_LINK:[MessageHandler((filters.TEXT | filters.Document.PDF) & ~filters.COMMAND, admin_add_link)]}))
    app.add_handler(conversation([CallbackQueryHandler(edit_start, pattern=r'^admin:edit$')], {E_PICK:[CallbackQueryHandler(edit_pick, pattern=r'^editpick:')], E_FIELD:[CallbackQueryHandler(edit_field, pattern=r'^editfield:')], E_VALUE:[MessageHandler((filters.TEXT | filters.Document.PDF) & ~filters.COMMAND, edit_value)]}))
    app.add_handler(conversation([CallbackQueryHandler(public_search_start, pattern=r'^public:search$')], {PUBLIC_SEARCH:[MessageHandler(filters.TEXT & ~filters.COMMAND, public_search)]}))
    app.add_handler(conversation([CallbackQueryHandler(teacher_submit_start, pattern=r'^teacher:submit$')], {TSUBMIT_KIND:[CallbackQueryHandler(teacher_submit_kind, pattern=r'^tskind:')], TSUBMIT_DATA:[CallbackQueryHandler(teacher_submit_choice, pattern=r'^(tsgrade|tssubject):'), MessageHandler(filters.TEXT & ~filters.COMMAND, teacher_submit_data)]}))
    app.add_handler(conversation([CallbackQueryHandler(assessment_start, pattern=r'^teacher:assessment$')], {
        ASSESSMENT_KIND: [CallbackQueryHandler(assessment_kind, pattern=r'^assessmentkind:')],
        ASSESSMENT_SUBJECT: [CallbackQueryHandler(assessment_subject, pattern=r'^assesssubject:')],
        ASSESSMENT_CHAPTER: [MessageHandler(filters.TEXT & ~filters.COMMAND, assessment_chapter)],
        ASSESSMENT_LESSON: [MessageHandler(filters.TEXT & ~filters.COMMAND, assessment_lesson)],
        ASSESSMENT_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, assessment_title)],
        ASSESSMENT_MAX_SCORE: [MessageHandler(filters.TEXT & ~filters.COMMAND, assessment_max_score)],
        ASSESSMENT_CONTENT: [MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, assessment_content)],
    }))
    app.add_handler(conversation([CallbackQueryHandler(grade_start, pattern=r'^teacher:grades$')], {RESULT_DATA:[CallbackQueryHandler(grade_pick_student, pattern=r'^resultstudent:'), CallbackQueryHandler(grade_pick_test, pattern=r'^resulttest:'), MessageHandler(filters.TEXT & ~filters.COMMAND, grade_save)]}))
    app.add_handler(conversation([CallbackQueryHandler(student_start, pattern=r'^admin:student$')], {S_TEACHER:[MessageHandler(filters.TEXT & ~filters.COMMAND, student_teacher)], S_NAME:[MessageHandler(filters.TEXT & ~filters.COMMAND, student_name)], S_GRADE:[CallbackQueryHandler(student_grade, pattern=r'^studentgrade:')], S_PHONE:[MessageHandler(filters.TEXT & ~filters.COMMAND, student_phone)], S_PARENT1:[MessageHandler(filters.TEXT & ~filters.COMMAND, student_parent1)], S_PARENT2:[MessageHandler(filters.TEXT & ~filters.COMMAND, student_parent2)]}))
    app.add_handler(conversation([CallbackQueryHandler(search_start, pattern=r'^admin:search$')], {SEARCH:[MessageHandler(filters.TEXT & ~filters.COMMAND, search_student)]}))
    notification_filter = (filters.TEXT | filters.PHOTO | filters.VOICE | filters.AUDIO | filters.Document.AUDIO) & ~filters.COMMAND
    app.add_handler(conversation([CallbackQueryHandler(notifications_start, pattern=r'^admin:notify$')], {
        N_AUDIENCE:[CallbackQueryHandler(notifications_audience, pattern=r'^notice:')],
        N_USER_ID:[MessageHandler(filters.TEXT & ~filters.COMMAND, notifications_one_user)],
        N_MESSAGE:[MessageHandler(notification_filter, notifications_send)],
    }))
    app.add_handler(CallbackQueryHandler(home_callback, pattern=r'^home$'))
    app.add_handler(CallbackQueryHandler(browse_grade, pattern=r'^grade:'))
    app.add_handler(CallbackQueryHandler(browse_subject, pattern=r'^subject:'))
    app.add_handler(CallbackQueryHandler(browse_content, pattern=r'^content:'))
    app.add_handler(CallbackQueryHandler(admin_home, pattern=r'^admin:home$'))
    app.add_handler(CallbackQueryHandler(admin_requests, pattern=r'^admin:requests$'))
    app.add_handler(CallbackQueryHandler(admin_teacher_action, pattern=r'^(teacherok|teacherno):'))
    app.add_handler(CallbackQueryHandler(admin_teachers, pattern=r'^admin:teachers$'))
    app.add_handler(CallbackQueryHandler(delete_menu, pattern=r'^admin:delete$'))
    app.add_handler(CallbackQueryHandler(delete_confirm, pattern=r'^deleteask:'))
    app.add_handler(CallbackQueryHandler(delete_content, pattern=r'^delete:'))
    app.add_handler(CallbackQueryHandler(teacher_panel, pattern=r'^teacher:panel$'))
    app.add_handler(CallbackQueryHandler(teacher_students, pattern=r'^teacher:students$'))
    app.add_handler(CallbackQueryHandler(teacher_attendance, pattern=r'^teacher:attendance$'))
    app.add_handler(CallbackQueryHandler(mark_attendance, pattern=r'^att:'))
    app.add_handler(CallbackQueryHandler(attendance_report, pattern=r'^teacher:report$'))
    app.add_handler(CallbackQueryHandler(admin_submissions, pattern=r'^admin:submissions$'))
    app.add_handler(CallbackQueryHandler(admin_submission_action, pattern=r'^(subok|subno):'))
    app.add_handler(CallbackQueryHandler(platform_stats, pattern=r'^admin:stats$'))
    app.add_handler(CallbackQueryHandler(favorites_add, pattern=r'^fav:add:'))
    app.add_handler(CallbackQueryHandler(favorites_list, pattern=r'^favorites:list$'))
    app.add_handler(CallbackQueryHandler(favorites_remove, pattern=r'^fav:remove:'))
    app.add_error_handler(error_handler)
    return app


if __name__ == '__main__':
    initialise_database()
    log.info('Starting academy bot')
    build_application().run_polling(drop_pending_updates=True)

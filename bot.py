"""
MaCool Bot - Materials organizer for electrical contracting jobs.
Telegram bot with buttons + natural language support.
"""

import asyncio
import logging
import os
import re
from datetime import datetime
from typing import Optional, List, Dict, Any

from dotenv import load_dotenv
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup,
    KeyboardButton, BotCommand
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters, ConversationHandler
)
from telegram.constants import ParseMode

import database as db

load_dotenv()

# ---------- Config ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY") or os.getenv("XAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")  # or https://api.x.ai/v1
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")  # or grok-beta / grok-2 etc.

# Comma-separated Telegram user IDs that are allowed. Leave empty to allow everyone initially.
ALLOWED_USERS_STR = os.getenv("ALLOWED_USERS", "")
ALLOWED_USERS = [int(x.strip()) for x in ALLOWED_USERS_STR.split(",") if x.strip().isdigit()]

# First user who /start becomes admin if no admins yet (optional convenience)
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Conversation states
WAITING_JOB_NAME, WAITING_MATERIAL, WAITING_EDIT = range(3)


# ---------- Helpers ----------

def status_emoji(status: str) -> str:
    return {
        "needed": "🔴",
        "ordered": "🟡",
        "partial": "🟠",
        "received": "🟢",
        "unknown": "⚪",
    }.get(status, "⚪")


def format_material(m: Dict, show_job: bool = False) -> str:
    status = m.get("status") or db.compute_status(m)
    emoji = status_emoji(status)
    qty_needed = m.get("quantity_needed") or 0
    qty_ord = m.get("quantity_ordered") or 0
    qty_rec = m.get("quantity_received") or 0
    unit = m.get("unit") or "pcs"

    line = f"{emoji} *{m['name']}*\n"
    line += f"   Need: {qty_needed} {unit}"
    if qty_ord:
        line += f" | Ordered: {qty_ord}"
    if qty_rec:
        line += f" | Received: {qty_rec}"
    if m.get("date_ordered"):
        line += f"\n   Ordered: {m['date_ordered']}"
    if m.get("date_received"):
        line += f" | Received: {m['date_received']}"
    if m.get("notes"):
        line += f"\n   _{m['notes']}_"
    if show_job and m.get("job_name"):
        line += f"\n   📁 {m['job_name']}"
    return line


def main_menu_keyboard():
    keyboard = [
        [KeyboardButton("📋 Jobs"), KeyboardButton("🔴 Missing Items")],
        [KeyboardButton("📝 To Order"), KeyboardButton("🟡 Ordered")],
        [KeyboardButton("➕ New Job"), KeyboardButton("🔍 Search")],
        [KeyboardButton("❓ Help")]
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


async def ensure_user(update: Update):
    user = update.effective_user
    db.upsert_user(user.id, user.username, user.first_name)
    return user


async def check_access(update: Update) -> bool:
    user = update.effective_user
    if not db.is_allowed(user.id):
        await update.effective_message.reply_text(
            "⛔ You are not authorized to use MaCool Bot.\n"
            "Ask an admin to add you with /adduser."
        )
        return False
    return True


async def ensure_admin_bootstrap(user):
    """Make the first user an admin if no admins exist yet."""
    admins = db.get_admins()
    if not admins:
        db.set_user_role(user.id, "admin")
        logger.info(f"Bootstrap: made user {user.id} ({user.first_name}) an admin")
        return True
    return False


# ---------- LLM Natural Language ----------

async def parse_with_llm(text: str, context_jobs: List[Dict], context_materials: List[Dict] = None) -> Optional[Dict]:
    """
    Ask the LLM to interpret the user message and return a structured action.
    Returns dict like:
    {
      "action": "add_material" | "mark_ordered" | "mark_received" | "list_missing" | "create_job" | "query" | "none",
      "job_name": "...",
      "job_id": 123,
      "material_name": "...",
      "quantity": 10,
      "unit": "ft",
      "notes": "...",
      "response": "natural language reply if just answering"
    }
    """
    if not OPENAI_API_KEY:
        return None

    try:
        from openai import AsyncOpenAI
        client = AsyncOpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)

        jobs_summary = "\n".join([f"- ID {j['id']}: {j['name']} ({j['status']})" for j in context_jobs[:15]])
        mats_summary = ""
        if context_materials:
            mats_summary = "\nCurrent materials context:\n" + "\n".join(
                [f"- {m['name']} (job: {m.get('job_name', m.get('job_id'))})" for m in context_materials[:20]]
            )

        system = f"""You are the brain of MaCool Bot, a materials tracking assistant for an electrical contracting company.
Jobs and materials are tracked with statuses: needed, ordered, partial, received.

Current active jobs:
{jobs_summary}
{mats_summary}

User message: "{text}"

Respond ONLY with valid JSON (no markdown) in this exact structure:
{{
  "action": "create_job" | "add_material" | "mark_ordered" | "mark_received" | "list_missing" | "list_job" | "search" | "query" | "none",
  "job_id": null or number,
  "job_name": "string or null",
  "material_name": "string or null",
  "quantity": null or number,
  "unit": "pcs" or "ft" or other,
  "notes": "string or null",
  "response": "short helpful reply if action is query or none"
}}

Rules:
- Prefer matching existing job by name (fuzzy ok).
- For add_material, extract quantity and unit if present (e.g. "500 ft 12/2 romex").
- If user says "ordered" or "received" for something, use mark_ordered / mark_received.
- If unclear, use action "none" and put a clarifying question in "response".
"""

        resp = await client.chat.completions.create(
            model=LLM_MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": text}
            ],
            temperature=0.1,
            max_tokens=400,
        )
        content = resp.choices[0].message.content.strip()
        # Clean possible markdown
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\n?", "", content)
            content = re.sub(r"\n?```$", "", content)
        import json
        return json.loads(content)
    except Exception as e:
        logger.error(f"LLM parse error: {e}")
        return None


# ---------- Command Handlers ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    user = await ensure_user(update)
    became_admin = await ensure_admin_bootstrap(user)

    text = (
        f"⚡ *Welcome to MaCool Bot*, {user.first_name}!\n\n"
        "I help track materials for your electrical jobs.\n\n"
        "*Quick actions:*\n"
        "• Tap *Jobs* to see active jobs\n"
        "• Tap *Missing Items* for everything still needed\n"
        "• Or just type naturally, e.g.:\n"
        "  _\"Add 200ft 3/4 EMT to the school job\"_\n"
        "  _\"Mark the breakers as ordered on job 12\"_\n"
        "  _\"What's missing on the Smith kitchen?\"_\n\n"
        "Type /help for more."
    )
    if became_admin:
        text += "\n\n👑 You have been set as the first admin. Use /adduser to invite others."

    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_keyboard())


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    text = (
        "*MaCool Bot – Help*\n\n"
        "*Buttons:*\n"
        "📋 Jobs – list & manage jobs\n"
        "🔴 Missing Items – everything still open (needed, ordered, or partial)\n"
        "📝 To Order – only items that have not been ordered yet, grouped by job\n"
        "🟡 Ordered – items that have been ordered but not fully received, grouped by job\n"
        "➕ New Job – create a job\n"
        "🔍 Search – find jobs or materials\n\n"
        "*Natural language examples:*\n"
        "• Add 50 20A breakers to Johnson service upgrade\n"
        "• Mark 12/2 romex as ordered on job 5\n"
        "• Received the conduit for the school job\n"
        "• What's still missing on the warehouse?\n"
        "• Show materials for job 8\n\n"
        "*Inside a job:*\n"
        "• ✏️ button next to a material — edit ordered & received quantities\n"
        "• 🗑 Delete — remove a material from the job\n"
        "• Send a photo or PDF while the job is open to attach it\n\n"
        "*Commands:*\n"
        "/jobs – list active jobs\n"
        "/missing – show missing items\n"
        "/newjob <name> – create job\n"
        "/help – this message\n\n"
        "*Admin commands:*\n"
        "/adduser <telegram_id> – add a user\n"
        "/removeuser <telegram_id> – remove a user\n"
        "/users – list all users\n"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_keyboard())


async def jobs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    await ensure_user(update)
    jobs = db.list_jobs("active")
    if not jobs:
        await update.message.reply_text(
            "No active jobs yet.\nTap *➕ New Job* or type /newjob <name>",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_keyboard()
        )
        return

    buttons = []
    for j in jobs:
        summary = db.get_job_summary(j["id"])
        label = f"{j['name']}  ({summary['missing']} open)"
        buttons.append([InlineKeyboardButton(label, callback_data=f"job:{j['id']}")])

    buttons.append([InlineKeyboardButton("➕ New Job", callback_data="newjob")])
    await update.message.reply_text(
        f"*Active Jobs* ({len(jobs)})",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(buttons)
    )


async def missing_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    await ensure_user(update)
    missing = db.get_missing_materials()
    if not missing:
        await update.message.reply_text(
            "✅ Nothing missing! All tracked materials are received.",
            reply_markup=main_menu_keyboard()
        )
        return

    # Group by job
    by_job: Dict[str, List] = {}
    for m in missing:
        jname = m.get("job_name") or f"Job {m['job_id']}"
        by_job.setdefault(jname, []).append(m)

    text = f"*🔴 Missing / Open Items* ({len(missing)})\n\n"
    for jname, mats in by_job.items():
        text += f"📁 *{jname}*\n"
        for m in mats[:8]:
            text += format_material(m) + "\n"
        if len(mats) > 8:
            text += f"   … and {len(mats)-8} more\n"
        text += "\n"

    if len(text) > 4000:
        text = text[:3900] + "\n\n… (truncated)"

    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_keyboard())


async def to_order_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show only materials that have not been ordered yet, grouped by job."""
    if not await check_access(update):
        return
    await ensure_user(update)
    items = db.get_not_ordered_materials()
    if not items:
        await update.message.reply_text(
            "✅ Nothing left to order! Everything has been ordered or received.",
            reply_markup=main_menu_keyboard()
        )
        return

    # Group by job
    by_job: Dict[str, List] = {}
    for m in items:
        jname = m.get("job_name") or f"Job {m['job_id']}"
        by_job.setdefault(jname, []).append(m)

    text = f"*📝 To Order* ({len(items)} items)\n\n"
    for jname, mats in by_job.items():
        text += f"📁 *{jname}*\n"
        for m in mats:
            qty = m.get("quantity_needed") or 0
            unit = m.get("unit") or "pcs"
            text += f"  • {m['name']} — {qty} {unit}\n"
        text += "\n"

    if len(text) > 4000:
        text = text[:3900] + "\n\n… (truncated)"

    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_keyboard())


async def ordered_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show materials that have been ordered but not fully received, grouped by job."""
    if not await check_access(update):
        return
    await ensure_user(update)
    items = db.get_ordered_materials()
    if not items:
        await update.message.reply_text(
            "✅ No open orders. Everything ordered has been received.",
            reply_markup=main_menu_keyboard()
        )
        return

    # Group by job
    by_job: Dict[str, List] = {}
    for m in items:
        jname = m.get("job_name") or f"Job {m['job_id']}"
        by_job.setdefault(jname, []).append(m)

    text = f"*🟡 Ordered* ({len(items)} items)\n\n"
    for jname, mats in by_job.items():
        text += f"📁 *{jname}*\n"
        for m in mats:
            qty_ord = m.get("quantity_ordered") or 0
            qty_rec = m.get("quantity_received") or 0
            unit = m.get("unit") or "pcs"
            status = m.get("status")
            emoji = "🟠" if status == "partial" else "🟡"
            text += f"  {emoji} {m['name']} — ordered {qty_ord} {unit}"
            if qty_rec:
                text += f" (received {qty_rec})"
            text += "\n"
        text += "\n"

    if len(text) > 4000:
        text = text[:3900] + "\n\n… (truncated)"

    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_keyboard())


async def newjob_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    user = await ensure_user(update)
    args = context.args
    if args:
        name = " ".join(args)
        job_id = db.create_job(name, created_by=user.id)
        await update.message.reply_text(
            f"✅ Created job *{name}* (ID {job_id})\n\nYou can now add materials to it.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_keyboard()
        )
        # Show the new job
        await show_job(update, context, job_id)
    else:
        await update.message.reply_text(
            "What is the name of the new job?\n(e.g. \"Smith Kitchen Remodel\" or \"School Gym Lighting\")",
            reply_markup=main_menu_keyboard()
        )
        return WAITING_JOB_NAME


async def show_job(update: Update, context: ContextTypes.DEFAULT_TYPE, job_id: int):
    job = db.get_job(job_id)
    if not job:
        await update.effective_message.reply_text("Job not found.")
        return

    # Remember current job so photos/docs can be attached
    context.user_data["current_job_id"] = job_id

    mats = db.list_materials(job_id)
    summary = db.get_job_summary(job_id)
    file_counts = db.count_job_files(job_id)

    text = f"📁 *{job['name']}*  (ID {job_id})\n"
    if job.get("description"):
        text += f"_{job['description']}_\n"
    text += f"Status: {job['status']}\n"
    text += f"Materials: {summary['total']} total | 🟢{summary['received']} 🟡{summary['ordered']} 🟠{summary['partial']} 🔴{summary['needed']}\n"
    text += f"Photos/Plans: {file_counts['total']} ({file_counts['photo']} photos, {file_counts['document']} docs)\n\n"

    if mats:
        for m in mats[:12]:
            text += format_material(m) + "\n\n"
        if len(mats) > 12:
            text += f"… and {len(mats)-12} more materials\n"
    else:
        text += "_No materials yet._\n"

    buttons = [
        [
            InlineKeyboardButton("➕ Add Material", callback_data=f"addmat:{job_id}"),
            InlineKeyboardButton("📷 Photos", callback_data=f"photos:{job_id}"),
        ],
        [
            InlineKeyboardButton("🔴 Missing only", callback_data=f"missing:{job_id}"),
            InlineKeyboardButton("🖼 Slideshow", callback_data=f"slideshow:{job_id}:0"),
        ],
        [
            InlineKeyboardButton("📝 Edit Job", callback_data=f"editjob:{job_id}"),
            InlineKeyboardButton("🗂 Archive", callback_data=f"archive:{job_id}"),
        ],
        [InlineKeyboardButton("« Back to Jobs", callback_data="jobs")],
    ]

    # Material quick actions (first few)
    for m in mats[:6]:
        name_short = m['name'][:20]
        buttons.append([
            InlineKeyboardButton(
                f"✏️ {name_short}",
                callback_data=f"editmat:{m['id']}"
            ),
            InlineKeyboardButton(
                f"🗑 Delete",
                callback_data=f"delmat:{m['id']}"
            ),
        ])

    msg = update.effective_message
    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(buttons)
        )
    else:
        await msg.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(buttons))


# ---------- Callback Query Handler ----------

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not await check_access(update):
        return

    data = query.data
    user = await ensure_user(update)

    if data == "jobs":
        jobs = db.list_jobs("active")
        if not jobs:
            await query.edit_message_text("No active jobs.")
            return
        buttons = []
        for j in jobs:
            summary = db.get_job_summary(j["id"])
            label = f"{j['name']}  ({summary['missing']} open)"
            buttons.append([InlineKeyboardButton(label, callback_data=f"job:{j['id']}")])
        buttons.append([InlineKeyboardButton("➕ New Job", callback_data="newjob")])
        await query.edit_message_text(
            f"*Active Jobs* ({len(jobs)})",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    if data == "newjob":
        await query.edit_message_text("Send me the name of the new job:")
        context.user_data["waiting"] = "job_name"
        return

    if data.startswith("job:"):
        job_id = int(data.split(":")[1])
        await show_job(update, context, job_id)
        return

    if data.startswith("addmat:"):
        job_id = int(data.split(":")[1])
        context.user_data["add_to_job"] = job_id
        context.user_data["waiting"] = "material"
        await query.edit_message_text(
            "Send the material in this format:\n\n"
            "`quantity unit name`\n\n"
            "Examples:\n"
            "• 200 ft 12/2 Romex\n"
            "• 30 pcs 20A breakers\n"
            "• 10 4\" square boxes\n"
            "• 500ft 3/4 EMT\n\n"
            "Or just the name if quantity is unknown."
        )
        return

    if data.startswith("missing:"):
        job_id = int(data.split(":")[1])
        missing = db.get_missing_materials(job_id)
        job = db.get_job(job_id)
        if not missing:
            await query.edit_message_text(f"✅ Nothing missing on *{job['name']}*", parse_mode=ParseMode.MARKDOWN)
            return
        text = f"*Missing on {job['name']}*\n\n"
        for m in missing:
            text += format_material(m) + "\n\n"
        buttons = [[InlineKeyboardButton("« Back", callback_data=f"job:{job_id}")]]
        await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data.startswith("order:"):
        mat_id = int(data.split(":")[1])
        ok = db.mark_ordered(mat_id)
        mat = db.get_material(mat_id)
        if ok and mat:
            await query.answer(f"Marked {mat['name']} as ordered")
            await show_job(update, context, mat["job_id"])
        return

    if data.startswith("recv:"):
        mat_id = int(data.split(":")[1])
        ok = db.mark_received(mat_id)
        mat = db.get_material(mat_id)
        if ok and mat:
            await query.answer(f"Marked {mat['name']} as received")
            await show_job(update, context, mat["job_id"])
        return

    if data.startswith("editmat:"):
        mat_id = int(data.split(":")[1])
        mat = db.get_material(mat_id)
        if not mat:
            await query.answer("Material not found")
            return
        context.user_data["edit_mat_id"] = mat_id
        context.user_data["waiting"] = "edit_qty"
        await query.edit_message_text(
            f"Editing *{mat['name']}*\n\n"
            f"Current needed: {mat['quantity_needed']} {mat['unit']}\n"
            f"Ordered: {mat['quantity_ordered']}\n"
            f"Received: {mat['quantity_received']}\n\n"
            "Reply with the new numbers in this format:\n"
            "`ordered received`\n\n"
            "Examples:\n"
            "• `50 0`  (ordered 50, received 0)\n"
            "• `100 75` (ordered 100, received 75)\n"
            "• `0 30`  (nothing ordered, 30 received)\n\n"
            "Or just one number to set both ordered and received to that amount.",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if data.startswith("delmat:"):
        mat_id = int(data.split(":")[1])
        mat = db.get_material(mat_id)
        if not mat:
            await query.answer("Material not found")
            return
        # Confirm delete
        buttons = [
            [
                InlineKeyboardButton("✅ Yes, delete", callback_data=f"confirmdel:{mat_id}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"job:{mat['job_id']}"),
            ]
        ]
        await query.edit_message_text(
            f"Delete *{mat['name']}* from this job?",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    if data.startswith("confirmdel:"):
        mat_id = int(data.split(":")[1])
        mat = db.get_material(mat_id)
        if mat:
            job_id = mat["job_id"]
            db.delete_material(mat_id)
            await query.answer("Material deleted")
            await show_job(update, context, job_id)
        return

    if data.startswith("archive:"):
        job_id = int(data.split(":")[1])
        db.update_job(job_id, status="archived")
        await query.edit_message_text("Job archived.")
        return

    if data.startswith("editjob:"):
        job_id = int(data.split(":")[1])
        context.user_data["edit_job"] = job_id
        context.user_data["waiting"] = "edit_job_name"
        await query.edit_message_text("Send the new name for this job:")
        return

    # ---------- Photos & Slideshow ----------
    if data.startswith("photos:"):
        job_id = int(data.split(":")[1])
        await show_photos_list(update, context, job_id)
        return

    if data.startswith("slideshow:"):
        parts = data.split(":")
        job_id = int(parts[1])
        index = int(parts[2]) if len(parts) > 2 else 0
        await show_slideshow(update, context, job_id, index)
        return


# ---------- Message Handler (text + NL) ----------

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    user = await ensure_user(update)
    text = (update.message.text or "").strip()
    if not text:
        return

    # Handle waiting states
    waiting = context.user_data.get("waiting")
    if waiting == "job_name":
        job_id = db.create_job(text, created_by=user.id)
        context.user_data.pop("waiting", None)
        await update.message.reply_text(
            f"✅ Created *{text}* (ID {job_id})",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_keyboard()
        )
        await show_job(update, context, job_id)
        return

    if waiting == "material":
        job_id = context.user_data.get("add_to_job")
        context.user_data.pop("waiting", None)
        context.user_data.pop("add_to_job", None)
        if not job_id:
            await update.message.reply_text("No job selected. Start over.", reply_markup=main_menu_keyboard())
            return

        # Simple parse: try to extract qty + unit + name
        name, qty, unit = parse_material_line(text)
        mat_id = db.add_material(
            job_id=job_id,
            name=name,
            quantity_needed=qty,
            unit=unit,
            added_by=user.id,
        )
        await update.message.reply_text(
            f"✅ Added *{name}* ({qty} {unit}) to the job.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_keyboard()
        )
        await show_job(update, context, job_id)
        return

    if waiting == "edit_job_name":
        job_id = context.user_data.get("edit_job")
        context.user_data.pop("waiting", None)
        context.user_data.pop("edit_job", None)
        if job_id:
            db.update_job(job_id, name=text)
            await update.message.reply_text(f"✅ Job renamed to *{text}*", parse_mode=ParseMode.MARKDOWN)
            await show_job(update, context, job_id)
        return

    if waiting == "edit_qty":
        mat_id = context.user_data.get("edit_mat_id")
        context.user_data.pop("waiting", None)
        context.user_data.pop("edit_mat_id", None)
        if not mat_id:
            await update.message.reply_text("No material selected.")
            return
        mat = db.get_material(mat_id)
        if not mat:
            await update.message.reply_text("Material not found.")
            return

        parts = text.strip().split()
        try:
            if len(parts) == 1:
                ordered = float(parts[0])
                received = ordered
            elif len(parts) >= 2:
                ordered = float(parts[0])
                received = float(parts[1])
            else:
                raise ValueError
        except ValueError:
            await update.message.reply_text(
                "Could not understand the numbers. Try again with format:\n`50 25`",
                parse_mode=ParseMode.MARKDOWN
            )
            return

        db.update_material(
            mat_id,
            quantity_ordered=ordered,
            quantity_received=received,
            date_ordered=db.utcnow()[:10] if ordered > 0 else None,
            date_received=db.utcnow()[:10] if received > 0 else None,
        )
        await update.message.reply_text(
            f"✅ Updated *{mat['name']}*\nOrdered: {ordered} | Received: {received}",
            parse_mode=ParseMode.MARKDOWN
        )
        await show_job(update, context, mat["job_id"])
        return

    # Button text shortcuts
    lower = text.lower()
    if lower in ("📋 jobs", "jobs", "job list"):
        await jobs_cmd(update, context)
        return
    if lower in ("🔴 missing items", "missing", "missing items", "what's missing"):
        await missing_cmd(update, context)
        return
    if lower in ("📝 to order", "to order", "toorder", "not ordered"):
        await to_order_cmd(update, context)
        return
    if lower in ("🟡 ordered", "ordered", "items ordered"):
        await ordered_cmd(update, context)
        return
    if lower in ("➕ new job", "new job", "newjob"):
        await newjob_cmd(update, context)
        return
    if lower in ("❓ help", "help"):
        await help_cmd(update, context)
        return
    if lower in ("🔍 search", "search"):
        await update.message.reply_text(
            "Type what you want to search for.\n"
            "Examples: a job name, material name like \"romex\", \"breaker\", etc."
        )
        context.user_data["waiting"] = "search"
        return

    if context.user_data.get("waiting") == "search":
        context.user_data.pop("waiting", None)
        # Search jobs and materials
        jobs = db.search_jobs(text)
        mats = db.search_materials(text)
        reply = f"*Search results for* _{text}_\n\n"
        if jobs:
            reply += "*Jobs:*\n"
            for j in jobs[:5]:
                reply += f"• {j['name']} (ID {j['id']})\n"
            reply += "\n"
        if mats:
            reply += "*Materials:*\n"
            for m in mats[:10]:
                reply += format_material(m, show_job=True) + "\n"
        if not jobs and not mats:
            reply += "Nothing found."
        await update.message.reply_text(reply, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_keyboard())
        return

    # ---- Natural Language via LLM ----
    jobs = db.list_jobs("active", limit=20)
    parsed = await parse_with_llm(text, jobs)

    if parsed and parsed.get("action") != "none":
        action = parsed["action"]
        try:
            if action == "create_job":
                name = parsed.get("job_name") or text
                job_id = db.create_job(name, created_by=user.id)
                await update.message.reply_text(f"✅ Created job *{name}* (ID {job_id})", parse_mode=ParseMode.MARKDOWN)
                await show_job(update, context, job_id)
                return

            if action == "add_material":
                job_id = parsed.get("job_id")
                job_name = parsed.get("job_name")
                if not job_id and job_name:
                    # fuzzy find
                    for j in jobs:
                        if job_name.lower() in j["name"].lower() or j["name"].lower() in job_name.lower():
                            job_id = j["id"]
                            break
                if not job_id:
                    await update.message.reply_text(
                        "Which job should I add that to? Reply with the job name or ID."
                    )
                    return
                name = parsed.get("material_name") or "Unknown item"
                qty = parsed.get("quantity") or 0
                unit = parsed.get("unit") or "pcs"
                notes = parsed.get("notes") or ""
                db.add_material(job_id, name, qty, unit, notes, user.id)
                await update.message.reply_text(
                    f"✅ Added *{name}* ({qty} {unit}) to the job.",
                    parse_mode=ParseMode.MARKDOWN
                )
                await show_job(update, context, job_id)
                return

            if action in ("mark_ordered", "mark_received"):
                mat_name = parsed.get("material_name")
                job_id = parsed.get("job_id")
                job_name = parsed.get("job_name")
                # Find material
                candidates = db.search_materials(mat_name or "")
                if job_id:
                    candidates = [c for c in candidates if c["job_id"] == job_id]
                elif job_name:
                    candidates = [c for c in candidates if job_name.lower() in (c.get("job_name") or "").lower()]

                if not candidates:
                    await update.message.reply_text(f"Couldn't find material matching \"{mat_name}\".")
                    return
                # Take best match (first)
                mat = candidates[0]
                if action == "mark_ordered":
                    db.mark_ordered(mat["id"], parsed.get("quantity"))
                    await update.message.reply_text(f"🟡 Marked *{mat['name']}* as ordered.", parse_mode=ParseMode.MARKDOWN)
                else:
                    db.mark_received(mat["id"], parsed.get("quantity"))
                    await update.message.reply_text(f"🟢 Marked *{mat['name']}* as received.", parse_mode=ParseMode.MARKDOWN)
                await show_job(update, context, mat["job_id"])
                return

            if action == "list_missing":
                await missing_cmd(update, context)
                return

            if action == "list_job":
                job_id = parsed.get("job_id")
                job_name = parsed.get("job_name")
                if not job_id and job_name:
                    for j in jobs:
                        if job_name.lower() in j["name"].lower():
                            job_id = j["id"]
                            break
                if job_id:
                    await show_job(update, context, job_id)
                else:
                    await update.message.reply_text("Which job?")
                return

            if action == "query" and parsed.get("response"):
                await update.message.reply_text(parsed["response"], reply_markup=main_menu_keyboard())
                return

        except Exception as e:
            logger.error(f"Error executing parsed action: {e}")
            await update.message.reply_text("Something went wrong processing that. Try using the buttons.")
            return

    # Fallback if no LLM or couldn't parse
    if parsed and parsed.get("response"):
        await update.message.reply_text(parsed["response"], reply_markup=main_menu_keyboard())
    else:
        await update.message.reply_text(
            "I didn't fully understand that.\n\n"
            "Try:\n"
            "• Using the buttons below\n"
            "• \"Add 100ft romex to [job name]\"\n"
            "• \"What's missing on [job]?\"\n"
            "• /help",
            reply_markup=main_menu_keyboard()
        )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle photo uploads and attach them to the current job."""
    if not await check_access(update):
        return
    user = await ensure_user(update)
    job_id = context.user_data.get("current_job_id")
    if not job_id:
        await update.message.reply_text(
            "Please open a job first (use 📋 Jobs), then send photos or plans.\n"
            "They will be saved to that job."
        )
        return

    photo = update.message.photo[-1]  # largest size
    caption = update.message.caption or ""
    file_id = photo.file_id
    file_unique_id = photo.file_unique_id

    db.add_job_file(
        job_id=job_id,
        file_type="photo",
        telegram_file_id=file_id,
        file_unique_id=file_unique_id,
        caption=caption,
        added_by=user.id,
    )
    job = db.get_job(job_id)
    await update.message.reply_text(
        f"📷 Photo saved to *{job['name']}*\n"
        f"{caption if caption else '(no caption)'}",
        parse_mode=ParseMode.MARKDOWN
    )


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle document uploads (plans, PDFs, etc.) and attach to current job."""
    if not await check_access(update):
        return
    user = await ensure_user(update)
    job_id = context.user_data.get("current_job_id")
    if not job_id:
        await update.message.reply_text(
            "Please open a job first (use 📋 Jobs), then send plans or documents.\n"
            "They will be saved to that job."
        )
        return

    doc = update.message.document
    caption = update.message.caption or doc.file_name or ""
    db.add_job_file(
        job_id=job_id,
        file_type="document",
        telegram_file_id=doc.file_id,
        file_unique_id=doc.file_unique_id,
        caption=caption,
        mime_type=doc.mime_type,
        file_size=doc.file_size,
        added_by=user.id,
    )
    job = db.get_job(job_id)
    await update.message.reply_text(
        f"📄 Document saved to *{job['name']}*\n"
        f"{caption}",
        parse_mode=ParseMode.MARKDOWN
    )


async def show_photos_list(update: Update, context: ContextTypes.DEFAULT_TYPE, job_id: int):
    """Show chronological list of photos/plans for a job."""
    job = db.get_job(job_id)
    files = db.list_job_files(job_id)
    if not files:
        text = f"No photos or plans yet for *{job['name']}*.\n\nSend a photo or PDF while this job is open to add one."
        buttons = [[InlineKeyboardButton("« Back to Job", callback_data=f"job:{job_id}")]]
        await update.callback_query.edit_message_text(
            text, parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    text = f"📷 *Photos & Plans — {job['name']}*\n(chronological order)\n\n"
    buttons = []
    for i, f in enumerate(files):
        dt = f["created_at"][:16].replace("T", " ")
        label = f"{'📷' if f['file_type']=='photo' else '📄'} {i+1}. {dt}"
        if f["caption"]:
            label += f" — {f['caption'][:30]}"
        buttons.append([InlineKeyboardButton(label, callback_data=f"slideshow:{job_id}:{i}")])

    buttons.append([InlineKeyboardButton("🖼 Start Slideshow", callback_data=f"slideshow:{job_id}:0")])
    buttons.append([InlineKeyboardButton("« Back to Job", callback_data=f"job:{job_id}")])

    await update.callback_query.edit_message_text(
        text, parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(buttons)
    )


async def show_slideshow(update: Update, context: ContextTypes.DEFAULT_TYPE, job_id: int, index: int):
    """Show one photo/plan at a time with next/prev navigation."""
    files = db.list_job_files(job_id)
    if not files:
        await update.callback_query.answer("No files for this job.")
        return

    index = max(0, min(index, len(files) - 1))
    f = files[index]
    job = db.get_job(job_id)

    caption = f"📁 {job['name']}  ({index+1}/{len(files)})\n"
    caption += f"Added: {f['created_at'][:16].replace('T', ' ')}\n"
    if f["caption"]:
        caption += f"{f['caption']}"

    nav_buttons = []
    if index > 0:
        nav_buttons.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"slideshow:{job_id}:{index-1}"))
    if index < len(files) - 1:
        nav_buttons.append(InlineKeyboardButton("Next ➡️", callback_data=f"slideshow:{job_id}:{index+1}"))

    bottom = [
        InlineKeyboardButton("📋 List", callback_data=f"photos:{job_id}"),
        InlineKeyboardButton("« Job", callback_data=f"job:{job_id}"),
    ]
    keyboard = []
    if nav_buttons:
        keyboard.append(nav_buttons)
    keyboard.append(bottom)

    # Delete previous message if it's a media message, then send new one
    try:
        await update.callback_query.message.delete()
    except Exception:
        pass

    if f["file_type"] == "photo":
        await context.bot.send_photo(
            chat_id=update.effective_chat.id,
            photo=f["telegram_file_id"],
            caption=caption,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN,
        )
    else:
        await context.bot.send_document(
            chat_id=update.effective_chat.id,
            document=f["telegram_file_id"],
            caption=caption,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN,
        )

async def adduser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    user = update.effective_user
    if not db.is_admin(user.id):
        await update.message.reply_text("⛔ Only admins can add users.")
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /adduser <telegram_id>\n\n"
            "Example: /adduser 123456789\n"
            "The person must have already messaged the bot once (or will be added on their first /start)."
        )
        return

    try:
        new_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Please provide a numeric Telegram ID.")
        return

    # Upsert them as a regular user
    db.upsert_user(new_id, role="user")
    await update.message.reply_text(f"✅ User `{new_id}` has been added and can now use the bot.", parse_mode=ParseMode.MARKDOWN)


async def removeuser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    user = update.effective_user
    if not db.is_admin(user.id):
        await update.message.reply_text("⛔ Only admins can remove users.")
        return

    if not context.args:
        await update.message.reply_text("Usage: /removeuser <telegram_id>")
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Please provide a numeric Telegram ID.")
        return

    if target_id == user.id:
        await update.message.reply_text("You can't remove yourself.")
        return

    removed = db.remove_user(target_id)
    if removed:
        await update.message.reply_text(f"✅ User `{target_id}` has been removed.", parse_mode=ParseMode.MARKDOWN)
    else:
        await update.message.reply_text(f"User `{target_id}` was not found.", parse_mode=ParseMode.MARKDOWN)


async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    user = update.effective_user
    if not db.is_admin(user.id):
        await update.message.reply_text("⛔ Only admins can list users.")
        return

    users = db.list_users()
    if not users:
        await update.message.reply_text("No users yet.")
        return

    lines = ["*Users:*\n"]
    for u in users:
        role = "👑 Admin" if u["role"] == "admin" else "👤 User"
        name = u.get("first_name") or u.get("username") or "—"
        lines.append(f"`{u['telegram_id']}` — {name} ({role})")

    text = "\n".join(lines)
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


def parse_material_line(text: str) -> tuple:
    """Very simple parser: '200 ft 12/2 Romex' -> name, qty, unit"""
    text = text.strip()
    # Try patterns like: 200ft name, 200 ft name, 30pcs name, etc.
    match = re.match(r"^([\d.]+)\s*([a-zA-Z\"]+)?\s+(.+)$", text)
    if match:
        qty = float(match.group(1))
        unit = (match.group(2) or "pcs").lower().rstrip("s")  # rough
        if unit in ("ft", "feet", "foot"):
            unit = "ft"
        elif unit in ("pc", "pcs", "piece", "pieces", "ea", "each"):
            unit = "pcs"
        name = match.group(3).strip()
        return name, qty, unit
    # No quantity found
    return text, 0, "pcs"


# ---------- Main ----------

async def post_init(application: Application):
    db.init_db()

    # Optionally seed initial allowed users from environment
    if ALLOWED_USERS:
        for uid in ALLOWED_USERS:
            db.upsert_user(uid, role="user")
        # If ADMIN_IDS given, promote them
        for aid in ADMIN_IDS:
            db.set_user_role(aid, "admin")
        logger.info(f"Seeded {len(ALLOWED_USERS)} users from environment")

    await application.bot.set_my_commands([
        BotCommand("start", "Start / main menu"),
        BotCommand("jobs", "List active jobs"),
        BotCommand("missing", "Show missing materials"),
        BotCommand("newjob", "Create a new job"),
        BotCommand("help", "Help & examples"),
        BotCommand("adduser", "Add a user (admin)"),
        BotCommand("removeuser", "Remove a user (admin)"),
        BotCommand("users", "List users (admin)"),
    ])
    logger.info("MaCool Bot started and database ready.")


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN environment variable is required")

    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("jobs", jobs_cmd))
    app.add_handler(CommandHandler("missing", missing_cmd))
    app.add_handler(CommandHandler("toorder", to_order_cmd))
    app.add_handler(CommandHandler("ordered", ordered_cmd))
    app.add_handler(CommandHandler("newjob", newjob_cmd))
    app.add_handler(CommandHandler("adduser", adduser_cmd))
    app.add_handler(CommandHandler("removeuser", removeuser_cmd))
    app.add_handler(CommandHandler("users", users_cmd))

    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Starting MaCool Bot polling...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

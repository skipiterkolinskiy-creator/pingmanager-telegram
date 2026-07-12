import asyncio
import logging
import os
import sqlite3
from datetime import datetime
from html import escape
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.getenv('BOT_TOKEN','').strip()
ADMIN_ID = int(os.getenv('ADMIN_ID','0'))
STAFF_CHAT_ID = int(os.getenv('STAFF_CHAT_ID','0'))
DATA_DIR = Path(os.getenv('DATA_DIR','.'))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / os.getenv('DB_PATH','pingvin_manager.db')
if not BOT_TOKEN or not ADMIN_ID or not STAFF_CHAT_ID:
    raise RuntimeError('Проверь BOT_TOKEN, ADMIN_ID и STAFF_CHAT_ID в .env')

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(name)s | %(message)s')
router = Router()

CATEGORIES = {
    'message': '💬 Сообщение',
    'rp': '🎭 RP',
    'urgent': '🚨 Срочно',
    'fight': '🥊 Если вы пришли меня пиздить',
    'apd': '👮 APD',
    'appeal': '🙏 Просьба о помиловании',
}

class UserStates(StatesGroup):
    waiting_message = State()

class AdminStates(StatesGroup):
    waiting_reply = State()
    waiting_search = State()
    waiting_unblock = State()

MAIN_MENU = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text=CATEGORIES['message']), KeyboardButton(text=CATEGORIES['rp'])],
    [KeyboardButton(text=CATEGORIES['urgent']), KeyboardButton(text=CATEGORIES['apd'])],
    [KeyboardButton(text=CATEGORIES['fight'])],
], resize_keyboard=True)
BLOCKED_MENU = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=CATEGORIES['appeal'])]], resize_keyboard=True)
CANCEL_MENU = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text='❌ Отмена')]], resize_keyboard=True)


def now(): return datetime.now().strftime('%d.%m.%Y %H:%M:%S')
def is_admin(uid): return uid == ADMIN_ID

def init_db():
    with sqlite3.connect(DB_PATH) as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT, blocked INTEGER DEFAULT 0, blocked_at TEXT, blocked_reason TEXT);
        CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, username TEXT, full_name TEXT, category TEXT NOT NULL, text TEXT, media_type TEXT, media_file_id TEXT, status TEXT DEFAULT 'open', created_at TEXT NOT NULL, closed_at TEXT, closed_by INTEGER);
        CREATE TABLE IF NOT EXISTS ticket_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER, sender_type TEXT, sender_id INTEGER, text TEXT, media_type TEXT, media_file_id TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS appeals(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, full_name TEXT, text TEXT, status TEXT DEFAULT 'open', created_at TEXT, resolved_at TEXT, resolved_by INTEGER);
        ''')
        c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('online','0')")
        c.commit()

def upsert_user(m):
    with sqlite3.connect(DB_PATH) as c:
        c.execute('''INSERT INTO users(user_id,username,full_name) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name''', (m.from_user.id, m.from_user.username or '', m.from_user.full_name))
        c.commit()

def is_blocked(uid):
    with sqlite3.connect(DB_PATH) as c:
        r=c.execute('SELECT blocked FROM users WHERE user_id=?',(uid,)).fetchone()
        return bool(r and r[0])

def set_block(uid, value, reason=''):
    with sqlite3.connect(DB_PATH) as c:
        c.execute('''INSERT INTO users(user_id,blocked,blocked_at,blocked_reason) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET blocked=excluded.blocked, blocked_at=excluded.blocked_at, blocked_reason=excluded.blocked_reason''', (uid,1 if value else 0, now() if value else None, reason if value else None))
        c.commit()

def get_online():
    with sqlite3.connect(DB_PATH) as c:
        r=c.execute("SELECT value FROM settings WHERE key='online'").fetchone()
        return bool(r and r[0]=='1')

def set_online(v):
    with sqlite3.connect(DB_PATH) as c:
        c.execute("UPDATE settings SET value=? WHERE key='online'", ('1' if v else '0',))
        c.commit()

def extract_media(m):
    if m.photo: return 'photo', m.photo[-1].file_id
    if m.video: return 'video', m.video.file_id
    if m.document: return 'document', m.document.file_id
    if m.audio: return 'audio', m.audio.file_id
    if m.voice: return 'voice', m.voice.file_id
    return None, None

async def send_media(bot, chat_id, typ, file_id, caption=''):
    if typ=='photo': await bot.send_photo(chat_id,file_id,caption=caption or None)
    elif typ=='video': await bot.send_video(chat_id,file_id,caption=caption or None)
    elif typ=='document': await bot.send_document(chat_id,file_id,caption=caption or None)
    elif typ=='audio': await bot.send_audio(chat_id,file_id,caption=caption or None)
    elif typ=='voice': await bot.send_voice(chat_id,file_id,caption=caption or None)
    elif caption: await bot.send_message(chat_id,caption)

def ticket_buttons(tid, uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='✉ Ответить',callback_data=f'ticket:reply:{tid}'), InlineKeyboardButton(text='✅ Закрыть',callback_data=f'ticket:close:{tid}')],
        [InlineKeyboardButton(text='🚫 Заблокировать',callback_data=f'ticket:block:{tid}:{uid}')]
    ])

def appeal_buttons(aid, uid):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='✅ Помиловать',callback_data=f'appeal:accept:{aid}:{uid}'),
        InlineKeyboardButton(text='❌ Отказать',callback_data=f'appeal:reject:{aid}:{uid}')
    ]])

def panel_buttons():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='📂 Открытые обращения',callback_data='panel:open')],
        [InlineKeyboardButton(text='🔍 Поиск',callback_data='panel:search'), InlineKeyboardButton(text='🔓 Разблокировать',callback_data='panel:unblock')],
        [InlineKeyboardButton(text='🟢 Я онлайн',callback_data='panel:online'), InlineKeyboardButton(text='⚫ Я офлайн',callback_data='panel:offline')]
    ])

def get_ticket(tid):
    with sqlite3.connect(DB_PATH) as c:
        c.row_factory=sqlite3.Row
        return c.execute('SELECT * FROM tickets WHERE id=?',(tid,)).fetchone()

@router.message(CommandStart())
async def start(m:Message,state:FSMContext):
    await state.clear(); upsert_user(m)
    if is_blocked(m.from_user.id):
        await m.answer('К сожалению, я тебя заблокировал.\n\nНо ты можешь обжаловать это, написав сюда просьбу о помиловании.', reply_markup=BLOCKED_MENU)
    else:
        await m.answer('<b>Pingvin Manager</b>\n\nЗдесь можно написать Пингвину напрямую. Выберите тип обращения:', reply_markup=MAIN_MENU)

@router.message(Command('panel'))
async def panel(m:Message):
    if is_admin(m.from_user.id):
        await m.answer(f'<b>Панель Pingvin Manager</b>\n\nСтатус: {"🟢 Онлайн" if get_online() else "⚫ Офлайн"}', reply_markup=panel_buttons())

@router.message(Command('online'))
async def online(m:Message):
    if is_admin(m.from_user.id): set_online(True); await m.answer('🟢 Pingvin теперь онлайн.')

@router.message(Command('offline'))
async def offline(m:Message):
    if is_admin(m.from_user.id): set_online(False); await m.answer('⚫ Pingvin теперь офлайн.')

@router.message(Command('find'))
async def find_cmd(m:Message):
    if not is_admin(m.from_user.id): return
    q=(m.text or '').partition(' ')[2].strip()
    if not q: return await m.answer('Использование: <code>/find запрос</code>')
    await show_search(m,q)

@router.message(F.text=='❌ Отмена')
async def cancel(m:Message,state:FSMContext):
    await state.clear()
    await m.answer('Действие отменено.', reply_markup=BLOCKED_MENU if is_blocked(m.from_user.id) else MAIN_MENU)

@router.message(F.text.in_(list(CATEGORIES.values())))
async def choose(m:Message,state:FSMContext):
    upsert_user(m)
    category={v:k for k,v in CATEGORIES.items()}[m.text]
    if is_blocked(m.from_user.id) and category!='appeal':
        return await m.answer('Можно отправить только просьбу о помиловании.', reply_markup=BLOCKED_MENU)
    await state.set_state(UserStates.waiting_message); await state.update_data(category=category)
    prompt='Напиши сообщение. Можно прикрепить фото, видео или документ.'
    if category=='appeal': prompt='Напиши просьбу о помиловании и объясни, почему тебя стоит разблокировать.'
    if category=='urgent': prompt='Напиши срочное обращение. Используй этот раздел только если ситуация действительно срочная.'
    await m.answer(prompt, reply_markup=CANCEL_MENU)

@router.message(UserStates.waiting_message)
async def receive(m:Message,state:FSMContext,bot:Bot):
    data=await state.get_data(); category=data.get('category')
    text=(m.text or m.caption or '').strip(); typ,file_id=extract_media(m)
    if not text and not file_id: return await m.answer('Отправь текст или вложение.')
    if category=='appeal':
        if not text: return await m.answer('Для просьбы о помиловании нужен текст.')
        with sqlite3.connect(DB_PATH) as c:
            cur=c.execute('INSERT INTO appeals(user_id,username,full_name,text,created_at) VALUES(?,?,?,?,?)',(m.from_user.id,m.from_user.username or '',m.from_user.full_name,text,now())); aid=cur.lastrowid; c.commit()
        await bot.send_message(STAFF_CHAT_ID, f'━━━━━━━━━━━━━━━━━━━━\n<b>🙏 ПРОСЬБА О ПОМИЛОВАНИИ #{aid}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n<b>От:</b> {escape(m.from_user.full_name)}\n<b>Username:</b> @{escape(m.from_user.username or "не указан")}\n<b>ID:</b> <code>{m.from_user.id}</code>\n\n{escape(text)}', reply_markup=appeal_buttons(aid,m.from_user.id))
        await state.clear(); return await m.answer('🙏 Просьба о помиловании отправлена.', reply_markup=BLOCKED_MENU)
    with sqlite3.connect(DB_PATH) as c:
        cur=c.execute('''INSERT INTO tickets(user_id,username,full_name,category,text,media_type,media_file_id,created_at) VALUES(?,?,?,?,?,?,?,?)''',(m.from_user.id,m.from_user.username or '',m.from_user.full_name,category,text,typ,file_id,now())); tid=cur.lastrowid
        c.execute('''INSERT INTO ticket_messages(ticket_id,sender_type,sender_id,text,media_type,media_file_id,created_at) VALUES(?,"user",?,?,?,?,?)''',(tid,m.from_user.id,text,typ,file_id,now())); c.commit()
    username=f'@{m.from_user.username}' if m.from_user.username else 'не указан'
    card=f'━━━━━━━━━━━━━━━━━━━━\n<b>📨 НОВОЕ ОБРАЩЕНИЕ #{tid}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n<b>Тип:</b> {escape(CATEGORIES[category])}\n<b>Отправитель:</b> {escape(m.from_user.full_name)}\n<b>Username:</b> {escape(username)}\n<b>Telegram ID:</b> <code>{m.from_user.id}</code>\n<b>Время:</b> {now()}\n\n<b>Сообщение:</b>\n{escape(text or "Без текста")}'
    await bot.send_message(STAFF_CHAT_ID, card, reply_markup=ticket_buttons(tid,m.from_user.id))
    if typ and file_id: await send_media(bot,STAFF_CHAT_ID,typ,file_id,f'📎 Вложение к обращению #{tid}')
    await state.clear(); await m.answer(f'✅ Обращение #{tid} отправлено.', reply_markup=MAIN_MENU)
    if category=='fight':
        await asyncio.sleep(1)
        await m.answer('Нууу ээээ... Я не знаю, что там всё ещё написано, но я надеюсь, ты не пришёл меня доксить :(')
    if not get_online(): await m.answer('⚡ Автоответ: Pingvin сейчас офлайн. Он увидит обращение, когда появится.')

@router.callback_query(F.data.startswith('ticket:reply:'))
async def reply_start(cb:CallbackQuery,state:FSMContext):
    if not is_admin(cb.from_user.id): return await cb.answer('Нет доступа.',show_alert=True)
    tid=int(cb.data.split(':')[2]); t=get_ticket(tid)
    if not t or t['status']=='closed': return await cb.answer('Обращение не найдено или закрыто.',show_alert=True)
    await state.set_state(AdminStates.waiting_reply); await state.update_data(ticket_id=tid)
    await cb.message.reply(f'Напиши ответ на обращение #{tid}. Можно отправить текст, фото, видео или документ.'); await cb.answer()

@router.message(AdminStates.waiting_reply)
async def reply_send(m:Message,state:FSMContext,bot:Bot):
    if not is_admin(m.from_user.id): await state.clear(); return
    data=await state.get_data(); tid=int(data['ticket_id']); t=get_ticket(tid)
    if not t: await state.clear(); return await m.answer('Обращение не найдено.')
    text=(m.text or m.caption or '').strip(); typ,file_id=extract_media(m)
    if not text and not file_id: return await m.answer('Отправь текст или вложение.')
    with sqlite3.connect(DB_PATH) as c:
        c.execute('''INSERT INTO ticket_messages(ticket_id,sender_type,sender_id,text,media_type,media_file_id,created_at) VALUES(?,"admin",?,?,?,?,?)''',(tid,m.from_user.id,text,typ,file_id,now())); c.commit()
    caption=f'━━━━━━━━━━━━━━━━━━━━\n<b>📨 ОТВЕТ ОТ PINGVIN</b>\n<b>Обращение:</b> #{tid}\n━━━━━━━━━━━━━━━━━━━━\n\n{escape(text or "Вложение")}'
    if typ and file_id: await send_media(bot,t['user_id'],typ,file_id,caption)
    else: await bot.send_message(t['user_id'],caption)
    await state.clear(); await m.answer(f'✅ Ответ на обращение #{tid} отправлен.')

@router.callback_query(F.data.startswith('ticket:close:'))
async def close(cb:CallbackQuery,bot:Bot):
    if not is_admin(cb.from_user.id): return await cb.answer('Нет доступа.',show_alert=True)
    tid=int(cb.data.split(':')[2]); t=get_ticket(tid)
    if not t: return await cb.answer('Не найдено.',show_alert=True)
    with sqlite3.connect(DB_PATH) as c:
        c.execute('UPDATE tickets SET status="closed",closed_at=?,closed_by=? WHERE id=?',(now(),cb.from_user.id,tid)); c.commit()
    try: await bot.send_message(t['user_id'],f'✅ Обращение #{tid} закрыто. Спасибо за обращение.')
    except Exception: pass
    await cb.message.edit_reply_markup(reply_markup=None); await cb.message.reply(f'✅ Обращение #{tid} закрыто.'); await cb.answer()

@router.callback_query(F.data.startswith('ticket:block:'))
async def block(cb:CallbackQuery,bot:Bot):
    if not is_admin(cb.from_user.id): return await cb.answer('Нет доступа.',show_alert=True)
    _,_,tid,uid=cb.data.split(':'); uid=int(uid); set_block(uid,True,f'Блокировка по обращению #{tid}')
    try: await bot.send_message(uid,'К сожалению, я тебя заблокировал. Но ты можешь обжаловать это, написав сюда просьбу о помиловании.',reply_markup=BLOCKED_MENU)
    except Exception: pass
    await cb.message.reply(f'🚫 Пользователь <code>{uid}</code> заблокирован.'); await cb.answer()

@router.callback_query(F.data.startswith('appeal:'))
async def appeal_action(cb:CallbackQuery,bot:Bot):
    if not is_admin(cb.from_user.id): return await cb.answer('Нет доступа.',show_alert=True)
    _,action,aid,uid=cb.data.split(':'); aid=int(aid); uid=int(uid)
    with sqlite3.connect(DB_PATH) as c:
        c.execute('UPDATE appeals SET status=?,resolved_at=?,resolved_by=? WHERE id=?',('accepted' if action=='accept' else 'rejected',now(),cb.from_user.id,aid)); c.commit()
    if action=='accept':
        set_block(uid,False); await bot.send_message(uid,'✅ Просьба о помиловании принята. Доступ восстановлен.',reply_markup=MAIN_MENU); result='Помилование принято'
    else:
        await bot.send_message(uid,'❌ Просьба о помиловании отклонена.',reply_markup=BLOCKED_MENU); result='В помиловании отказано'
    await cb.message.edit_reply_markup(reply_markup=None); await cb.message.reply(result); await cb.answer()

@router.callback_query(F.data=='panel:open')
async def open_list(cb:CallbackQuery):
    if not is_admin(cb.from_user.id): return await cb.answer('Нет доступа.',show_alert=True)
    with sqlite3.connect(DB_PATH) as c:
        c.row_factory=sqlite3.Row; rows=c.execute('SELECT * FROM tickets WHERE status="open" ORDER BY id DESC LIMIT 20').fetchall()
    if not rows: await cb.message.answer('Открытых обращений нет.')
    else:
        lines=['<b>📂 Открытые обращения</b>']
        for r in rows: lines.append(f'#{r["id"]} | {escape(CATEGORIES.get(r["category"],r["category"]))} | @{escape(r["username"] or "без_username")}\n{escape((r["text"] or "Вложение")[:60])}')
        await cb.message.answer('\n\n'.join(lines))
    await cb.answer()

@router.callback_query(F.data=='panel:search')
async def search_start(cb:CallbackQuery,state:FSMContext):
    if not is_admin(cb.from_user.id): return await cb.answer('Нет доступа.',show_alert=True)
    await state.set_state(AdminStates.waiting_search); await cb.message.answer('Введи номер обращения, username, Telegram ID или текст.'); await cb.answer()

@router.message(AdminStates.waiting_search)
async def search_receive(m:Message,state:FSMContext):
    if is_admin(m.from_user.id): await show_search(m,(m.text or '').strip())
    await state.clear()

async def show_search(m,q):
    q=q.strip().lstrip('@')
    with sqlite3.connect(DB_PATH) as c:
        c.row_factory=sqlite3.Row
        if q.isdigit(): rows=c.execute('SELECT * FROM tickets WHERE id=? OR user_id=? ORDER BY id DESC LIMIT 20',(int(q),int(q))).fetchall()
        else: rows=c.execute('SELECT * FROM tickets WHERE lower(username) LIKE lower(?) OR lower(full_name) LIKE lower(?) OR lower(text) LIKE lower(?) ORDER BY id DESC LIMIT 20',(f'%{q}%',f'%{q}%',f'%{q}%')).fetchall()
    if not rows: return await m.answer('Ничего не найдено.')
    lines=[f'<b>🔍 Результаты: {escape(q)}</b>']
    for r in rows: lines.append(f'#{r["id"]} | {escape(CATEGORIES.get(r["category"],r["category"]))} | @{escape(r["username"] or "без_username")} | {escape(r["status"])}\n{escape((r["text"] or "Вложение")[:80])}')
    await m.answer('\n\n'.join(lines))

@router.callback_query(F.data=='panel:unblock')
async def unblock_start(cb:CallbackQuery,state:FSMContext):
    if not is_admin(cb.from_user.id): return await cb.answer('Нет доступа.',show_alert=True)
    await state.set_state(AdminStates.waiting_unblock); await cb.message.answer('Введи Telegram ID или @username для разблокировки.'); await cb.answer()

@router.message(AdminStates.waiting_unblock)
async def unblock_receive(m:Message,state:FSMContext,bot:Bot):
    if not is_admin(m.from_user.id): await state.clear(); return
    q=(m.text or '').strip().lstrip('@')
    with sqlite3.connect(DB_PATH) as c:
        row=c.execute('SELECT user_id FROM users WHERE user_id=?',(int(q),)).fetchone() if q.isdigit() else c.execute('SELECT user_id FROM users WHERE lower(username)=lower(?)',(q,)).fetchone()
    if not row: await m.answer('Пользователь не найден.')
    else:
        uid=int(row[0]); set_block(uid,False); await m.answer(f'✅ Пользователь <code>{uid}</code> разблокирован.')
        try: await bot.send_message(uid,'✅ Доступ к Pingvin Manager восстановлен.',reply_markup=MAIN_MENU)
        except Exception: pass
    await state.clear()

@router.callback_query(F.data=='panel:online')
async def p_online(cb:CallbackQuery):
    if is_admin(cb.from_user.id): set_online(True); await cb.message.answer('🟢 Pingvin теперь онлайн.'); await cb.answer()

@router.callback_query(F.data=='panel:offline')
async def p_offline(cb:CallbackQuery):
    if is_admin(cb.from_user.id): set_online(False); await cb.message.answer('⚫ Pingvin теперь офлайн.'); await cb.answer()

@router.message()
async def fallback(m:Message):
    upsert_user(m)
    await m.answer('Выбери тип обращения через кнопки меню.', reply_markup=BLOCKED_MENU if is_blocked(m.from_user.id) else MAIN_MENU)

async def main():
    init_db()
    bot=Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp=Dispatcher(storage=MemoryStorage()); dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    try: await bot.send_message(STAFF_CHAT_ID,f'🟢 <b>Pingvin Manager запущен</b>\nВремя: {now()}\nСтатус: {"Онлайн" if get_online() else "Офлайн"}')
    except Exception: logging.exception('Не удалось отправить сообщение о запуске')
    await dp.start_polling(bot)

if __name__=='__main__': asyncio.run(main())

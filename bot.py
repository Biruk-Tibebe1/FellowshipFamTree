import logging
import os
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes, ConversationHandler, CallbackQueryHandler
import sqlite3
from datetime import datetime
import re
import time

# Enable logging
logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)

# States for conversation
NAME, ROLE, NUM_CHILDREN, BATCH_CHILDREN, CONFIRM = range(5)

# Database setup
def init_db():
    db_file = 'fellowship.db'
    max_retries = 10  # Increased retries
    retry_delay = 10  # Longer delay between retries
    
    # Clean up potential lock files if they exist (WAL artifacts)
    for lock_file in [f'{db_file}-wal', f'{db_file}-shm']:
        if os.path.exists(lock_file):
            try:
                os.remove(lock_file)
                logger.info(f"Removed lock file: {lock_file}")
            except Exception as e:
                logger.warning(f"Could not remove {lock_file}: {e}")
    
    for attempt in range(max_retries):
        try:
            conn = sqlite3.connect(db_file, timeout=60.0)  # Longer timeout
            conn.execute("PRAGMA busy_timeout = 60000;")  # 60 seconds busy timeout
            c = conn.cursor()
            c.execute('''CREATE TABLE IF NOT EXISTS seniors
                         (id INTEGER PRIMARY KEY AUTOINCREMENT,
                          telegram_id INTEGER UNIQUE,
                          name TEXT NOT NULL,
                          role TEXT NOT NULL,
                          num_children INTEGER DEFAULT 0,
                          registration_date TEXT)''')
            c.execute('''CREATE TABLE IF NOT EXISTS children
                         (id INTEGER PRIMARY KEY AUTOINCREMENT,
                          senior_id INTEGER,
                          name TEXT NOT NULL,
                          phone TEXT,
                          FOREIGN KEY (senior_id) REFERENCES seniors (id))''')
            
            # Check current journal mode and set WAL if not already
            current_mode = c.execute("PRAGMA journal_mode;").fetchone()[0]
            if current_mode != 'wal':
                c.execute("PRAGMA journal_mode=WAL;")
                new_mode = c.execute("PRAGMA journal_mode;").fetchone()[0]
                logger.info(f"Journal mode changed from {current_mode} to {new_mode}")
            else:
                logger.info("WAL mode already enabled.")
            
            conn.commit()
            logger.info("Database initialized successfully.")
            conn.close()
            return
        except sqlite3.OperationalError as e:
            if "database is locked" in str(e).lower():
                logger.warning(f"Database locked during init (attempt {attempt + 1}/{max_retries}). Retrying in {retry_delay} seconds...")
                if 'conn' in locals():
                    try:
                        conn.close()
                    except:
                        pass
                time.sleep(retry_delay)
                continue
            else:
                logger.error(f"Unexpected DB error during init: {e}")
                if 'conn' in locals():
                    conn.close()
                raise
        except Exception as e:
            logger.error(f"Error during init_db: {e}")
            if 'conn' in locals():
                conn.close()
            raise
        finally:
            if 'conn' in locals():
                try:
                    conn.close()
                except:
                    pass
    
    logger.error("Failed to initialize database after retries. Please ensure no other bot instances are running and try again.")
    raise Exception("Database initialization failed due to persistent lock. Check for running processes using the DB file.")

init_db()

def get_senior_id(telegram_id):
    conn = sqlite3.connect('fellowship.db', timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000;")
    c = conn.cursor()
    c.execute("SELECT id FROM seniors WHERE telegram_id = ?", (telegram_id,))
    result = c.fetchone()
    conn.close()
    if result:
        return result[0]
    else:
        return None

def get_role_display(role):
    if role == 'daddy':
        return 'አባት'
    elif role == 'mommy':
        return 'እናት'
    return role.title()

def pretty_senior_name(name, role):
    """
    Pretties the senior's name by formatting it with the role display.
    Example: "አባት ደብረ ተስፋይ" or "እናት አልሚ"
    """
    role_display = get_role_display(role)
    return f"{role_display} {name}"

def validate_senior_name(name):
    name = name.strip()
    if not name:
        return False, "ስም ባዶ መሆን ይችላልም። ትክክለኛ ስም ያስገቡ።"
    if len(name) < 2 or len(name) > 50:
        return False, f"ስም ርዝመት 2-50 ቁምፊዎች መሆን አለበት። አሁን {len(name)} ነው።"
    if not re.match(r'^[a-zA-Z\u1200-\u137F\s]+$', name):
        return False, "ስም ብቻ ፊደላት እና ቦታ መካከል ቦታዎች መያዝ ይችላል። ቁጥሮች"
    return True, ""

def validate_child_name(name):
    name = name.strip()
    if not name:
        return False, "ስም ባዶ መሆን ይችላልም። ትክክለኛ ስም ያስገቡ።"
    if len(name) < 2 or len(name) > 50:
        return False, f"ስም ርዝመት 2-50 ቁምፊዎች መሆን አለበት። አሁን {len(name)} ነው።"
    if not re.match(r'^[a-zA-Z\u1200-\u137F\s]+$', name):
        return False, "ስም ብቻ ፊደላት እና ቦታ መካከል ቦታዎች መያዝ ይችላል። ቁጥሮች/የልዕለ ምልክቶች አያገለግሉም።"
    return True, ""

def validate_phone(phone):
    """Optional phone validation: digits, +, -, spaces"""
    phone = phone.strip()
    if not phone:
        return True, ""
    if re.match(r'^[\d\s+\-\(\)]+$', phone):
        return True, ""
    return False, "ስልክ ቁጥር ትክክለኛ መሆን አለበት (ቁጥሮች፣ +፣ -)።"

def register_senior(telegram_id, name, role, num_children=0, children=None):
    """
    Standalone function to register a senior student as daddy or mommy.
    Can be called directly for programmatic registration (e.g., bulk or admin).
    Returns the senior_id if successful, None otherwise.
    """
    if children is None:
        children = []
    
    # Validate inputs
    if not name or role not in ['daddy', 'mommy']:
        logger.error(f"Invalid registration: name='{name}', role='{role}'")
        return None
    
    is_valid_name, name_err = validate_senior_name(name)
    if not is_valid_name:
        logger.error(f"Invalid senior name: {name_err}")
        return None
    
    reg_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    conn = sqlite3.connect('fellowship.db', timeout=60.0)
    c = conn.cursor()
    
    # Check if already registered by telegram_id
    c.execute("SELECT id FROM seniors WHERE telegram_id = ?", (telegram_id,))
    if c.fetchone():
        logger.warning(f"Senior already registered: telegram_id={telegram_id}")
        conn.close()
        return None
    
    # Insert senior
    c.execute("INSERT INTO seniors (telegram_id, name, role, num_children, registration_date) VALUES (?, ?, ?, ?, ?)",
              (telegram_id, name, role, num_children, reg_date))
    senior_id = c.lastrowid
    
    # Insert children if provided
    for child in children:
        child_name = child.get('name', '')
        child_phone = child.get('phone', '')
        if child_name:
            is_valid_child_name, child_name_err = validate_child_name(child_name)
            if not is_valid_child_name:
                logger.warning(f"Skipping invalid child name for senior {senior_id}: {child_name_err}")
                continue
            c.execute("INSERT INTO children (senior_id, name, phone) VALUES (?, ?, ?)",
                      (senior_id, child_name, child_phone))
    
    conn.commit()
    conn.close()
    logger.info(f"Senior registered: {pretty_senior_name(name, role)}, ID={senior_id}, telegram_id={telegram_id}")
    return senior_id

async def welcome_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send welcome message with registration button. Does not start conversation."""
    user = update.effective_user
    telegram_id = user.id
    
    # Check if already registered
    senior_id = get_senior_id(telegram_id)
    if senior_id:
        conn = sqlite3.connect('fellowship.db', timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT name, role FROM seniors WHERE id = ?", (senior_id,))
        name, role = c.fetchone()
        conn.close()
        pretty_name = pretty_senior_name(name, role)
        await update.message.reply_text(
            f"እንደገና መገባት አመሰግናለሁ፣ {pretty_name}! ቀድሞ ብሎ እንደ የግዕዝ መመራመሪ ተመዝግቧልን።\n"
            "ቤተሰብህን ለማየት /stats ተጠቀም ወይም ለመጨመር ልጆች /addchild ተጠቀም።"
        )
        return
    
    keyboard = [[KeyboardButton("እዚህ ይመዝገቡ")]]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True)
    await update.message.reply_text(
        f"ሰላም, {user.first_name}! 👋\n\n"
        "ወደዚህ bot 🤖 እንኳን ደና መጣችሁ  እያልን ከዚህ በኋላ ያለውን ጥያቄ በጥንቃቄ እንዲሞሉ ስንል በትህትና  እንጠይቃለን \n"
        "ይህ bot 2017 family  የያዝን ልጆች 2018 ላይ እንደሚመለሱ ጠይቀን እርግጠኛ የሆንባቸውን ልጆች ሙሉ ስም እና ስልክ ቁጥር እንድታስገቡ በጌታ ፍቅር እንጠይቃለን🙏\n\n"
        "ለመጀመር ከታች ያለውን ቁልፍ ይጫኑ።",
        reply_markup=reply_markup
    )

async def begin_registration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Prompt for full name after clicking the registration button."""
    await update.message.reply_text("ሙሉ ስምዎን ያስገቡ (ለምሳሌ: ደብረ ተስፋይ አለሙ)።")
    return NAME

async def register_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = update.message.text.strip()
    is_valid, err = validate_senior_name(name)
    if not is_valid:
        await update.message.reply_text(err + "\n\nእባክዎ ደግሞ ሙሉ ስምዎን ይስጡ።")
        return NAME
    
    context.user_data['name'] = name
    keyboard = [
        [InlineKeyboardButton("አባት 👨‍👧‍👦", callback_data='daddy')],
        [InlineKeyboardButton("እናት 👩‍👧‍👦", callback_data='mommy')]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(
        f"መልካም! በመቀጠል \n"
        "በዚህ አገልግሎት ላይ ሲያገለግሉ የነበሩበት?\n\n"
        "በአባት ወይም በእናት?",
        reply_markup=reply_markup
    )
    return ROLE

async def role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    role = query.data
    role_display = get_role_display(role)
    context.user_data['role'] = role
    context.user_data['role_display'] = role_display
    await query.edit_message_text(
        f"መልካም : የአገልግሎት ዘርፎክ {role_display} 🙌\n\n"
        "ምን ያህል ልጆች በዚህ አመት አልፈው የመጀመሪያ አመት ተማሪ በመሆን ይመለሳሉ?"
    )
    return NUM_CHILDREN

async def num_children(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        num = int(update.message.text.strip())
        if num < 0:
            raise ValueError
        context.user_data['num_children'] = num
        if num == 0:
            await update.message.reply_text(
                "አሁን ልጆች የሉም? ያ ጥሩ ነው—በኋላ /addchild ተጠቀም ለመዘመን! ለማረጋገጥ እንቀጥላለን።"
            )
            await confirm(update, context)
            return CONFIRM
        else:
            await update.message.reply_text(
                f"መልካም በመቀጠል ! የልጆች ዝርዝር ያስገቡ።\n\n"
                "የልጆች ዝርዝር ሲያስገብ በዚህ መልእክት ይስጡ።\n"
                "ስም | ስልክ\n"
                "ስም | ስልክ\n"
                "...\n\n"
                "ማሳሰቢያ: ስሞች እና ስልኮች እንዳይምታቱ በትክክል ያስገቡ ስንል እየጠየቅን እንደ\n"
                "ምሳሌ \n"
                "አበበ መለሰ | 09 12 75 23 94 \n"
                "ኤፍሬም ታፈሰ | 09 86 34 56 67 \n"
                "በዚህ የአፃፃፍ ስልት እዲፅፉ ስንል እንጠይቃለን 🙏🏻😍።\n"
                "(ማሳሰቢያ: ስሞችን ቁጥር ያለት ሳይሆኑ ያስገቡ—ቁጥር አታክሩ።)"
            )
            return BATCH_CHILDREN
    except ValueError:
        await update.message.reply_text("እባክዎ  ቁጥር ብቻ ያስገቡ (0-9)።  እባክዎ ደግሞ ይሞክሩ!")
        return NUM_CHILDREN

async def parse_batch_children(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    num_expected = context.user_data['num_children']
    children_data = []
    errors = []
    
    for idx, line in enumerate(lines, 1):
        parts = [p.strip() for p in line.split('|')]
        if len(parts) >= 1:
            name = parts[0]
            phone = parts[1] if len(parts) > 1 else ''
            
            # Validate name
            is_valid_name, name_err = validate_child_name(name)
            if not is_valid_name:
                errors.append(f"ልጅ {idx}: {name_err}")
                continue
            
            # Validate phone if provided
            is_valid_phone, phone_err = validate_phone(phone)
            if not is_valid_phone:
                errors.append(f"ልጅ {idx} ስልክ: {phone_err}")
                continue
            
            children_data.append({'name': name, 'phone': phone})
        else:
            errors.append(f"ልጅ {idx}: ትክክለኛ ቅርጸት አልተገኘም።")
    
    if errors:
        logger.error(f"Validation errors for user {update.effective_user.id}: {errors}")
        error_msg = "የሚከተሉ ስህተቶች ተገኝተዋል። እባክዎ ይጎብኙ፡\n" + "\n".join(errors) + "\n\nእንደገና ይሞክሩ።"
        await update.message.reply_text(error_msg)
        return BATCH_CHILDREN
    
    if len(children_data) != num_expected:
        await update.message.reply_text(
            f"በትክክለ {num_expected} ልጆች ዝርዝር ይስጡ። አሁን {len(children_data)} ተገኝተዋል። እንደገና ይሞክሩ።"
        )
        return BATCH_CHILDREN
    
    context.user_data['children'] = children_data
    logger.info(f"Parsed {len(children_data)} kids for user {update.effective_user.id}")
    await confirm(update, context)
    return CONFIRM

async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_data = context.user_data
    name = user_data['name']
    role = user_data['role']
    num_children = user_data['num_children']
    
    pretty_name = pretty_senior_name(name, role)
    
    msg = "መመዝገቢያህን ገምግም:\n\n"
    msg += f"{pretty_name}\n"
    msg += f"የልጆች ቁጥር: {num_children}\n"
    
    if num_children > 0:
        msg += "\nልጆች:\n"
        for child in user_data['children']:
            child_name = child['name']
            child_phone = child['phone']
            msg += f"- {child_name} ({child_phone or 'ግንኙነት የለም'})\n"
    
    keyboard = [
        [InlineKeyboardButton("ያረጋግጥ እና መዝግብ ✅", callback_data='confirm')],
        [InlineKeyboardButton("ዝርዝሮችን አርድ ✏️", callback_data='edit')]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(msg, reply_markup=reply_markup)
    return CONFIRM

async def handle_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    
    if query.data == 'edit':
        await query.edit_message_text("መመዝገቢያ ተሰርዟል። እንደገና ለሞከር /start ተጠቀም። አምላክ ይባርክ!")
        return ConversationHandler.END
    
    # Save to DB
    user = update.effective_user
    telegram_id = user.id
    user_data = context.user_data
    name = user_data['name']
    role = user_data['role']
    num_children = user_data['num_children']
    reg_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    conn = sqlite3.connect('fellowship.db', timeout=60.0)
    c = conn.cursor()
    try:
        c.execute("INSERT INTO seniors (telegram_id, name, role, num_children, registration_date) VALUES (?, ?, ?, ?, ?)",
                  (telegram_id, name, role, num_children, reg_date))
        senior_id = c.lastrowid
        
        if num_children > 0:
            for child in user_data['children']:
                child_name = child['name']
                child_phone = child['phone']
                c.execute("INSERT INTO children (senior_id, name, phone) VALUES (?, ?, ?)",
                          (senior_id, child_name, child_phone))
        
        conn.commit()
    except sqlite3.OperationalError as e:
        if "database is locked" in str(e):
            logger.warning("Database locked during registration, retrying...")
            conn.rollback()
            try:
                c.execute("INSERT INTO seniors (telegram_id, name, role, num_children, registration_date) VALUES (?, ?, ?, ?, ?)",
                          (telegram_id, name, role, num_children, reg_date))
                senior_id = c.lastrowid
                
                if num_children > 0:
                    for child in user_data['children']:
                        child_name = child['name']
                        child_phone = child['phone']
                        c.execute("INSERT INTO children (senior_id, name, phone) VALUES (?, ?, ?)",
                                  (senior_id, child_name, child_phone))
                conn.commit()
            except Exception as retry_e:
                logger.error(f"Retry failed: {retry_e}")
                conn.close()
                await query.edit_message_text("የመመዝገቢያ ስህተት ተከስቷል። እባክዎ እንደገና ይሞክሩ።")
                return ConversationHandler.END
        else:
            raise
    finally:
        conn.close()
    
    # Clear user data
    context.user_data.clear()
    
    pretty_name = pretty_senior_name(name, role)
    await query.edit_message_text(
        f"መመዝገቢያ ተጠናቅቋል! 🎉\n\n"
        f"ወደ ቤተሰብ መገባት አመሰግናለሁ፣ {pretty_name}! {num_children} ልጅ (ልጆች) ተመደቡህ።\n"
        "ፍትሕ መሪዎቻችን በቅርቡ በርባቶችን ይገምግማሉ እና ያረጋግጣሉ።\n\n"
        "ቤተሰብህን በማንኛውም ጊዜ ለመፈተሽ /stats ተጠቀም። በረከት! 🙏"
    )
    return ConversationHandler.END

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    telegram_id = user.id
    
    conn = sqlite3.connect('fellowship.db', timeout=30.0)
    c = conn.cursor()
    c.execute("SELECT id, name, role, num_children FROM seniors WHERE telegram_id = ?", (telegram_id,))
    senior = c.fetchone()
    
    if not senior:
        await update.message.reply_text("አሁን አልተመዘገበሩም። ለመመዝገብ /start ይጠቀሙ!")
        conn.close()
        return
    
    senior_id, name, role, num_children = senior
    pretty_name = pretty_senior_name(name, role)
    c.execute("SELECT name, phone FROM children WHERE senior_id = ? ORDER BY id", (senior_id,))
    children = c.fetchall()
    
    msg = "የቤተሰብህ ስታቲስቲክስ:\n\n"
    msg += f"{pretty_name}\n"
    msg += f"ጠቅላላ ልጆች: {num_children}\n\n"
    if children:
        msg += "ልጆችህ:\n"
        for child_name, child_phone in children:
            msg += f"• {child_name} ({child_phone or 'ግንኙነት የለም'})\n"
    else:
        msg += "አሁን ልጆች አልተመዝገቡም።\n"
    
    conn.close()
    await update.message.reply_text(msg)

async def add_child(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    telegram_id = user.id
    
    conn = sqlite3.connect('fellowship.db', timeout=30.0)
    c = conn.cursor()
    c.execute("SELECT id FROM seniors WHERE telegram_id = ?", (telegram_id,))
    senior = c.fetchone()
    
    if not senior:
        await update.message.reply_text("አሁን አልተመዘገበሩም። በመጀመሪያ /start ይጠቀሙ!")
        conn.close()
        return ConversationHandler.END
    
    senior_id = senior[0]
    c.execute("SELECT COUNT(*) FROM children WHERE senior_id = ?", (senior_id,))
    current_count = c.fetchone()[0]
    c.execute("SELECT num_children FROM seniors WHERE id = ?", (senior_id,))
    assigned_count = c.fetchone()[0]
    
    if current_count >= assigned_count:
        await update.message.reply_text("የተመደቡት ልጆች ሁሉን ቀድሞ አከናውናሉ። ለዝማኔ መሪዎችን ያነጋግሩ!")
        conn.close()
        return ConversationHandler.END
    
    spots_left = assigned_count - current_count
    conn.close()
    
    await update.message.reply_text(
        f"አዲስ ልጁ/ልጆች በመጨመር ({spots_left} ቦታዎች ተተው አሉ)።\n\n"
        "ለአዲሱ ልጁ/ልጆች ዝርዝር በአንድ መልእክት ይስጡ። ቅርጸት፡\n"
        "ስም | ስልክ\n"
        "ስም | ስልክ\n"
        "...\n\n"
        "(ትክክለኛ ስሞች ይጠቀሙ—2-50 ፊደላት፣ ፊደላት እና ቦታዎች ብቻ። ስልክ አማራጭ ነው።)"
    )
    context.user_data['adding_child'] = True
    context.user_data['senior_id'] = senior_id
    return BATCH_CHILDREN  # Reuse state

async def handle_add_child_details(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not context.user_data.get('adding_child'):
        return ConversationHandler.END  # Fallback
    
    text = update.message.text.strip()
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    children_data = []
    errors = []
    senior_id = context.user_data['senior_id']
    
    for idx, line in enumerate(lines, 1):
        parts = [p.strip() for p in line.split('|')]
        if len(parts) >= 1:
            name = parts[0]
            phone = parts[1] if len(parts) > 1 else ''
            
            # Validate name
            is_valid_name, name_err = validate_child_name(name)
            if not is_valid_name:
                errors.append(f"ልጅ {idx}: {name_err}")
                continue
            
            # Validate phone if provided
            is_valid_phone, phone_err = validate_phone(phone)
            if not is_valid_phone:
                errors.append(f"ልጅ {idx} ስልክ: {phone_err}")
                continue
            
            children_data.append({'name': name, 'phone': phone})
        else:
            errors.append(f"ልጅ {idx}: ትክክለኛ ቅርጸት አልተገኘም።")
    
    if errors:
        logger.error(f"Add child validation errors for user {update.effective_user.id}: {errors}")
        error_msg = "የሚከተሉ ስህተቶች ተገኝተዋል። እባክዎ ይጎብኙ፡\n" + "\n".join(errors) + "\n\nእንደገና ይሞክሩ።"
        await update.message.reply_text(error_msg)
        return BATCH_CHILDREN
    
    if len(children_data) == 0:
        await update.message.reply_text("ትክክለኛ ዝርዝር አልተገኘም። እንደገና ይሞክሩ።")
        return BATCH_CHILDREN
    
    conn = sqlite3.connect('fellowship.db', timeout=60.0)
    c = conn.cursor()
    try:
        for child in children_data:
            c.execute("INSERT INTO children (senior_id, name, phone) VALUES (?, ?, ?)",
                      (senior_id, child['name'], child['phone']))
        
        # Update senior's count
        c.execute("UPDATE seniors SET num_children = num_children + ? WHERE id = ?", (len(children_data), senior_id))
        conn.commit()
    except sqlite3.OperationalError as e:
        if "database is locked" in str(e):
            logger.warning("Database locked during add child, retrying...")
            conn.rollback()
            try:
                for child in children_data:
                    c.execute("INSERT INTO children (senior_id, name, phone) VALUES (?, ?, ?)",
                              (senior_id, child['name'], child['phone']))
                c.execute("UPDATE seniors SET num_children = num_children + ? WHERE id = ?", (len(children_data), senior_id))
                conn.commit()
            except Exception as retry_e:
                logger.error(f"Retry failed for add child: {retry_e}")
                conn.close()
                await update.message.reply_text("የመጨመር ስህተት ተከስቷል። እባክዎ እንደገና ይሞክሩ።")
                return ConversationHandler.END
        else:
            raise
    finally:
        conn.close()
    
    context.user_data.clear()
    
    await update.message.reply_text(
        f"{len(children_data)} ልጅ(ዎች) በተሳካ ሁኔታ ተጨመረዋል! ቤተሰብ የበለጠ ጠንካራ እየተገነባ ነው። 🌱\n"
        "ዝማኔዎችን ለማየት /stats ይጠቀሙ።"
    )
    return ConversationHandler.END

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("መመዝገቢያ ተሰርዟል። እንደገና ለሞከር /start ተጠቀም። አምላክ ይባርክ!")
    context.user_data.clear()
    return ConversationHandler.END

async def unknown_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle unknown callback queries to prevent 'no handlers' error."""
    query = update.callback_query
    if query:
        await query.answer("ይህ እርምጃ ተገቢ አይደለም። እባክዎ /start ይጠቀሙ።")

def main() -> None:
    TOKEN = os.getenv('BOT_TOKEN', "7945919268:AAHjZubiW_yI6MhZuddOJc0R_9ARsf5-1-Y")  # Use env var for security; fallback to hardcoded
    
    application = Application.builder().token(TOKEN).build()
    
    # Separate handler for welcome
    application.add_handler(CommandHandler('start', welcome_start))
    
    # Main conversation handler for registration
    conv_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex('^እዚህ ይመዝገቡ$'), begin_registration)],
        states={
            NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, register_name)],
            ROLE: [CallbackQueryHandler(role)],
            NUM_CHILDREN: [MessageHandler(filters.TEXT & ~filters.COMMAND, num_children)],
            BATCH_CHILDREN: [MessageHandler(filters.TEXT & ~filters.COMMAND, parse_batch_children)],
            CONFIRM: [CallbackQueryHandler(handle_confirm)],
        },
        fallbacks=[CommandHandler('cancel', cancel)],
    )
    
    application.add_handler(conv_handler)
    
    # Additional commands
    application.add_handler(CommandHandler("stats", stats))
    
    # Handler for add_child flow (now supports batch for multiple)
    add_conv_handler = ConversationHandler(
        entry_points=[CommandHandler('addchild', add_child)],
        states={
            BATCH_CHILDREN: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_add_child_details)],
        },
        fallbacks=[CommandHandler('cancel', cancel)],
    )
    application.add_handler(add_conv_handler)
    
    # Catch-all for unknown callbacks to prevent "no handlers" error
    application.add_handler(CallbackQueryHandler(unknown_callback))
    
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()
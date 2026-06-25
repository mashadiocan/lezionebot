import os
import logging
import subprocess
import shutil
import sqlite3
import threading
import asyncio
import json
from pathlib import Path
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv
from openai import OpenAI
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Bot
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from docx import Document
from flask import Flask, request, abort
import stripe

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
STRIPE_PAYMENT_LINK = os.getenv("STRIPE_PAYMENT_LINK", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
ADMIN_TELEGRAM_ID = os.getenv("ADMIN_TELEGRAM_ID", "")
LANDING_URL = os.getenv("LANDING_URL", "https://example.com")
FLASK_PORT = int(os.getenv("PORT", "8080"))

client = OpenAI(api_key=OPENAI_API_KEY)
stripe.api_key = STRIPE_SECRET_KEY

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

DATA_DIR = Path("data")
AUDIO_DIR = DATA_DIR / "audio"
WORD_DIR = DATA_DIR / "word"
ARCHIVE_DIR = DATA_DIR / "archive" / "word"
DB_PATH = DATA_DIR / "users.db"
AUDIO_DIR.mkdir(parents=True, exist_ok=True)
WORD_DIR.mkdir(parents=True, exist_ok=True)
ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

CHUNK_SECONDS = 600

telegram_app = None
main_loop = None


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_user_id       INTEGER PRIMARY KEY,
                username               TEXT,
                privacy_accepted       INTEGER NOT NULL DEFAULT 0,
                plan                   TEXT NOT NULL DEFAULT 'free',
                paid_until             TEXT,
                created_at             TEXT NOT NULL,
                total_seconds_used     INTEGER NOT NULL DEFAULT 0,
                stripe_subscription_id TEXT
            )
        """)
        # Migrate existing tables that may lack the new column
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "stripe_subscription_id" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN stripe_subscription_id TEXT")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS generated_files (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id        INTEGER,
                username                TEXT,
                original_audio_filename TEXT,
                word_filename           TEXT,
                generated_at            TEXT NOT NULL,
                status                  TEXT NOT NULL,
                error_message           TEXT
            )
        """)
        conn.commit()


def get_or_create_user(user_id: int, username: str | None) -> sqlite3.Row:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """INSERT INTO users
                   (telegram_user_id, username, privacy_accepted, plan,
                    paid_until, created_at, total_seconds_used, stripe_subscription_id)
                   VALUES (?, ?, 0, 'free', NULL, ?, 0, NULL)""",
                (user_id, username or "", now),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?", (user_id,)
            ).fetchone()
        else:
            if username and row["username"] != username:
                conn.execute(
                    "UPDATE users SET username = ? WHERE telegram_user_id = ?",
                    (username, user_id),
                )
                conn.commit()
        return row


def set_privacy_accepted(user_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET privacy_accepted = 1 WHERE telegram_user_id = ?",
            (user_id,),
        )
        conn.commit()


def get_user(user_id: int) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE telegram_user_id = ?", (user_id,)
        ).fetchone()


def set_user_pro(user_id: int, paid_until: datetime, subscription_id: str | None = None):
    with get_conn() as conn:
        conn.execute(
            """UPDATE users
               SET plan = 'pro', paid_until = ?, stripe_subscription_id = ?
               WHERE telegram_user_id = ?""",
            (paid_until.isoformat(), subscription_id, user_id),
        )
        conn.commit()


def set_user_free(user_id: int):
    with get_conn() as conn:
        conn.execute(
            """UPDATE users
               SET plan = 'free', paid_until = NULL, stripe_subscription_id = NULL
               WHERE telegram_user_id = ?""",
            (user_id,),
        )
        conn.commit()


def add_seconds_used(user_id: int, seconds: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET total_seconds_used = total_seconds_used + ? WHERE telegram_user_id = ?",
            (seconds, user_id),
        )
        conn.commit()


def log_generated_file(
    user_id: int,
    username: str | None,
    audio_filename: str,
    word_filename: str | None,
    generated_at: str,
    status: str,
    error_message: str | None = None,
):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO generated_files
               (telegram_user_id, username, original_audio_filename,
                word_filename, generated_at, status, error_message)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user_id, username or "", audio_filename,
             word_filename, generated_at, status, error_message),
        )
        conn.commit()


def archive_word(word_path: Path) -> Path:
    dest = ARCHIVE_DIR / word_path.name
    shutil.copy2(str(word_path), str(dest))
    return dest


def db_privacy_accepted(user_id: int) -> bool:
    row = get_user(user_id)
    return bool(row and row["privacy_accepted"])


def is_admin(user_id: int) -> bool:
    if not ADMIN_TELEGRAM_ID:
        return False
    return str(user_id) == str(ADMIN_TELEGRAM_ID)


def has_active_plan(user_id: int) -> bool:
    if is_admin(user_id):
        return True
    row = get_user(user_id)
    if not row or row["plan"] != "pro":
        return False
    if not row["paid_until"]:
        return False
    paid_until = datetime.fromisoformat(row["paid_until"])
    if paid_until.tzinfo is None:
        paid_until = paid_until.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) < paid_until


# ---------------------------------------------------------------------------
# Shared UI helpers
# ---------------------------------------------------------------------------

PRIVACY_TEXT = """Privacy e condizioni base

Usando il bot dichiari:
- di avere titolo per registrare e caricare l'audio;
- di usare il servizio per finalità personali di studio;
- di non caricare contenuti che non hai diritto di trattare.

Il file audio viene usato solo per generare il documento Word.
L'audio viene salvato temporaneamente durante l'elaborazione.

I file generati possono essere conservati internamente per assistenza, controllo qualità e miglioramento del servizio. Non vengono pubblicati né rivenduti a terzi.

Per continuare premi "Accetto"."""


def subscribe_keyboard(user_id: int) -> InlineKeyboardMarkup:
    stripe_link = (
        f"{STRIPE_PAYMENT_LINK}?client_reference_id={user_id}"
        if STRIPE_PAYMENT_LINK
        else LANDING_URL
    )
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Iscriviti 2€/mese", url=stripe_link)],
        [InlineKeyboardButton("Vedi come funziona", url=LANDING_URL)],
    ])


SUBSCRIBE_TEXT = (
    "Per usare LezioneBot devi attivare il piano Studente.\n\n"
    "Costo: 2€/mese.\n\n"
    "Puoi interrompere il piano in qualsiasi momento scrivendo:\n"
    "STOP MY PLAN\n\n"
    "Dopo lo stop il bot verrà disattivato e per usarlo di nuovo "
    "dovrai iscriverti di nuovo."
)


# ---------------------------------------------------------------------------
# Telegram handlers
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_or_create_user(user.id, user.username)
    keyboard = [[InlineKeyboardButton("Accetto privacy e condizioni", callback_data="accept_privacy")]]
    await update.message.reply_text(
        "Ciao 👋 Sono LezioneBot.\n"
        "Mi mandi l'audio della lezione e io ti restituisco un file Word "
        "con trascrizione, appunti, riassunto, domande e quiz.\n\n"
        + PRIVACY_TEXT,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def privacy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    logging.info(f"[CALLBACK] ricevuto callback_data='{query.data}' da user_id={query.from_user.id}")

    try:
        await query.answer()
    except Exception:
        logging.exception("[CALLBACK] Errore in query.answer()")

    if query.data == "accept_privacy":
        user = query.from_user
        get_or_create_user(user.id, user.username)
        set_privacy_accepted(user.id)
        context.user_data["privacy_accepted"] = True
        logging.info(f"[CALLBACK] Privacy accettata e salvata per user_id={user.id}")

        testo = "Perfetto ✅\n\n" + SUBSCRIBE_TEXT
        kb = subscribe_keyboard(user.id)

        try:
            await query.edit_message_text(testo, reply_markup=kb)
            logging.info(f"[CALLBACK] edit_message_text OK per user_id={user.id}")
        except Exception as e:
            logging.warning(f"[CALLBACK] edit_message_text fallito ({e}), uso send_message come fallback")
            try:
                await query.message.reply_text(testo, reply_markup=kb)
            except Exception:
                logging.exception(f"[CALLBACK] Anche send_message fallito per user_id={user.id}")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Comandi disponibili:\n"
        "/start - avvia il bot\n"
        "/subscribe - attiva il piano Studente\n"
        "/status - vedi il tuo stato\n"
        "/privacy - rivedi privacy e condizioni\n\n"
        "Per interrompere il piano scrivi: STOP MY PLAN"
    )


async def privacy_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(PRIVACY_TEXT)


async def subscribe_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_or_create_user(user.id, user.username)
    await update.message.reply_text(
        SUBSCRIBE_TEXT,
        reply_markup=subscribe_keyboard(user.id),
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    row = get_or_create_user(user.id, user.username)

    admin = is_admin(user.id)
    if admin:
        plan_label = "Admin 👑 (accesso illimitato)"
    elif row["plan"] == "pro":
        plan_label = "Pro ✅"
    else:
        plan_label = "Free"

    if row["paid_until"]:
        try:
            paid_until_dt = datetime.fromisoformat(row["paid_until"])
            scadenza = paid_until_dt.strftime("%d/%m/%Y %H:%M")
        except Exception:
            scadenza = str(row["paid_until"])
    else:
        scadenza = "—"

    minuti = int(row["total_seconds_used"]) // 60

    testo = (
        f"📋 Il tuo stato\n\n"
        f"Telegram ID: {user.id}\n"
        f"Piano attuale: {plan_label}\n"
        f"Scadenza piano: {scadenza}\n"
        f"Minuti elaborati: {minuti}\n"
    )
    if admin:
        testo += "\nSei admin: puoi usare il bot senza limitazioni."
    else:
        testo += "\nPer interrompere il piano scrivi: STOP MY PLAN"

    await update.message.reply_text(testo)


async def handle_stop_plan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Gestisce il comando testuale STOP MY PLAN."""
    user = update.effective_user
    row = get_or_create_user(user.id, user.username)

    sub_id = row["stripe_subscription_id"] if row else None

    if sub_id and STRIPE_SECRET_KEY:
        try:
            stripe.Subscription.cancel(sub_id)
            logging.info(f"Subscription Stripe {sub_id} annullata per utente {user.id}")
        except Exception:
            logging.exception(f"Errore annullamento subscription Stripe {sub_id}")
    elif sub_id and not STRIPE_SECRET_KEY:
        logging.warning(
            f"STRIPE_SECRET_KEY non configurato: subscription {sub_id} NON annullata su Stripe."
        )

    set_user_free(user.id)

    await update.message.reply_text(
        "Piano interrotto ✅ Il bot è stato disattivato.\n"
        "Per usarlo di nuovo scrivi /subscribe e riattiva il piano."
    )


async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user = update.effective_user
    get_or_create_user(user.id, user.username)

    if not db_privacy_accepted(user.id):
        keyboard = [[InlineKeyboardButton("Accetto privacy e condizioni", callback_data="accept_privacy")]]
        await message.reply_text(
            "Prima di mandare audio devi accettare privacy e condizioni.",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    if not has_active_plan(user.id):
        await message.reply_text(
            "Per trasformare le lezioni in Word devi attivare il piano Studente da 2€/mese.",
            reply_markup=subscribe_keyboard(user.id),
        )
        return

    file_obj = None
    original_filename = "audio_lezione"

    if message.voice:
        file_obj = await message.voice.get_file()
        original_filename = f"voice_{message.voice.file_unique_id}.ogg"
    elif message.audio:
        file_obj = await message.audio.get_file()
        original_filename = message.audio.file_name or f"audio_{message.audio.file_unique_id}.mp3"
    elif message.document:
        original_filename = message.document.file_name or "documento_audio"
        file_obj = await message.document.get_file()
    else:
        await message.reply_text("Mandami un audio della lezione oppure scrivi /start.")
        return

    await message.reply_text("Audio ricevuto ✅\nScaricamento in corso...")

    safe_name = safe_filename(original_filename)
    audio_path = AUDIO_DIR / safe_name
    await file_obj.download_to_drive(custom_path=str(audio_path))

    compressed_path = None
    chunk_dir = None
    word_path = None
    start_time = datetime.now()
    generated_at = datetime.now(timezone.utc).isoformat()

    try:
        await message.reply_text("Compressione in corso... ⏳")
        compressed_path = compress_audio(audio_path)

        await message.reply_text("Divisione audio in parti da 10 minuti... ✂️")
        chunks = split_audio(compressed_path)
        chunk_dir = chunks[0].parent if chunks else None

        total_chunks = len(chunks)
        if total_chunks == 0:
            raise ValueError("Nessun chunk generato dalla divisione audio.")

        transcript_parts = []
        for i, chunk_path in enumerate(chunks, start=1):
            await message.reply_text(f"Trascrizione parte {i} di {total_chunks}... 🎙️")
            part_text = transcribe_chunk(chunk_path)
            transcript_parts.append(part_text)

        raw_transcript = "\n\n".join(transcript_parts)

        await message.reply_text(
            f"Trascrizione completata ✅ ({total_chunks} parti unite)\n"
            "Pulizia trascrizione in corso... 🧹"
        )
        clean_transcript = clean_transcript_with_ai(raw_transcript)

        await message.reply_text("Genero appunti, riassunto e quiz...")
        study_material = generate_study_material(clean_transcript)

        await message.reply_text("Creazione Word finale... 📄")

        # File per lo studente: trascrizione pulita + materiale
        word_path = create_word(
            original_filename=safe_name,
            clean_transcript=clean_transcript,
            study_material=study_material,
            raw_transcript=None,
            suffix="",
        )

        # File per l'admin: trascrizione pulita + materiale + grezza per controllo qualità
        word_path_admin = create_word(
            original_filename=safe_name,
            clean_transcript=clean_transcript,
            study_material=study_material,
            raw_transcript=raw_transcript,
            suffix="_admin",
        )

        elapsed_seconds = int((datetime.now() - start_time).total_seconds())
        add_seconds_used(user.id, elapsed_seconds)

        # Invia file allo studente
        await message.reply_document(
            document=word_path.open("rb"),
            filename=word_path.name,
            caption="Ecco il file Word con trascrizione, appunti, riassunto e quiz ✅"
        )

        # Archiviazione locale (copia admin con trascrizione grezza)
        try:
            archive_word(word_path_admin)
        except Exception:
            logging.exception("Errore durante archiviazione Word locale")

        # Log su DB
        log_generated_file(
            user_id=user.id,
            username=user.username,
            audio_filename=safe_name,
            word_filename=word_path.name,
            generated_at=generated_at,
            status="success",
        )

        # Notifica admin con copia completa (pulita + grezza)
        await notify_admin_success(
            user_id=user.id,
            username=user.username,
            generated_at=generated_at,
            audio_filename=safe_name,
            word_path=word_path_admin,
        )

    except Exception as e:
        logging.exception("Errore durante elaborazione audio")
        await message.reply_text(
            "Errore durante l'elaborazione ❌\n\n"
            f"Dettaglio: {str(e)}"
        )

        # Log errore su DB
        log_generated_file(
            user_id=user.id,
            username=user.username,
            audio_filename=safe_name,
            word_filename=None,
            generated_at=generated_at,
            status="error",
            error_message=str(e),
        )

        # Notifica errore all'admin
        await notify_admin_error(
            user_id=user.id,
            username=user.username,
            generated_at=generated_at,
            audio_filename=safe_name,
            error_message=str(e),
        )

    finally:
        cleanup_files(audio_path)
        if compressed_path:
            cleanup_files(compressed_path)
        if chunk_dir:
            cleanup_files(chunk_dir)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_or_create_user(user.id, user.username)
    text = (update.message.text or "").strip()

    if text == "STOP MY PLAN":
        await handle_stop_plan(update, context)
        return

    if not db_privacy_accepted(user.id):
        keyboard = [[InlineKeyboardButton("Accetto privacy e condizioni", callback_data="accept_privacy")]]
        await update.message.reply_text(
            "Prima di usare il bot devi accettare privacy e condizioni.",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    await update.message.reply_text(
        "Mandami un audio della lezione e ti restituisco un file Word.\n"
        "Scrivi /status per vedere il tuo piano attuale."
    )


# ---------------------------------------------------------------------------
# Admin notifications
# ---------------------------------------------------------------------------

async def notify_admin_success(
    user_id: int,
    username: str | None,
    generated_at: str,
    audio_filename: str,
    word_path: Path,
):
    if not ADMIN_TELEGRAM_ID:
        return
    try:
        dt = datetime.fromisoformat(generated_at).strftime("%d/%m/%Y %H:%M")
    except Exception:
        dt = generated_at

    uname = f"@{username}" if username else "—"
    testo = (
        f"📄 Nuovo file generato\n\n"
        f"Utente: {uname} (ID: {user_id})\n"
        f"Data elaborazione: {dt}\n"
        f"Audio ricevuto: {audio_filename}\n"
        f"File generato: {word_path.name}\n"
        f"Stato: ✅ Successo"
    )
    try:
        bot: Bot = telegram_app.bot
        with word_path.open("rb") as f:
            await bot.send_document(
                chat_id=int(ADMIN_TELEGRAM_ID),
                document=f,
                filename=word_path.name,
                caption=testo,
            )
    except Exception:
        logging.exception(f"Impossibile inviare notifica successo all'admin per user {user_id}")


async def notify_admin_error(
    user_id: int,
    username: str | None,
    generated_at: str,
    audio_filename: str,
    error_message: str,
):
    if not ADMIN_TELEGRAM_ID:
        return
    try:
        dt = datetime.fromisoformat(generated_at).strftime("%d/%m/%Y %H:%M")
    except Exception:
        dt = generated_at

    uname = f"@{username}" if username else "—"
    testo = (
        f"❌ Errore elaborazione\n\n"
        f"Utente: {uname} (ID: {user_id})\n"
        f"Data: {dt}\n"
        f"Audio: {audio_filename}\n"
        f"Errore: {error_message}"
    )
    try:
        bot: Bot = telegram_app.bot
        await bot.send_message(chat_id=int(ADMIN_TELEGRAM_ID), text=testo)
    except Exception:
        logging.exception(f"Impossibile inviare notifica errore all'admin per user {user_id}")


# ---------------------------------------------------------------------------
# Audio processing
# ---------------------------------------------------------------------------

def safe_filename(name: str) -> str:
    return name.replace("/", "_").replace("\\", "_").replace(" ", "_")


def compress_audio(input_path: Path) -> Path:
    output_path = input_path.with_suffix(".compressed.mp3")
    cmd = [
        "ffmpeg", "-y",
        "-i", str(input_path),
        "-ac", "1",
        "-ar", "16000",
        "-b:a", "24k",
        str(output_path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return output_path


def split_audio(compressed_path: Path) -> list[Path]:
    chunk_dir = compressed_path.parent / f"chunks_{compressed_path.stem}"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    chunk_pattern = str(chunk_dir / "chunk_%03d.mp3")
    cmd = [
        "ffmpeg", "-y",
        "-i", str(compressed_path),
        "-f", "segment",
        "-segment_time", str(CHUNK_SECONDS),
        "-c", "copy",
        chunk_pattern,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return sorted(chunk_dir.glob("chunk_*.mp3"))


def transcribe_chunk(chunk_path: Path) -> str:
    with chunk_path.open("rb") as f:
        transcript = client.audio.transcriptions.create(
            model="whisper-1",
            file=f,
            language="it",
            response_format="text",
        )
    return transcript


def clean_transcript_with_ai(raw_transcript: str) -> str:
    prompt = f"""Sei un assistente specializzato nella pulizia di trascrizioni audio automatiche in italiano.

Ricevi una trascrizione grezza generata da un riconoscimento vocale automatico.
Il tuo compito è produrre una versione pulita e leggibile della stessa trascrizione.

REGOLE FONDAMENTALI:
- Correggi solo le parole probabilmente sbagliate o incomprensibili.
- Sistema la punteggiatura mancante o errata.
- Elimina ripetizioni inutili e intercalari ridondanti (tipo "ehm", "allora allora allora").
- Rendi il testo più fluente e leggibile, ma senza cambiarne il significato.
- Non aggiungere mai concetti, esempi o informazioni non presenti nella trascrizione originale.
- Non inventare nulla. Non completare frasi ambigue con contenuto di tua invenzione.
- Se una frase è completamente incomprensibile, scrivi [parte poco chiara] al suo posto.
- Mantieni tutti gli argomenti e i concetti presenti nell'originale, nell'ordine in cui compaiono.

Restituisci SOLO il testo pulito, senza spiegazioni, intestazioni o commenti aggiuntivi.

TRASCRIZIONE GREZZA:
{raw_transcript}
"""
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {
                "role": "system",
                "content": (
                    "Sei un assistente che pulisce trascrizioni audio in italiano. "
                    "Correggi senza inventare. Restituisci solo il testo pulito."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.1,
    )
    return response.choices[0].message.content.strip()


def generate_study_material(transcript: str) -> str:
    prompt = f"""Sei un assistente universitario italiano.

Il tuo compito è produrre materiale di studio ESCLUSIVAMENTE basato sulla trascrizione fornita qui sotto.

REGOLA FONDAMENTALE: Non inventare nulla. Non aggiungere informazioni, esempi, definizioni o concetti che non siano esplicitamente presenti nella trascrizione. Se un argomento non è trattato nella trascrizione, non scriverlo.

Se la trascrizione è troppo breve, troppo frammentata o povera di contenuto per produrre materiale utile, scrivi semplicemente:
"Il contenuto della trascrizione non è sufficiente per generare materiale di studio completo."
Non inventare una lezione.

Se invece la trascrizione è sufficientemente ricca, produci:

### APPUNTI ORDINATI
Appunti chiari, divisi per argomenti presenti nella trascrizione, con titoli e punti elenco. Usa solo ciò che è detto nel testo.

### RIASSUNTO BREVE
Riassunto di ciò che è stato effettivamente trattato, da ripassare in 5 minuti.

### CONCETTI CHIAVE
Lista dei concetti più importanti citati nella trascrizione.

### DOMANDE PROBABILI D'ESAME
Domande basate esclusivamente sugli argomenti trattati nella trascrizione.

### QUIZ
10 domande a risposta multipla con 4 opzioni e soluzione corretta, basate solo sul contenuto della trascrizione.

---
TRASCRIZIONE:
{transcript}
"""
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {
                "role": "system",
                "content": (
                    "Sei un assistente universitario italiano. "
                    "Rispondi in italiano, in modo ordinato e utile per uno studente universitario. "
                    "Non inventare mai informazioni non presenti nella trascrizione fornita dall'utente."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
    )
    return response.choices[0].message.content


def add_text_to_doc(doc: Document, text: str):
    for line in text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        if clean.startswith("### "):
            doc.add_heading(clean.replace("### ", ""), level=2)
        elif clean.startswith("- ") or clean.startswith("• "):
            doc.add_paragraph(clean[2:], style="List Bullet")
        elif clean[:3].replace(".", "").isdigit():
            doc.add_paragraph(clean)
        else:
            doc.add_paragraph(clean)


def create_word(
    original_filename: str,
    clean_transcript: str,
    study_material: str,
    raw_transcript: str | None = None,
    suffix: str = "",
) -> Path:
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    filename = f"Lezione_{timestamp}{suffix}.docx"
    output_path = WORD_DIR / filename
    doc = Document()
    doc.add_heading("Appunti lezione", level=1)
    doc.add_paragraph(f"Generato il: {datetime.now().strftime('%d/%m/%Y %H:%M')}")
    doc.add_paragraph(f"File audio ricevuto: {original_filename}")

    doc.add_heading("Trascrizione pulita", level=2)
    add_text_to_doc(doc, clean_transcript)

    doc.add_page_break()
    doc.add_heading("Materiale di studio", level=1)
    add_text_to_doc(doc, study_material)

    if raw_transcript:
        doc.add_page_break()
        doc.add_heading("Trascrizione grezza (debug/admin)", level=2)
        add_text_to_doc(doc, raw_transcript)

    doc.save(output_path)
    return output_path


def cleanup_files(*paths: Path):
    for p in paths:
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Flask webhook server
# ---------------------------------------------------------------------------

flask_app = Flask(__name__)


@flask_app.post("/stripe-webhook")
def stripe_webhook():
    payload = request.get_data(as_text=False)
    sig_header = request.headers.get("Stripe-Signature", "")

    if STRIPE_WEBHOOK_SECRET:
        try:
            event = stripe.Webhook.construct_event(
                payload, sig_header, STRIPE_WEBHOOK_SECRET
            )
        except stripe.error.SignatureVerificationError:
            logging.warning("Firma Stripe non valida.")
            abort(400)
        except Exception:
            logging.exception("Errore costruzione evento Stripe")
            abort(400)
    else:
        logging.warning("STRIPE_WEBHOOK_SECRET non impostato: verifica firma disabilitata (solo test).")
        try:
            event = json.loads(payload)
        except Exception:
            logging.exception("Payload webhook non valido")
            abort(400)

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        client_reference_id = session.get("client_reference_id")

        if not client_reference_id:
            logging.warning("checkout.session.completed senza client_reference_id")
            return "", 200

        try:
            user_id = int(client_reference_id)
        except (ValueError, TypeError):
            logging.warning(f"client_reference_id non valido: {client_reference_id}")
            return "", 200

        subscription_id = session.get("subscription")

        paid_until = datetime.now(timezone.utc) + timedelta(days=30)
        set_user_pro(user_id, paid_until, subscription_id)
        logging.info(
            f"Utente {user_id} promosso a pro fino a {paid_until.isoformat()} "
            f"(subscription: {subscription_id})"
        )

        if telegram_app and main_loop:
            asyncio.run_coroutine_threadsafe(
                _send_pro_notification(user_id),
                main_loop,
            )

    return "", 200


async def _send_pro_notification(user_id: int):
    try:
        bot: Bot = telegram_app.bot
        await bot.send_message(
            chat_id=user_id,
            text="Pagamento ricevuto ✅ Piano Studente attivo. Ora puoi mandarmi l'audio della lezione.",
        )
    except Exception:
        logging.exception(f"Impossibile inviare notifica Telegram a {user_id}")


def start_flask():
    import logging as _log
    _log.getLogger("werkzeug").setLevel(_log.WARNING)
    flask_app.run(host="0.0.0.0", port=FLASK_PORT, debug=False, use_reloader=False)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    global telegram_app, main_loop

    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN mancante nei Secrets.")
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY mancante nei Secrets.")

    init_db()

    flask_thread = threading.Thread(target=start_flask, daemon=True)
    flask_thread.start()
    logging.info(f"Server Flask webhook avviato su porta {FLASK_PORT}")

    telegram_app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    telegram_app.add_handler(CommandHandler("start", start))
    telegram_app.add_handler(CommandHandler("help", help_command))
    telegram_app.add_handler(CommandHandler("privacy", privacy_command))
    telegram_app.add_handler(CommandHandler("subscribe", subscribe_command))
    telegram_app.add_handler(CommandHandler("status", status_command))
    telegram_app.add_handler(CallbackQueryHandler(privacy_callback))
    telegram_app.add_handler(
        MessageHandler(filters.VOICE | filters.AUDIO | filters.Document.ALL, handle_audio)
    )
    telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    main_loop = asyncio.get_event_loop()

    print("Bot avviato...")
    telegram_app.run_polling()


if __name__ == "__main__":
    main()

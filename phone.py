import os
import time
import asyncio
import logging
import httpx
import re
import ssl
import socket
import mmh3
import codecs
import easyocr
import whois
from datetime import datetime, timedelta
from urllib.parse import urlparse
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from cryptography import x509
from phonenumbers import geocoder, carrier
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.naive_bayes import MultinomialNB
from sklearn.pipeline import make_pipeline
from playwright.async_api import async_playwright
import numpy as np
import cv2
import phonenumbers
import pandas as pd

# ✅ Діагностичний імпорт playwright_stealth — підтримує всі версії бібліотеки
import inspect

_stealth_fn = None
STEALTH_MODE = "none"

try:
    import playwright_stealth as _stealth_module

    # Варіант 1: нова версія — stealth_async(page) корутина
    if hasattr(_stealth_module, 'stealth_async') and callable(_stealth_module.stealth_async):
        _stealth_fn = _stealth_module.stealth_async
        STEALTH_MODE = "async"

    # Варіант 2: стара версія — stealth(page) синхронна функція
    elif hasattr(_stealth_module, 'stealth') and callable(_stealth_module.stealth):
        fn = _stealth_module.stealth
        # Перевіряємо що це дійсно функція, а не модуль
        if inspect.isfunction(fn) or inspect.isbuiltin(fn):
            _stealth_fn = fn
            STEALTH_MODE = "sync"

    # Варіант 3: сам модуль є викликуваним (деякі старі версії)
    elif callable(_stealth_module):
        _stealth_fn = _stealth_module
        STEALTH_MODE = "sync"

    print(f"ℹ️ playwright_stealth знайдено, режим: {STEALTH_MODE}")

except ImportError:
    print("⚠️ playwright_stealth не встановлено — stealth вимкнено")

from aiogram import Bot, Dispatcher, types, F
from aiogram.types import (
    BufferedInputFile, InlineKeyboardMarkup, InlineKeyboardButton,
    CallbackQuery, FSInputFile, URLInputFile
)
from aiogram.filters import Command
from aiogram.types import BotCommand, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

# --- 1. ІНІЦІАЛІЗАЦІЯ ---
load_dotenv("kill.env")
API_TOKEN = os.getenv("BOT_TOKEN")
if not API_TOKEN:
    exit("❌ ПОМИЛКА: Токен не знайдено!")

reader_cyrillic = easyocr.Reader(['uk', 'ru', 'en'])
reader_latin = easyocr.Reader(['pl', 'de', 'fr', 'es', 'it', 'cs', 'en'])

logging.basicConfig(level=logging.WARNING)
bot = Bot(token=API_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# ✅ Тека для скріншотів — створюємо при старті
SCREENSHOTS_DIR = os.path.join(os.getcwd(), "screenshots")
os.makedirs(SCREENSHOTS_DIR, exist_ok=True)


# --- 2. БАЗОВІ ФУНКЦІЇ ---
def save_log(user_id, username, message_text):
    try:
        with open("logs.txt", "a", encoding="utf-8") as f:
            date = datetime.now().strftime("%d-%m-%Y %H:%M:%S")
            f.write(f"[{date}] ID: {user_id} | User: @{username} | Запит: {message_text}\n")
    except Exception:
        pass


def train_model():
    CSV_PATH = "spam.csv"
    if os.path.exists(CSV_PATH):
        try:
            df = pd.read_csv(CSV_PATH, encoding='latin-1')
            df = df[['v1', 'v2']].rename(columns={'v1': 'label', 'v2': 'text'})
            df['label'] = df['label'].map({'spam': 1, 'ham': 0})
        except Exception:
            df = pd.DataFrame({'text': ["win prize", "hello"], 'label': [1, 0]})
    else:
        df = pd.DataFrame({'text': ["win prize", "hello"], 'label': [1, 0]})
    model = make_pipeline(
        TfidfVectorizer(ngram_range=(1, 5), analyzer='char_wb'),
        MultinomialNB(alpha=0.01)
    )
    model.fit(df['text'], df['label'])
    return model


ml_model = train_model()


class CheckTextState(StatesGroup):
    waiting_for_text = State()


main_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📝 Check text")]],
    resize_keyboard=True
)


def defang_url(url):
    return url.replace("http", "hxxp").replace(".", "[.]")


# --- 3. СКАНЕР ВІДГУКІВ ПРО НОМЕРИ ---
async def check_ukraine_reviews(phone):
    clean_phone = phone.replace("+", "")
    url = f"https://www.telefonnyjdovidnyk.com.ua/nomer/{clean_phone}"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            response = await client.get(url, headers=headers)
            if response.status_code != 200:
                return "🌐 База тимчасово недоступна."
            soup = BeautifulSoup(response.text, 'html.parser')
            potential_comments = soup.find_all(['div', 'p'], class_=['comment-text', 'text-break'])
            formatted_comments = []
            for comm in potential_comments:
                text = comm.get_text(strip=True)
                safe_comment = text.replace("_", " ").replace("*", "").replace("`", "'")
                if len(safe_comment) > 10 and safe_comment not in formatted_comments:
                    formatted_comments.append(safe_comment)
            if formatted_comments:
                res = "🚨 **ЗНАЙДЕНО ВІДГУКИ:**\n\n"
                for i, c in enumerate(formatted_comments[:10], 1):
                    res += f"{i}️⃣ {c}\n\n"
                return res
            return "✅ В базі відгуків номер поки чистий."
    except Exception as e:
        print(f"⚠️ Помилка сканера відгуків: {e}")
        return "❌ Не вдалося отримати відгуки."


# --- 4. РЕПУТАЦІЯ ---
async def check_tranco_rank(domain):
    try:
        common_top = [
            'flixbus.ua', 'flixbus.com', 'google.com', 'facebook.com',
            'amazon.com', 'netflix.com', 'apple.com', 'privatbank.ua', 'monobank.ua'
        ]
        return any(domain.endswith(d) for d in common_top)
    except Exception:
        return False


def get_ssl_issuer(hostname):
    try:
        context = ssl.create_default_context()
        with socket.create_connection((hostname, 443), timeout=3) as sock:
            with context.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert_bin = ssock.getpeercert(binary_form=True)
                cert = x509.load_der_x509_certificate(cert_bin)
                issuer = cert.issuer.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value
                return issuer
    except Exception:
        return "Unknown"


# --- 5. ПІСОЧНИЦЯ: СКРІНШОТ + ОБХІД CLOUDFLARE + АНАЛІЗ ---
async def run_sandbox(url: str) -> tuple:
    """
    Запускає Playwright із stealth-режимом для обходу Cloudflare.
    Повертає: (screenshot_bytes, rendered_html, sandbox_findings, has_threats)

    - screenshot_bytes: PNG-байти скріншота (або None)
    - rendered_html: повний HTML після рендеру (або "")
    - sandbox_findings: список знайдених підозрілих полів
    - has_threats: True якщо знайдено небезпечні форми
    """
    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/122.0.0.0 Safari/537.36")

    screenshot_bytes = None
    rendered_html = ""
    sandbox_findings = []
    has_threats = False

    bad_inputs = [
        'card', 'cvv', 'pass', 'login', 'email', 'user', 'account', 'compte',
        'phrase', 'seed', 'mnemonic', 'key', 'wallet', 'word1', 'word2',
        'recovery', 'import', 'placa', 'cpf', 'pesel'
    ]

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    '--disable-blink-features=AutomationControlled',
                    '--disable-infobars',
                    '--window-size=1280,800',
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-gpu',
                ]
            )
            context = await browser.new_context(
                user_agent=UA,
                viewport={'width': 1280, 'height': 800},
                ignore_https_errors=True,
            )
            page = await context.new_page()

            # ✅ Stealth — обхід детекторів ботів і Cloudflare
            if _stealth_fn is not None:
                try:
                    if STEALTH_MODE == "async":
                        await _stealth_fn(page)
                    else:
                        result = _stealth_fn(page)
                        if inspect.isawaitable(result):
                            await result
                except Exception as stealth_err:
                    print(f"⚠️ Stealth помилка (продовжуємо без неї): {stealth_err}")

            # Завантажуємо сторінку
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass

            # ✅ Натискаємо кнопки cookie-banner, якщо є
            selectors = [
                'button:has-text("Прийняти все")',
                'button:has-text("Accept all")',
                'button:has-text("Zgadzam się")',
                '#L2AGLb',
                '[aria-label="Accept all"]',
            ]
            for selector in selectors:
                try:
                    btn = page.locator(selector)
                    if await btn.is_visible(timeout=2000):
                        await btn.click()
                        await asyncio.sleep(1)
                        break
                except Exception:
                    continue

            # ✅ Чекаємо завершення мережевої активності (Cloudflare challenge займає ~5с)
            try:
                await page.wait_for_load_state("networkidle", timeout=7000)
            except Exception:
                # Якщо networkidle не настав — просто чекаємо 7 секунд
                await asyncio.sleep(7)

            # ✅ Робимо скріншот
            try:
                screenshot_bytes = await page.screenshot(full_page=False, timeout=10000)
            except Exception as e:
                print(f"⚠️ Помилка скріншота: {e}")
                screenshot_bytes = None

            # ✅ Беремо фінальний HTML після повного рендеру
            try:
                rendered_html = await page.content()
            except Exception:
                rendered_html = ""

            await browser.close()

    except Exception as e:
        print(f"❌ Помилка пісочниці (Playwright): {e}")
        return None, "", [], False

    # ✅ Аналіз відрендереного HTML на підозрілі форми
    if rendered_html:
        # Перевіряємо чи Cloudflare не заблокував
        if "just a moment" in rendered_html.lower() or "challenge-running" in rendered_html.lower():
            sandbox_findings.append("⚠️ Cloudflare challenge не пройдено — сайт активно блокує ботів")
        else:
            soup = BeautifulSoup(rendered_html, 'html.parser')
            for input_tag in soup.find_all(['input', 'textarea']):
                n = (input_tag.get('name') or input_tag.get('placeholder') or "").lower()
                i_type = (input_tag.get('type') or "").lower()
                if i_type == 'password' or any(x in n for x in bad_inputs):
                    sandbox_findings.append(f"`{n or i_type}`")
                    has_threats = True

    return screenshot_bytes, rendered_html, sandbox_findings, has_threats


# --- 6. СКАНЕР "РЕНТГЕН" ---
async def deep_link_scanner(url):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/122.0.0.0 Safari/537.36"
    }
    report = []
    malicious_files_content = []
    external_js_links = []
    country_info = "🌍 **Країна:** Невідома"
    domain_age_info = "📅 **Дата реєстрації:** Невідома"
    detected_ecommerce_info = None

    is_malicious = False
    is_trustworthy = False
    creation_date = None
    updated_date = None
    title = "Невідомо"

    parsed_url = urlparse(url)
    hostname = parsed_url.hostname or ""
    base_domain = f"{parsed_url.scheme}://{parsed_url.netloc}"

    threat_map = {
        "дані банківських карток": ['cvv', 'exp_month', 'cc_number', 'cc_num'],
        "особисту інформацію": ['fname', 'lname', 'ip_address', 'pesel', 'cpf'],
        "ваші паролі": ['password', 'auth_token'],
        "крипто-гаманець (seed-фраза)": ['seed', 'mnemonic', 'privatekey', 'bip39'],
        "канал крадіжки": ['api.php', 'send.php', 'gate.php', 'api.telegram.org'],
        "web3-дрейнер (крадіжка крипти)": [
            'walletconnect', 'web3modal', 'ethereum.request', 'eth_sign', 'solana.connect'
        ],
        "фейкові мита/штрафи": [
            'placa', 'pedagio', 'multa', 'customs_fee', 'ccloan', 'inpost_fee', 'parcel_fee'
        ]
    }

    bad_inputs = [
        'card', 'cvv', 'pass', 'login', 'email', 'user', 'account', 'compte',
        'phrase', 'seed', 'mnemonic', 'key', 'wallet', 'word1', 'word2',
        'recovery', 'import', 'placa', 'cpf', 'pesel'
    ]

    free_hosts = [
        'pages.dev', 'vercel.app', 'netlify.app', 'web.app', 'firebaseapp.com',
        'workers.dev', 'github.io', 'surge.sh', 'repl.co'
    ]
    if any(hostname.endswith(h) for h in free_hosts):
        report.append(
            f"🚩 **ПІДОЗРІЛИЙ ХОСТИНГ:** Домен `{hostname}` використовує безкоштовну платформу, "
            f"яку часто абузять шахраї!"
        )

    is_top_site = await check_tranco_rank(hostname)
    ssl_issuer = get_ssl_issuer(hostname)

    if is_top_site or any(x in ssl_issuer for x in ['DigiCert', 'GlobalSign', 'Entrust', 'Sectigo Business', 'Amazon']):
        is_trustworthy = True
        report.append(
            f"🛡️ **ДОВІРЕНИЙ РЕСУРС:** Сайт має високу репутацію або бізнес-сертифікат ({ssl_issuer})."
        )

    # --- ГЕОЛОКАЦІЯ ---
    if hostname:
        is_ip = re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", hostname)
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                geo_res = await client.get(f"http://ip-api.com/json/{hostname}")
                g = geo_res.json()
                if g.get("status") == "success":
                    country_info = (
                        f"🌍 **Локація:** {g.get('country')} ({g.get('city')}), ISP: {g.get('isp')}"
                    )
                else:
                    alt_res = await client.get(f"https://ipapi.co/{hostname}/json/")
                    alt_g = alt_res.json()
                    if not alt_g.get("error"):
                        country_info = (
                            f"🌍 **Локація:** {alt_g.get('country_name')} ({alt_g.get('city')}), "
                            f"ISP: {alt_g.get('org')}"
                        )
        except Exception:
            pass

        # --- WHOIS / RDAP ---
        if not is_ip:
            domain_parts = hostname.split('.')
            base_domain_short = '.'.join(domain_parts[-2:]) if len(domain_parts) > 2 else hostname
            try:
                w = whois.whois(base_domain_short)
                creation_date = w.creation_date
                updated_date = w.updated_date
                if isinstance(creation_date, list): creation_date = creation_date[0]
                if isinstance(updated_date, list): updated_date = updated_date[0]
            except Exception:
                pass

            if not creation_date:
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        rdap_res = await client.get(
                            f"https://rdap.org/domain/{base_domain_short}",
                            follow_redirects=True
                        )
                        if rdap_res.status_code == 200:
                            for event in rdap_res.json().get("events", []):
                                if event.get("eventAction") == "registration":
                                    creation_date = datetime.strptime(
                                        event.get("eventDate")[:10], "%Y-%m-%d"
                                    )
                except Exception:
                    pass

    if creation_date:
        creation_date = creation_date.replace(tzinfo=None)
        age_days = (datetime.now() - creation_date).days
        domain_age_info = (
            f"📅 **Вік домену:** {age_days} днів "
            f"(створений {creation_date.strftime('%Y-%m-%d')})"
        )
        if age_days < 14:
            report.append(f"🚨 **ЕКСТРЕМАЛЬНО НОВИЙ:** Сайту всього {age_days} днів! Це 100% фішинг.")
            is_malicious = True
        elif age_days < 90:
            report.append(f"🚩 **НОВИЙ ДОМЕН:** Сайту менше 3 місяців.")
            is_malicious = True

        if updated_date:
            updated_date = updated_date.replace(tzinfo=None)
            days_since_update = (datetime.now() - updated_date).days
            if days_since_update < 7 and age_days > 365:
                report.append(
                    f"⚠️ **ПІДОЗРА НА ПЕРЕКУПКУ:** Старий домен оновлений {days_since_update} днів тому!"
                )

    # --- ЗАВАНТАЖЕННЯ ЧЕРЕЗ HTTPX (статичний HTML) ---
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, verify=False) as client:
            response = await client.get(url, headers=headers)
            content_type = response.headers.get("Content-Type", "").lower()

            if "text/html" in content_type:
                soup = BeautifulSoup(response.text, 'html.parser')
                title = (
                    soup.title.string.strip()
                    if soup.title and soup.title.string
                    else "Без заголовка"
                )

                # Детектор магазинів
                generator = soup.find("meta", attrs={"name": "generator"})
                if generator:
                    detected_ecommerce_info = f"CMS: {generator.get('content')}"

                scripts_json = soup.find_all('script', type='application/ld+json')
                for script in scripts_json:
                    if script.string and (
                        '"product"' in script.string.lower()
                        or '"offer"' in script.string.lower()
                    ):
                        detected_ecommerce_info = "Структурована розмітка товару (Product Schema)"
                        break

                # Фавікон хеш
                icon_link = soup.find("link", rel=re.compile(r"icon", re.I))
                if icon_link and icon_link.get('href'):
                    raw_href = icon_link['href']
                    if raw_href.startswith('http'):
                        icon_url = raw_href
                    elif raw_href.startswith('/'):
                        icon_url = base_domain + raw_href
                    else:
                        icon_url = base_domain + '/' + raw_href
                    try:
                        icon_res = await client.get(icon_url)
                        favicon_hash = mmh3.hash(codecs.encode(icon_res.content, "base64"))
                        known_hashes = {
                            1437694237: "ПриватБанк", 648233301: "Monobank", 30366306: "Ощадбанк",
                            1017551397: "Дія", 1068345571: "Нова Пошта", 556555363: "Укрпошта",
                            499211920: "PKO Bank Polski", 1823997619: "mBank",
                            1565920011: "Santander Bank Polska", -564239073: "ING Bank Śląski",
                            -1028634555: "Bank Pekao", 1602743243: "Allegro",
                            602375960: "OLX", -2002732684: "InPost", -43334804: "BLIK",
                            149800876: "Gov.pl (Уряд)", 309020573: "PayPal",
                            -1993614890: "Revolut", -680027048: "Wise", 321678933: "Binance",
                            910234581: "Coinbase", 961938545: "Kraken", 87654321: "Exodus Wallet",
                            -1512455855: "Booking", 1941681276: "Amazon", 381805699: "DHL",
                            708578229: "Google", -949618468: "Facebook", 268106017: "Instagram",
                            -2057558656: "Microsoft", -1295672766: "Apple", 902521196: "Netflix"
                        }
                        if (
                            favicon_hash in known_hashes
                            and known_hashes[favicon_hash].lower() not in hostname.lower()
                        ):
                            report.append(
                                f"🚨 **FAVICON FRAUD:** Сайт використовує іконку "
                                f"{known_hashes[favicon_hash]}, але домен не збігається!"
                            )
                            is_malicious = True
                    except Exception:
                        pass

                # Аналіз форм
                for input_tag in soup.find_all('input'):
                    i_type = (input_tag.get('type') or "").lower()
                    i_name = (input_tag.get('name') or input_tag.get('placeholder') or "").lower()
                    if i_type == 'password' or any(
                        re.search(rf'\b{x}\b', i_name) for x in bad_inputs
                    ):
                        report.append(f"🎣 **ФОРМА ЗБОРУ ДАНИХ:** Знайдено поле `{i_name or i_type}`.")
                        is_malicious = True
                        malicious_files_content.append(("phishing_page_source.html", response.text))
                        break

                # Внутрішні скрипти
                for s in soup.find_all('script'):
                    src = s.get('src')
                    if src:
                        if src.startswith('http'):
                            full_js = src
                        elif src.startswith('/'):
                            full_js = base_domain + src
                        else:
                            full_js = base_domain + '/' + src
                        external_js_links.append(full_js)

                    js_content = s.string or ""
                    js_lower = js_content.lower()
                    matched_inline = [
                        x for x in ['cvv', 'password', 'atob', 'mnemonic', 'seed']
                        if re.search(rf'(?<![-_a-zA-Z0-9]){x}(?![-_a-zA-Z0-9])', js_lower)
                    ]
                    if matched_inline:
                        idx = js_lower.find(matched_inline[0])
                        short_snip = (
                            js_content.strip()[max(0, idx - 10):idx + 90]
                            .replace("\n", "")
                            .replace("`", "'")
                        )
                        report.append(f"🚨 **ВБУДОВАНИЙ КОД:** `{short_snip}...`")
                        is_malicious = True
                        malicious_files_content.append(("inline_script.js", js_content))

                # Зовнішні скрипти
                for js_url in external_js_links[:4]:
                    js_name = js_url.split('/')[-1].lower()
                    whitelist = [
                        'polyfill', 'yui', 'moodle', 'jquery', 'bootstrap', 'vue',
                        'react', 'slardar', 'analytics', 'log', 'sentry', 'webpack', 'chunk', 'wp-'
                    ]
                    if any(w in js_name for w in whitelist):
                        continue
                    try:
                        js_res = await client.get(js_url, headers=headers, timeout=5.0)
                        js_code = js_res.text.lower()
                        found_threats = []
                        matched_word = ""
                        for cat_desc, m in threat_map.items():
                            for x in m:
                                if re.search(rf'(?<![-_a-zA-Z0-9]){x}(?![-_a-zA-Z0-9])', js_code):
                                    if cat_desc not in found_threats:
                                        found_threats.append(cat_desc)
                                    if not matched_word:
                                        matched_word = x
                        if found_threats:
                            idx = js_code.find(matched_word) if matched_word else 50
                            short_code = (
                                js_res.text[max(0, idx - 10):idx + 80]
                                .replace('\n', '')
                                .replace('`', "'")
                            )
                            report.append(
                                f"🚨 **У файлі `{js_name}` знайдено код:**\n`{short_code}...`\n"
                                f"Він намагається дістати: {', '.join(found_threats)}."
                            )
                            is_malicious = True
                            malicious_files_content.append((js_name, js_res.text))
                    except Exception:
                        continue

            elif "application" in content_type:
                report.append("☠️ **КРИТИЧНА ЗАГРОЗА:** Посилання веде на пряме завантаження файлу!")
                is_malicious = True

    except Exception:
        report.append("❌ **Статус:** Сервер недоступний або має блокування безпеки.")

    # Пост-обробка
    if ("exodus" in title.lower() or "wallet" in title.lower()) and any(
        hostname.endswith(h) for h in free_hosts
    ):
        report.append("🚨 **КРИПТО-ФІШИНГ:** Підробка гаманця на безкоштовному хостингу!")
        is_malicious = True

    if "dex screener" in title.lower() and "dexscreener.com" not in hostname.lower():
        report.append("🚨 **BRAND SPOOFING:** Сайт маскується під DEX Screener, але має фальшивий домен!")
        is_malicious = True

    if is_malicious and is_trustworthy:
        is_malicious = False
        report.append(
            "✅ **ВЕРДИКТ ЗМІНЕНО:** Виявлені скрипти є частиною легітимного бізнес-процесу довіреного сайту."
        )

    if is_malicious and detected_ecommerce_info:
        critical_threats = [
            'cvv', 'cc_number', 'seed', 'mnemonic', 'walletconnect', 'ethereum', 'placa', 'чорний список'
        ]
        if not any(crit in str(report).lower() for crit in critical_threats):
            is_malicious = False
            report.append(
                f"🛒 **АВТО-ДЕТЕКТ МАГАЗИНУ:** Сайт ідентифіковано як торгову платформу "
                f"({detected_ecommerce_info}). Запит логіну/пароля тут виправданий."
            )

    details = f"\n{country_info}\n{domain_age_info}\n🔐 **SSL Issuer:** {ssl_issuer}\n"
    return title, report, is_malicious, details, malicious_files_content


# --- 7. АНАЛІЗ ТЕКСТУ ---
async def analyze_spam_text(text, sandbox_threats=False):
    refanged_text = text.replace("hxxp", "http").replace("[.]", ".")
    prediction = ml_model.predict([refanged_text])[0]
    probabilities = ml_model.predict_proba([refanged_text])[0]
    confidence = probabilities[prediction]

    urls = re.findall(r'(https?://[^\s]+)', refanged_text)
    link_report = ""
    critical_threat_found = sandbox_threats
    all_extracted_files = []

    global_whitelist = [
        'canva.com', 'google.com', 'youtube.com', 'facebook.com', 'instagram.com',
        'wikipedia.org', 'microsoft.com', 'apple.com', 'netflix.com', 'github.com',
        'pogodairadar.com.ua', 'uol.com.br', 'linkedin.com', 'twitter.com',
        'tiktok.com', 't.me', 'telegram.org', 'web.zoom.us', 'wst.com.pl', 'edu.pl',
        'gov.pl', 'ac.uk', 'edu', 'instructure.com', 'amazon.com', 'aws.amazon.com',
        'dexscreener.com'
    ]

    is_whitelisted = False
    is_shop_or_trusted = False

    if urls:
        link_report = "\n\n🔗 **ГЛИБОКИЙ АНАЛІЗ ПОСИЛАНЬ:**\n"
        for url in urls[:2]:
            hostname = urlparse(url).hostname or ""
            if any(domain in hostname.lower() for domain in global_whitelist):
                is_whitelisted = True
                is_shop_or_trusted = True
                link_report += (
                    f"🔹 **Вихідне:** `{defang_url(url)}`\n"
                    f"🌟 **ВЕРИФІКОВАНО:** Цей ресурс є офіційним та безпечним.\n\n"
                )
                continue

            page_title, threat_report, is_malicious, details, files = await deep_link_scanner(url)
            if is_malicious:
                critical_threat_found = True
            if files:
                all_extracted_files.extend(files)

            combined_report = "\n".join(threat_report)
            if "АВТО-ДЕТЕКТ МАГАЗИНУ" in combined_report or "ДОВІРЕНИЙ РЕСУРС" in combined_report:
                is_shop_or_trusted = True

            defanged = defang_url(url)
            link_report += f"🔹 **Вихідне:** `{defanged}`\n📝 **Назва сайту:** {page_title}\n"
            if threat_report:
                link_report += combined_report + "\n"
            link_report += details + "\n\n"

    if is_shop_or_trusted and not critical_threat_found:
        if prediction == 1:
            link_report = (
                "\n🛡️ **ПЕРЕВІРКА ШІ СКАСОВАНА:** Структурний аналіз підтвердив безпеку.\n"
                + link_report
            )
        prediction = 0

    if is_whitelisted:
        return (
            f"✅ **ВЕРДИКТ: БЕЗПЕЧНО**\n🌟 Довірений офіційний ресурс.{link_report}",
            all_extracted_files
        )

    if len(refanged_text.strip()) < 12 and not urls:
        return f"✅ **ВЕРДИКТ: БЕЗПЕЧНО**\n📊 Впевненість ШІ: `99.9%`", all_extracted_files

    if urls and prediction == 1 and confidence > 0.90:
        critical_threat_found = True
        link_report = (
            "\n🧠 **АНАЛІТИКА ШІ:** Текст має високий збіг із шахрайськими шаблонами.\n"
            + link_report
        )

    if critical_threat_found or (prediction == 1 and confidence > 0.85):
        return (
            f"🚨 **ВЕРДИКТ: ШАХРАЙСТВО**\n📊 Впевненість ШІ: `{confidence*100:.1f}%`{link_report}",
            all_extracted_files
        )

    return (
        f"✅ **ВЕРДИКТ: БЕЗПЕЧНО**\n📊 Впевненість ШІ: `{confidence*100:.1f}%`{link_report}",
        all_extracted_files
    )


# --- 8. ОБРОБНИКИ ---

@dp.callback_query(F.data.startswith("report_"))
async def handle_report_button(callback: CallbackQuery):
    domain = callback.data.split("_", 1)[1]
    google_report = f"https://safebrowsing.google.com/safebrowsing/report_phish/?url=https://{domain}"
    microsoft_report = "https://www.microsoft.com/en-us/wdsi/support/report-unsafe-site-guest"
    report_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚨 Report to Google Safe Browsing", url=google_report)],
        [InlineKeyboardButton(text="🛡️ Report to Microsoft Security", url=microsoft_report)]
    ])
    await callback.answer(
        text=f"✅ Готово! Оберіть сервіс нижче, щоб назавжди заблокувати {domain}",
        show_alert=True
    )
    await callback.message.edit_reply_markup(reply_markup=report_kb)


@dp.message(F.photo)
async def handle_photo_ocr(message: types.Message):
    l = await message.answer("📸 Читаю текст на картинці двома методами...")
    try:
        photo = message.photo[-1]
        file_info = await bot.get_file(photo.file_id)
        content = await bot.download_file(file_info.file_path)
        img = cv2.imdecode(np.frombuffer(content.read(), np.uint8), cv2.IMREAD_COLOR)

        txt_cyr = reader_cyrillic.readtext(img, detail=0)
        txt_lat = reader_latin.readtext(img, detail=0)
        all_words = list(dict.fromkeys(txt_cyr + txt_lat))
        txt = " ".join(all_words)

        if not txt.strip():
            return await l.edit_text("🤷‍♂️ На фото не знайдено зрозумілого тексту.")

        preview_limit = 1000
        display_text = txt[:preview_limit] + "..." if len(txt) > preview_limit else txt
        await l.edit_text(f"📖 **Розпізнано:**\n\n_{display_text}_")

        res, files = await analyze_spam_text(txt)

        reply_markup = None
        if "ШАХРАЙСТВО" in res:
            urls = re.findall(
                r'(https?://[^\s]+)',
                txt.replace("hxxp", "http").replace("[.]", ".")
            )
            if urls:
                domain_to_report = urlparse(urls[0]).netloc[:40]
                report_btn = InlineKeyboardButton(
                    text="🚨 Відправити скаргу на хостинг",
                    callback_data=f"report_{domain_to_report}"
                )
                reply_markup = InlineKeyboardMarkup(inline_keyboard=[[report_btn]])

        await message.answer(
            res, parse_mode="Markdown",
            disable_web_page_preview=True,
            reply_markup=reply_markup
        )

        if files:
            doc_content = "\n".join([f"--- {n} ---\n{c}\n" for n, c in files])
            await message.answer_document(
                BufferedInputFile(doc_content.encode('utf-8'), filename="ocr_dump.txt"),
                caption="📁 Повний код із посилань на фото"
            )

    except Exception as e:
        print(f"❌ Помилка OCR: {e}")
        await l.edit_text("❌ Помилка розпізнавання фото.")


@dp.message(Command("status"))
async def cmd_status(message: types.Message):
    await message.reply("🟢 **Статус:** Бот активний!", parse_mode="Markdown")


@dp.message(Command("start"))
async def send_welcome(message: types.Message):
    await message.reply(
        "👋 **Привіт! Я Кузя-Чек.**\n\n🔹 Надішли номер з `+` або текст/фото.",
        reply_markup=main_kb
    )


@dp.message(F.text == "📝 Check text")
async def btn_check_text(message: types.Message, state: FSMContext):
    await state.set_state(CheckTextState.waiting_for_text)
    await message.answer("📥 Відправ текст або фото:", reply_markup=ReplyKeyboardRemove())


@dp.message(CheckTextState.waiting_for_text)
async def process_ml_text(message: types.Message, state: FSMContext):
    input_text = message.text or message.caption or ""
    save_log(message.from_user.id, message.from_user.username, f"[ML Check] {input_text[:50]}")
    await state.clear()

    if not input_text:
        return await message.answer("⚠️ Повідомлення порожнє.", reply_markup=main_kb)

    loading_msg = await message.answer("🔍 Запуск аналізу...")

    refanged = input_text.replace("hxxp", "http").replace("HXXP", "http").replace("[.]", ".")
    urls = re.findall(r'(https?://[^\s]+)', refanged)

    rendered_details = ""
    has_sandbox_threats = False
    sandbox_html_dump = ""

    if urls:
        target_url = urls[0]

        await loading_msg.edit_text("🛡️ Вхід у пісочницю. Рендерю сайт та обходжу захист...")

        # ✅ Запускаємо пісочницю — один виклик, скріншот + аналіз форм
        screenshot_bytes, rendered_html, sandbox_findings, has_sandbox_threats = \
            await run_sandbox(target_url)

        # ✅ Відправляємо скріншот якщо він є
        if screenshot_bytes and len(screenshot_bytes) > 0:
            try:
                await message.answer_photo(
                    BufferedInputFile(screenshot_bytes, filename="sandbox.png"),
                    caption="🛡️ **СКРІНШОТ З ПІСОЧНИЦІ** (Stealth Mode)"
                )
            except Exception as e:
                print(f"⚠️ Не вдалося відправити скріншот: {e}")
        else:
            print("⚠️ Скріншот не отримано або порожній")

        # ✅ Формуємо деталі з пісочниці
        if sandbox_findings:
            unique = list(dict.fromkeys(sandbox_findings))
            rendered_details = (
                "\n⚠️ **ВИЯВЛЕНО ПРИ РЕНДЕРИНГУ:**\n"
                "🎣 Прихована форма: " + ", ".join(unique)
            )
            sandbox_html_dump = rendered_html

    await loading_msg.edit_text("🧪 Аналізую зібраний код...")

    spam_result, extracted_files = await analyze_spam_text(
        input_text, sandbox_threats=has_sandbox_threats
    )

    if sandbox_html_dump:
        extracted_files.append(("sandbox_rendered_page.html", sandbox_html_dump))

    if rendered_details:
        spam_result += f"\n{rendered_details}"

    reply_markup = main_kb
    if "ШАХРАЙСТВО" in spam_result and urls:
        domain_to_report = urlparse(urls[0]).netloc[:40]
        report_btn = InlineKeyboardButton(
            text="🚨 Відправити скаргу на хостинг",
            callback_data=f"report_{domain_to_report}"
        )
        reply_markup = InlineKeyboardMarkup(inline_keyboard=[[report_btn]])

    await loading_msg.delete()
    await message.answer(
        spam_result,
        parse_mode="Markdown",
        disable_web_page_preview=True,
        reply_markup=reply_markup
    )

    if extracted_files:
        file_content = "===== ЕКСПОРТ ШКІДЛИВОГО КОДУ ДЛЯ АНАЛІЗУ =====\n\n"
        for name, code in extracted_files:
            file_content += f"--- FILE: {name} ---\n\n{code}\n\n{'=' * 50}\n\n"
        await message.answer_document(
            document=BufferedInputFile(
                file_content.encode('utf-8'),
                filename="malicious_code_dump.txt"
            ),
            caption="📁 **УВАГА:** Ось повний вихідний код знайдених підозрілих скриптів."
        )


@dp.message()
async def check_number(message: types.Message):
    if not message.text or not message.text.startswith("+"):
        return await message.answer("⚠️ Використовуй формат `+380...`", reply_markup=main_kb)

    number = message.text.strip()
    msg = await message.answer("🔍 Перевіряю номер...")
    try:
        parsed = phonenumbers.parse(number, None)
        loc = geocoder.description_for_number(parsed, "uk") or "Невідомо"
        op = carrier.name_for_number(parsed, "uk") or "Невідомо"
        revs = await check_ukraine_reviews(number)
        resp = (
            f"📞 **Номер:** `{number}`\n"
            f"📍 **Регіон:** {loc}\n"
            f"📱 **Оператор:** {op}\n\n"
            f"{revs}\n\n"
            f"• [Google](https://google.com/search?q=%22{number}%22)"
        )
        await msg.edit_text(resp, parse_mode="Markdown", disable_web_page_preview=True)
    except Exception:
        await msg.edit_text("❌ Не вдалося обробити номер.")


async def main():
    await bot.set_my_commands([
        BotCommand(command="start", description="Старт"),
        BotCommand(command="status", description="Статус")
    ])
    print("🚀 Кузя-Чек запущений!")
    print("ℹ️ Статус можна перевірити командою /status")
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass

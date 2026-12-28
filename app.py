#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import json
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext

import pdfplumber
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager


SETTINGS_FILE = Path.home() / ".sci_bot_settings.json"
PROFILE_DIR = Path.home() / ".sci_bot_chrome_profile"


def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"form_url": ""}


def save_settings(data: dict):
    try:
        SETTINGS_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def clean_paragraph(text: str) -> str:
    text = re.sub(r"(?<=[а-яё])-\s*\n\s*(?=[а-яё])", "", text)
    text = re.sub(r"\s*\n\s*", " ", text)
    return re.sub(r"\s{2,}", " ", text).strip()


# ============================================================
# ПАРСИНГ PDF
# ============================================================
def parse_pdf(pdf_path: str) -> dict:
    with pdfplumber.open(pdf_path) as pdf:
        page = pdf.pages[0]
        width, height = page.width, page.height
        words = page.extract_words()

        def find_top(needle: str):
            for w in words:
                if needle.lower() in w["text"].lower():
                    return w["top"]
            return None

        y_annot = find_top("Аннотация") or 0
        y_cit = find_top("цитирования") or find_top("Для") or height

        top_text = page.crop((0, 0, width, max(y_annot - 2, 1))).extract_text() or ""
        bottom_text = page.crop((0, max(y_cit - 2, 0), width, height)).extract_text() or ""

        split_x = width * 0.60
        for w in words:
            if w["text"].startswith("Ключевые") and w["top"] >= y_annot - 5:
                split_x = max(w["x0"] - 10, width * 0.45)
                break

        middle_left = page.crop((0, y_annot - 2, split_x, y_cit + 2)).extract_text() or ""
        middle_right = page.crop((split_x, y_annot - 2, width, y_cit + 2)).extract_text() or ""

        data = {}

        m = re.search(r"УДК\s*([0-9][0-9\.\+]+)", top_text)
        data["udc"] = m.group(1).strip() if m else ""

        m = re.search(r"DOI\s*([^\s]+)", top_text)
        data["doi"] = m.group(1).strip() if m else ""

        m = re.search(
            r"Для цитирования:\s*(.+?)\s*//\s*(.+?)\.\s*(\d{4})\.\s*№\s*(\d+)\.\s*С\.\s*([0-9\-–]+)",
            bottom_text or (top_text + "\n" + middle_left + "\n" + middle_right),
            re.DOTALL,
        )
        if m:
            authors_title = m.group(1).strip()
            data["journal"] = m.group(2).strip()
            data["year"] = m.group(3).strip()
            data["issue"] = m.group(4).strip()
            data["pages"] = m.group(5).strip()
            title = re.sub(r"^[А-ЯЁ][а-яё\-]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.\s*", "", authors_title)
            data["title"] = clean_paragraph(title)
        else:
            data.update({"journal": "", "year": "", "issue": "", "pages": "", "title": ""})

        head = top_text.split("ORCID", 1)[0]
        matches = re.findall(r"\n([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\s*\n", head)
        if not matches:
            matches = re.findall(r"\b([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\b", head)
        data["author_full"] = matches[-1].strip() if matches else ""

        abstract_raw = re.sub(r"^\s*Аннотация\s*", "", middle_left)
        abstract_raw = re.split(r"\n\s*Ключевые слова", abstract_raw)[0]
        data["abstract"] = clean_paragraph(abstract_raw)

        kw_raw = re.sub(r"^\s*Ключевые слова\s*", "", middle_right)
        kw_raw = re.split(r"\n\s*Для цитирования", kw_raw)[0]
        kw_text = clean_paragraph(kw_raw)
        data["keywords"] = [w.strip() for w in re.split(r"\s*,\s*", kw_text) if w.strip()]

        data["language"] = "русский" if "Аннотация" in top_text or "Аннотация" in middle_left else "английский"
        if not data.get("year"):
            m = re.search(r"\b(19|20)\d{2}\b", top_text + bottom_text)
            data["year"] = m.group(0) if m else ""

        return data


# ============================================================
# РАБОТА С ПРОФИЛЕМ CHROME (РЕШЕНИЕ 1)
# ============================================================
def is_chrome_running() -> bool:
    try:
        out = subprocess.check_output(
            ["tasklist"],
            creationflags=0x08000000,  # CREATE_NO_WINDOW
            text=True,
            errors="ignore",
        )
        return "chrome.exe" in out.lower()
    except Exception:
        return False


def get_source_chrome_user_data() -> Path | None:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    p = Path(local) / "Google" / "Chrome" / "User Data"
    return p if p.exists() else None


def get_profile_name(root_dir: Path) -> str:
    ls_file = root_dir / "Local State"
    if ls_file.exists():
        try:
            ls = json.loads(ls_file.read_text(encoding="utf-8", errors="ignore"))
            name = ls.get("profile", {}).get("last_used")
            if name:
                return name
        except Exception:
            pass
    return "Default"


def clone_main_chrome_profile(log_cb) -> bool:
    """
    Копирует Local State и активную папку профиля из основного Chrome
    в PROFILE_DIR (без кэшей), чтобы сохранить авторизацию.
    """
    src_root = get_source_chrome_user_data()
    if not src_root:
        log_cb("Основной профиль Chrome не найден — использую сохранённый профиль бота.")
        return False

    prof_name = get_profile_name(src_root)
    src_prof = src_root / prof_name
    if not src_prof.exists():
        src_prof = src_root / "Default"
        prof_name = "Default"

    if not src_prof.exists():
        log_cb(f"Не найдена папка профиля Chrome ({prof_name}).")
        return False

    if PROFILE_DIR.exists():
        shutil.rmtree(PROFILE_DIR, ignore_errors=True)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    # Копируем Local State (ключи/настройки профиля)
    src_ls = src_root / "Local State"
    if src_ls.exists():
        try:
            shutil.copy2(src_ls, PROFILE_DIR / "Local State")
        except Exception as e:
            log_cb(f"⚠ Не удалось скопировать Local State: {e}")

    ignore = shutil.ignore_patterns(
        "Cache",
        "Code Cache",
        "GPUCache",
        "DawnCache",
        "DawnGraphiteCache",
        "DawnWebGPUCache",
        "GrShaderCache",
        "ShaderCache",
        "Service Worker",
        "Extensions",
        "Extension State",
        "Local Extension Settings",
        "Sync Extension Settings",
        "Managed Extension Settings",
        "OptimizationGuide*",
        "optimization_guide*",
        "Safe Browsing",
        "SafetyTips",
        "segmentation_platform",
        "Crashpad",
        "CrashReports",
        "LOCK",
        "Singleton*",
    )

    dst_prof = PROFILE_DIR / prof_name
    try:
        shutil.copytree(src_prof, dst_prof, ignore=ignore, dirs_exist_ok=True)
        log_cb(f"✅ Сессия Chrome скопирована (профиль «{prof_name}»).")
        return True
    except Exception as e:
        log_cb(f"⚠ Не удалось полностью скопировать профиль Chrome: {e}")
        return (PROFILE_DIR / "Default").exists() or dst_prof.exists()


# ============================================================
# SELENIUM
# ============================================================
def find_by_label(driver, label_text: str):
    xpaths = [
        f"//label[contains(normalize-space(.), '{label_text}')]/following::input[1]",
        f"//label[contains(normalize-space(.), '{label_text}')]/following::textarea[1]",
        f"//*[contains(normalize-space(.), '{label_text}')]/following::input[1]",
        f"//*[contains(normalize-space(.), '{label_text}')]/following::textarea[1]",
        f"//input[contains(@placeholder, '{label_text}')]",
        f"//textarea[contains(@placeholder, '{label_text}')]",
    ]
    for xp in xpaths:
        try:
            el = driver.find_element(By.XPATH, xp)
            if el.is_displayed():
                return el
        except Exception:
            continue
    return None


def set_input_js(driver, el, value: str):
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
    time.sleep(0.2)
    driver.execute_script(
        """
        arguments[0].removeAttribute('readonly');
        arguments[0].removeAttribute('disabled');
        arguments[0].value = arguments[1];
        arguments[0].dispatchEvent(new Event('input', {bubbles: true}));
        arguments[0].dispatchEvent(new Event('change', {bubbles: true}));
        """,
        el,
        value,
    )


def fill_rich_text(driver, label: str, value: str) -> str:
    """
    Исправлено: JS выполняется на верхнем уровне (без IIFE),
    поэтому execute_script гарантированно возвращает строку, а не None.
    """
    safe = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    js = r"""
        const label = arguments[0];
        const value = arguments[1];
        const all = Array.from(document.querySelectorAll('*'));
        const lab = all.find(el => el.children.length === 0 &&
                                   el.textContent.trim().startsWith(label));
        let root = document;
        if (lab) {
            let p = lab.parentElement;
            while (p && !p.querySelector('[contenteditable="true"], textarea, iframe')) {
                p = p.parentElement;
            }
            if (p) root = p;
        }
        const ce = root.querySelector('[contenteditable="true"]');
        if (ce) {
            ce.scrollIntoView({block: 'center'});
            ce.innerHTML = value;
            ce.dispatchEvent(new Event('input', {bubbles: true}));
            ce.dispatchEvent(new Event('change', {bubbles: true}));
            return 'contenteditable';
        }
        const ta = root.querySelector('textarea');
        if (ta) {
            ta.scrollIntoView({block: 'center'});
            ta.value = value;
            ta.dispatchEvent(new Event('input', {bubbles: true}));
            return 'textarea';
        }
        return 'not-found';
    """
    try:
        res = driver.execute_script(js, label, safe)
    except Exception:
        res = None

    if isinstance(res, str) and res != "not-found":
        return res

    # Fallback: iframe (TinyMCE / CKEditor)
    for fr in driver.find_elements(By.TAG_NAME, "iframe"):
        try:
            driver.switch_to.frame(fr)
            b = driver.find_element(By.TAG_NAME, "body")
            b.clear()
            b.send_keys(value)
            driver.switch_to.default_content()
            return "iframe"
        except Exception:
            driver.switch_to.default_content()

    return "not-found"


def dump_form_fields(driver, log_cb):
    log_cb("--- Доступные поля на странице ---")
    for el in driver.find_elements(By.CSS_SELECTOR, "input, textarea, select, [contenteditable='true']"):
        try:
            if not el.is_displayed():
                continue
            info = {
                "tag": el.tag_name,
                "type": el.get_attribute("type"),
                "name": el.get_attribute("name"),
                "id": el.get_attribute("id"),
                "placeholder": el.get_attribute("placeholder"),
            }
            log_cb(f"  {info}")
        except Exception:
            pass
    log_cb("--- Конец списка полей ---")


def create_driver(log_cb):
    options = webdriver.ChromeOptions()
    options.add_argument(f"--user-data-dir={PROFILE_DIR}")

    # Выбираем тот же профиль, что и в основном Chrome
    prof_name = get_profile_name(PROFILE_DIR)
    options.add_argument(f"--profile-directory={prof_name}")

    # Скрываем автоматизацию (Решение 3)
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    options.add_argument("--start-maximized")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-popup-blocking")

    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    local_driver = base / "chromedriver.exe"
    if local_driver.exists():
        log_cb(f"Использую локальный драйвер: {local_driver}")
        driver = webdriver.Chrome(
            service=Service(executable_path=str(local_driver), log_output=os.devnull),
            options=options,
        )
    else:
        try:
            log_cb("Пробую встроенный Selenium Manager…")
            driver = webdriver.Chrome(options=options)
        except Exception as e:
            log_cb(f"Selenium Manager не сработал: {e}")
            log_cb("Пробую webdriver-manager…")
            driver = webdriver.Chrome(
                service=Service(ChromeDriverManager().install(), log_output=os.devnull),
                options=options,
            )

    # Подменяем navigator.webdriver
    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            },
        )
    except Exception:
        pass

    return driver


def fill_site(url: str, data: dict, post, done_cb):
    driver = None
    try:
        # 1. Если открыт обычный Chrome — предупреждаем и ждём, пока пользователь его закроет
        if is_chrome_running():
            ev = threading.Event()
            post((
                "ask",
                "Закройте Chrome",
                "Для переноса вашей авторизации с основного Chrome "
                "закройте все его окна и нажмите ОК.\n\n"
                "После этого программа скопирует профиль и откроет новый Chrome.",
                ev,
            ))
            ev.wait()

        # 2. Копируем профиль основного Chrome
        post(("log", "Копирую сессию из основного Chrome…"))
        clone_main_chrome_profile(lambda m: post(("log", m)))

        # 3. Запускаем Chrome
        post(("log", "Запускаю Chrome…"))
        driver = create_driver(lambda m: post(("log", m)))

        post(("log", f"Chrome запущен. Открываю {url}"))
        driver.get(url)

        ev = threading.Event()
        post((
            "ask",
            "Готово?",
            "Chrome открыт с вашим профилем.\n\n"
            "1. Если сайт всё же попросит войти — войдите.\n"
            "2. Убедитесь, что открыта форма «Загрузка статьи: шаг 2».\n"
            "3. Нажмите ОК — начнётся заполнение.",
            ev,
        ))
        ev.wait()

        post(("log", "Заполняю поля…"))
        time.sleep(1)

        # Год
        el = find_by_label(driver, "Год публикации")
        if el and data.get("year"):
            set_input_js(driver, el, data["year"])
            post(("log", f"  • Год: {data['year']}"))
        else:
            post(("log", "  ⚠ поле «Год публикации» не найдено"))

        # Название
        el = find_by_label(driver, "Название")
        if el and data.get("title"):
            set_input_js(driver, el, data["title"])
            post(("log", f"  • Название: {data['title'][:80]}…"))
        else:
            post(("log", "  ⚠ поле «Название» не найдено"))

        # Аннотация
        if data.get("abstract"):
            mode = fill_rich_text(driver, "Аннотация", data["abstract"])
            post(("log", f"  • Аннотация: способ {mode}"))
        else:
            post(("log", "  ⚠ аннотация пустая"))

        # Соавтор(ы): сначала простое поле, потом кнопка "+"
        coauthor = data.get("author_full") or data.get("author_short")
        if coauthor:
            inp = find_by_label(driver, "Соавтор")
            if not inp:
                try:
                    btn = driver.find_element(
                        By.XPATH,
                        "//*[contains(normalize-space(.),'Соавтор')]/..//button"
                        " | //*[contains(normalize-space(.),'Соавтор')]/..//a",
                    )
                    btn.click()
                    time.sleep(1)
                    inp = find_by_label(driver, "Соавтор")
                except Exception:
                    pass
            if inp:
                set_input_js(driver, inp, coauthor)
                post(("log", f"  • Соавтор: {coauthor}"))
            else:
                post(("log", "  ⚠ поле соавтора не найдено"))

        # Журнал
        el = find_by_label(driver, "Журнал")
        if el and data.get("journal"):
            set_input_js(driver, el, data["journal"])
            post(("log", f"  • Журнал: {data['journal']}"))
        else:
            post(("log", "  ⚠ поле «Журнал» не найдено"))

        # УДК
        el = find_by_label(driver, "Рубрики УДК") or find_by_label(driver, "УДК")
        if el and data.get("udc"):
            set_input_js(driver, el, data["udc"])
            post(("log", f"  • УДК: {data['udc']}"))
        else:
            post(("log", "  ⚠ поле «УДК» не найдено"))

        # Ключевые фразы
        el = find_by_label(driver, "Ключевые фразы")
        if el and data.get("keywords"):
            set_input_js(driver, el, ", ".join(data["keywords"]))
            post(("log", f"  • Ключевые фразы: {len(data['keywords'])} шт."))
        else:
            post(("log", "  ⚠ поле «Ключевые фразы» не найдено"))

        # Если что-то не нашли — выводим список полей в лог
        if "not-found" in locals() or True:
            dump_form_fields(driver, lambda m: post(("log", m)))

        post(("log", "✅ Поля заполнены. Проверьте и сохраните форму вручную."))
        ev2 = threading.Event()
        post((
            "ask",
            "Готово",
            "Поля заполнены.\nПроверьте и сохраните форму вручную.\n\n"
            "Нажмите ОК, чтобы закрыть Chrome.",
            ev2,
        ))
        ev2.wait()

    except Exception as e:
        post(("log", f"❌ Ошибка: {e}"))
        ev_err = threading.Event()
        post((
            "ask",
            "Ошибка",
            f"Произошла ошибка:\n{e}\n\n"
            "Окно Chrome останется открытым, пока вы не нажмёте ОК.",
            ev_err,
        ))
        ev_err.wait()
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        done_cb()


# ============================================================
# GUI
# ============================================================
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SCI Bot — загрузка статьи")
        self.geometry("820x640")
        self.minsize(640, 480)
        self.settings = load_settings()
        self.q = queue.Queue()

        tk.Label(self, text="PDF статьи:").pack(anchor="w", padx=10, pady=(10, 0))
        frm = tk.Frame(self)
        frm.pack(fill="x", padx=10)
        self.pdf_var = tk.StringVar()
        tk.Entry(frm, textvariable=self.pdf_var).pack(side="left", fill="x", expand=True)
        tk.Button(frm, text="Выбрать…", command=self.pick_pdf).pack(side="left", padx=5)

        tk.Label(self, text="URL формы «Загрузка статьи: шаг 2»:").pack(anchor="w", padx=10, pady=(10, 0))
        self.url_var = tk.StringVar(value=self.settings.get("form_url", ""))
        tk.Entry(self, textvariable=self.url_var).pack(fill="x", padx=10)

        self.btn = tk.Button(
            self,
            text="▶  Заполнить форму",
            command=self.run,
            bg="#2e7d32",
            fg="white",
            height=2,
            font=("Arial", 11, "bold"),
        )
        self.btn.pack(fill="x", padx=10, pady=10)

        tk.Label(self, text="Лог:").pack(anchor="w", padx=10)
        self.log = scrolledtext.ScrolledText(
            self,
            height=20,
            state="disabled",
            font=("Consolas", 10),
            wrap="word",
        )
        self.log.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        self.after(100, self._poll)

    def _poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1])
                elif kind == "ask":
                    _, title, text, ev = item
                    messagebox.showinfo(title, text, parent=self)
                    ev.set()
                elif kind == "error":
                    messagebox.showerror("Ошибка", item[1], parent=self)
                elif kind == "done":
                    self.btn.config(state="normal")
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _append_log(self, msg: str):
        self.log.config(state="normal")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def pick_pdf(self):
        p = filedialog.askopenfilename(
            title="Выберите PDF статьи",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if p:
            self.pdf_var.set(p)

    def run(self):
        pdf = self.pdf_var.get().strip()
        url = self.url_var.get().strip()

        if not pdf or not Path(pdf).exists():
            messagebox.showerror("Ошибка", "Выберите PDF-файл")
            return
        if not url:
            messagebox.showerror("Ошибка", "Укажите URL формы")
            return

        self.settings["form_url"] = url
        save_settings(self.settings)

        try:
            data = parse_pdf(pdf)
        except Exception as e:
            messagebox.showerror("Ошибка PDF", str(e))
            return

        self._append_log("=== Извлечённые поля ===")
        for k, v in data.items():
            v_str = ", ".join(v) if isinstance(v, list) else str(v)
            preview = v_str[:300] + ("…" if len(v_str) > 300 else "")
            self._append_log(f"{k}: {preview}")
        self._append_log("")
        self._append_log("=== Заполнение формы ===")

        self.btn.config(state="disabled")
        threading.Thread(
            target=fill_site,
            args=(
                url,
                data,
                self.q.put,
                lambda: self.q.put(("done",)),
            ),
            daemon=True,
        ).start()


if __name__ == "__main__":
    App().mainloop()

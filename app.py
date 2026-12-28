#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SCI Bot — графическая обёртка для загрузки статьи на SCI-сайт.

Запуск локально:
    pip install pdfplumber selenium webdriver-manager
    python app.py

Сборка в .exe (через GitHub Actions или локально):
    pyinstaller --onefile --windowed --name SCI_Bot ^
        --hidden-import selenium ^
        --hidden-import selenium.webdriver ^
        --hidden-import selenium.webdriver.chrome.service ^
        --hidden-import webdriver_manager ^
        --collect-submodules selenium.webdriver.chromium ^
        --collect-all webdriver_manager ^
        app.py
"""

import json
import re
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
from webdriver_manager.chrome import ChromeDriverManager


# ============================================================
# НАСТРОЙКИ
# ============================================================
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


# ============================================================
# ПАРСИНГ PDF
# ============================================================
def parse_pdf(pdf_path: str) -> dict:
    """Извлекает метаданные статьи из первой страницы PDF."""
    with pdfplumber.open(pdf_path) as pdf:
        text = pdf.pages[0].extract_text() or ""

    data = {}

    # УДК
    m = re.search(r"УДК\s*([0-9][0-9\.\+\s]*?)\n", text)
    data["udc"] = m.group(1).strip() if m else ""

    # DOI
    m = re.search(r"DOI\s*([^\s]+)", text)
    data["doi"] = m.group(1).strip() if m else ""

    # Для цитирования: Автор. Название//Журнал. Год. №N. С. X-Y.
    m = re.search(
        r"Для цитирования:\s*(.+?)\s*//\s*(.+?)\.\s*(\d{4})\.\s*№\s*(\d+)\.\s*С\.\s*([0-9\-–]+)",
        text,
        re.DOTALL,
    )
    if m:
        authors_title = m.group(1).strip()
        data["journal"] = m.group(2).strip()
        data["year"] = m.group(3).strip()
        data["issue"] = m.group(4).strip()
        data["pages"] = m.group(5).strip()

        m2 = re.match(
            r"^([А-ЯЁ][а-яё]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.)\s*(.+)$",
            authors_title,
        )
        if m2:
            data["author_short"] = m2.group(1).strip()
            data["title"] = m2.group(2).strip()
        else:
            data["title"] = authors_title

    # Полное ФИО автора — перед ORCID
    head = text.split("ORCID", 1)[0]
    matches = re.findall(
        r"\n([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\s*\n",
        head,
    )
    if matches:
        data["author_full"] = matches[-1].strip()

    # Аннотация
    m = re.search(r"Аннотация\s*\n(.+?)\n\s*Ключевые слова", text, re.DOTALL)
    data["abstract"] = m.group(1).strip().replace("\n", " ") if m else ""

    # Ключевые слова
    m = re.search(
        r"Ключевые слова\s*\n(.+?)\n\s*Для цитирования",
        text,
        re.DOTALL,
    )
    if m:
        kw = m.group(1).strip().replace("\n", " ")
        data["keywords"] = [w.strip() for w in re.split(r"\s*,\s*", kw) if w.strip()]

    # Язык
    data["language"] = "русский" if "Аннотация" in text else "английский"

    # Год — fallback
    if not data.get("year"):
        m = re.search(r"\b(19|20)\d{2}\b", text)
        data["year"] = m.group(0) if m else ""

    return data


# ============================================================
# SELENIUM-ХЕЛПЕРЫ
# ============================================================
def find_by_label(driver, label_text: str):
    """Ищет поле ввода по тексту подписи рядом с ним."""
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


def set_input(el, value: str):
    """Аккуратно заменяет содержимое input/textarea."""
    el.click()
    try:
        el.clear()
    except Exception:
        el.send_keys(Keys.CONTROL, "a")
        el.send_keys(Keys.DELETE)
    el.send_keys(value)


def fill_rich_text(driver, label: str, value: str) -> str:
    """Заполняет WYSIWYG-редактор (Quill, Summernote, TinyMCE, CKEditor)."""
    safe = (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    js = r"""
    (function(label, value){
        const all = Array.from(document.querySelectorAll('*'));
        const lab = all.find(el => el.children.length===0 &&
                                   el.textContent.trim().startsWith(label));
        let root = document;
        if (lab) {
            let p = lab.parentElement;
            while (p && !p.querySelector('[contenteditable="true"], textarea, iframe'))
                p = p.parentElement;
            if (p) root = p;
        }
        const ce = root.querySelector('[contenteditable="true"]');
        if (ce) {
            ce.innerHTML = value;
            ce.dispatchEvent(new Event('input', {bubbles:true}));
            ce.dispatchEvent(new Event('change', {bubbles:true}));
            return 'contenteditable';
        }
        const ta = root.querySelector('textarea');
        if (ta) {
            ta.value = value;
            ta.dispatchEvent(new Event('input', {bubbles:true}));
            return 'textarea';
        }
        return 'not-found';
    })(arguments[0], arguments[1])
    """
    res = driver.execute_script(js, label, safe)
    if res != "not-found":
        return res

    # Fallback — iframe (CKEditor / TinyMCE)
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


# ============================================================
# ГЛАВНАЯ ЛОГИКА ЗАПОЛНЕНИЯ ФОРМЫ
# ============================================================
def fill_site(url: str, data: dict, log_cb, done_cb):
    options = webdriver.ChromeOptions()
    options.add_argument(f"--user-data-dir={PROFILE_DIR}")
    options.add_argument("--start-maximized")

    driver = None
    try:
        log_cb("Скачиваю драйвер Chrome…")
        service = Service(ChromeDriverManager().install())

        log_cb("Запускаю Chrome…")
        driver = webdriver.Chrome(service=service, options=options)

        log_cb(f"Открываю {url}")
        driver.get(url)

        # Пауза для ручного входа
        messagebox.showinfo(
            "Готово?",
            "Открыт браузер.\n\n"
            "Если нужно — войдите в аккаунт и откройте форму "
            "«Загрузка статьи: шаг 2».\n\n"
            "Затем нажмите ОК.",
        )

        log_cb("Заполняю поля…")

        # Год публикации
        el = find_by_label(driver, "Год публикации")
        if el and data.get("year"):
            set_input(el, data["year"])
            log_cb(f"  • Год: {data['year']}")
        else:
            log_cb("  ⚠ поле «Год публикации» не найдено")

        # Название
        el = find_by_label(driver, "Название")
        if el and data.get("title"):
            set_input(el, data["title"])
            log_cb(f"  • Название: {data['title'][:80]}…")
        else:
            log_cb("  ⚠ поле «Название» не найдено")

        # Аннотация (WYSIWYG)
        if data.get("abstract"):
            mode = fill_rich_text(driver, "Аннотация", data["abstract"])
            log_cb(f"  • Аннотация: способ {mode}")
        else:
            log_cb("  ⚠ аннотация пустая")

        # Соавтор(ы)
        coauthor = data.get("author_full") or data.get("author_short")
        if coauthor:
            try:
                btn = driver.find_element(
                    By.XPATH,
                    "//*[contains(normalize-space(.),'Соавтор')]/..//button"
                    " | //*[contains(normalize-space(.),'Соавтор')]/..//a",
                )
                btn.click()
                time.sleep(1)
                inp = find_by_label(driver, "Соавтор")
                if inp:
                    set_input(inp, coauthor)
                    log_cb(f"  • Соавтор: {coauthor}")
                else:
                    log_cb("  ⚠ поле соавтора не найдено после клика")
            except Exception as e:
                log_cb(f"  ⚠ соавтор не добавлен: {e}")

        # Журнал
        el = find_by_label(driver, "Журнал")
        if el and data.get("journal"):
            set_input(el, data["journal"])
            log_cb(f"  • Журнал: {data['journal']}")
        else:
            log_cb("  ⚠ поле «Журнал» не найдено")

        # Рубрики УДК
        el = find_by_label(driver, "Рубрики УДК") or find_by_label(driver, "УДК")
        if el and data.get("udc"):
            set_input(el, data["udc"])
            log_cb(f"  • УДК: {data['udc']}")
        else:
            log_cb("  ⚠ поле «УДК» не найдено")

        # Ключевые фразы
        el = find_by_label(driver, "Ключевые фразы")
        if el and data.get("keywords"):
            set_input(el, ", ".join(data["keywords"]))
            log_cb(f"  • Ключевые фразы: {len(data['keywords'])} шт.")
        else:
            log_cb("  ⚠ поле «Ключевые фразы» не найдено")

        log_cb("")
        log_cb("✅ Поля заполнены. Проверьте и сохраните форму вручную.")

        messagebox.showinfo(
            "Готово",
            "Поля заполнены.\n\n"
            "Проверьте всё в браузере и сохраните форму вручную.\n\n"
            "Нажмите ОК, чтобы закрыть браузер.",
        )

    except Exception as e:
        log_cb(f"❌ Ошибка: {e}")
        messagebox.showerror("Ошибка", str(e))
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        done_cb()


# ============================================================
# ГРАФИЧЕСКИЙ ИНТЕРФЕЙС
# ============================================================
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SCI Bot — загрузка статьи")
        self.geometry("800x620")
        self.minsize(640, 480)

        self.settings = load_settings()

        # PDF
        tk.Label(self, text="PDF статьи:").pack(anchor="w", padx=10, pady=(10, 0))
        frm = tk.Frame(self)
        frm.pack(fill="x", padx=10)
        self.pdf_var = tk.StringVar()
        tk.Entry(frm, textvariable=self.pdf_var).pack(
            side="left", fill="x", expand=True
        )
        tk.Button(frm, text="Выбрать…", command=self.pick_pdf).pack(
            side="left", padx=5
        )

        # URL
        tk.Label(
            self, text="URL формы «Загрузка статьи: шаг 2»:"
        ).pack(anchor="w", padx=10, pady=(10, 0))
        self.url_var = tk.StringVar(value=self.settings.get("form_url", ""))
        tk.Entry(self, textvariable=self.url_var).pack(fill="x", padx=10)

        # Кнопка запуска
        self.btn = tk.Button(
            self,
            text="▶  Заполнить форму",
            command=self.run,
            bg="#2e7d32",
            fg="white",
            activebackground="#1b5e20",
            activeforeground="white",
            height=2,
            font=("Arial", 11, "bold"),
        )
        self.btn.pack(fill="x", padx=10, pady=10)

        # Лог
        tk.Label(self, text="Лог:").pack(anchor="w", padx=10)
        self.log = scrolledtext.ScrolledText(
            self,
            height=20,
            state="disabled",
            font=("Consolas", 10),
            wrap="word",
        )
        self.log.pack(fill="both", expand=True, padx=10, pady=(0, 10))

    def pick_pdf(self):
        p = filedialog.askopenfilename(
            title="Выберите PDF статьи",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if p:
            self.pdf_var.set(p)

    def log_write(self, msg: str):
        self.log.config(state="normal")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def run(self):
        pdf = self.pdf_var.get().strip()
        url = self.url_var.get().strip()

        if not pdf or not Path(pdf).exists():
            messagebox.showerror("Ошибка", "Выберите PDF-файл")
            return
        if not url:
            messagebox.showerror("Ошибка", "Укажите URL формы")
            return

        # Сохранить URL
        self.settings["form_url"] = url
        save_settings(self.settings)

        # Парсинг PDF
        try:
            data = parse_pdf(pdf)
        except Exception as e:
            messagebox.showerror("Ошибка PDF", str(e))
            return

        # Вывести в лог
        self.log_write("=== Извлечённые поля ===")
        for k, v in data.items():
            if isinstance(v, list):
                v_str = ", ".join(v)
            else:
                v_str = str(v)
            preview = v_str[:200] + ("…" if len(v_str) > 200 else "")
            self.log_write(f"{k}: {preview}")
        self.log_write("")
        self.log_write("=== Заполнение формы ===")

        # Запуск в отдельном потоке, чтобы окно не подвисало
        self.btn.config(state="disabled")
        threading.Thread(
            target=fill_site,
            args=(
                url,
                data,
                self.log_write,
                lambda: self.btn.config(state="normal"),
            ),
            daemon=True,
        ).start()


if __name__ == "__main__":
    App().mainloop()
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
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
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
    text = re.sub(r"-\s*\n\s*", "", text)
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
# SELENIUM — ИСПРАВЛЕННЫЕ ХЕЛПЕРЫ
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
    """
    Надёжно устанавливает значение в input/textarea:
    1. Прокручивает к элементу.
    2. Убирает readonly/disabled.
    3. Устанавливает значение через JS и шлёт события input/change.
    4. Если не вышло — пробует обычный send_keys.
    """
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
    time.sleep(0.3)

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
    try:
        el.click()
    except Exception:
        pass


def fill_rich_text(driver, label: str, value: str) -> str:
    safe = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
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
            ce.scrollIntoView({block: 'center'});
            ce.innerHTML = value;
            ce.dispatchEvent(new Event('input', {bubbles:true}));
            ce.dispatchEvent(new Event('change', {bubbles:true}));
            return 'contenteditable';
        }
        const ta = root.querySelector('textarea');
        if (ta) {
            ta.scrollIntoView({block: 'center'});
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


def create_driver(log_cb, use_profile=True):
    options = webdriver.ChromeOptions()
    if use_profile:
        options.add_argument(f"--user-data-dir={PROFILE_DIR}")
    else:
        options.add_argument(f"--user-data-dir={tempfile.mkdtemp(prefix='sci_bot_')}")
    options.add_argument("--start-maximized")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-popup-blocking")

    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    local_driver = base / "chromedriver.exe"
    if local_driver.exists():
        log_cb(f"Использую локальный драйвер: {local_driver}")
        return webdriver.Chrome(
            service=Service(executable_path=str(local_driver), log_output=os.devnull),
            options=options,
        )

    try:
        log_cb("Пробую встроенный Selenium Manager…")
        return webdriver.Chrome(options=options)
    except Exception as e:
        log_cb(f"Selenium Manager не сработал: {e}")

    log_cb("Пробую webdriver-manager…")
    return webdriver.Chrome(
        service=Service(ChromeDriverManager().install(), log_output=os.devnull),
        options=options,
    )


def fill_site(url: str, data: dict, post, done_cb):
    driver = None
    try:
        post(("log", "Запускаю Chrome…"))
        try:
            driver = create_driver(lambda m: post(("log", m)), use_profile=True)
        except Exception as e:
            post(("log", f"Не удалось запустить с сохранённым профилем: {e}"))
            post(("log", "Пробую временный профиль…"))
            driver = create_driver(lambda m: post(("log", m)), use_profile=False)

        post(("log", f"Chrome запущен. Открываю {url}"))
        driver.get(url)

        ev = threading.Event()
        post((
            "ask",
            "Готово?",
            "Chrome открыт.\n\n"
            "1. Войдите на сайт, если нужно.\n"
            "2. Откройте форму «Загрузка статьи: шаг 2».\n"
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

        # Соавтор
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
                    set_input_js(driver, inp, coauthor)
                    post(("log", f"  • Соавтор: {coauthor}"))
                else:
                    post(("log", "  ⚠ поле соавтора не найдено"))
            except Exception as e:
                post(("log", f"  ⚠ соавтор не добавлен: {e}"))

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

        post(("log", "✅ Поля заполнены. Проверьте и сохраните форму вручную."))
        ev2 = threading.Event()
        post(("ask", "Готово", "Поля заполнены.\nПроверьте и сохраните форму вручную.\n\nНажмите ОК, чтобы закрыть Chrome.", ev2))
        ev2.wait()

    except Exception as e:
        post(("log", f"❌ Ошибка: {e}"))
        post(("error", str(e)))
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
        self.geometry("800x620")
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
            self, text="▶  Заполнить форму", command=self.run,
            bg="#2e7d32", fg="white", height=2, font=("Arial", 11, "bold"),
        )
        self.btn.pack(fill="x", padx=10, pady=10)

        tk.Label(self, text="Лог:").pack(anchor="w", padx=10)
        self.log = scrolledtext.ScrolledText(self, height=20, state="disabled", font=("Consolas", 10), wrap="word")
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
        p = filedialog.askopenfilename(title="Выберите PDF статьи", filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")])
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

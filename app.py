#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SCI Bot — графическая обёртка для загрузки статьи на SCI-сайт.
Исправлено: парсинг двухколоночной страницы PDF + безопасные диалоги из потока.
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
    """Убирает переносы слов и лишние пробелы/переводы строк."""
    text = re.sub(r"-\s*\n\s*", "", text)
    text = re.sub(r"\s*\n\s*", " ", text)
    return re.sub(r"\s{2,}", " ", text).strip()


# ============================================================
# ПАРСИНГ PDF (с учётом двух колонок на стр. 1)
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

        y_annot = find_top("Аннотация")
        y_cit = find_top("цитирования") or find_top("Для")

        if y_annot is None:
            y_annot = 0
        if y_cit is None:
            y_cit = height

        # Верхняя часть (одна колонка): УДК, DOI, название, авторы
        top_text = page.crop((0, 0, width, max(y_annot - 2, 1))).extract_text() or ""
        # Нижняя часть: Для цитирования
        bottom_text = page.crop((0, max(y_cit - 2, 0), width, height)).extract_text() or ""

        # Средняя часть: определяем разрыв между колонками
        band_words = [w for w in words if y_annot - 2 <= w["top"] <= y_cit + 2]
        lines = {}
        for w in band_words:
            key = round(w["top"] / 3)
            lines.setdefault(key, []).append(w)

        split_x = width * 0.55
        max_gap = 0
        for ws in lines.values():
            ws.sort(key=lambda x: x["x0"])
            for a, b in zip(ws, ws[1:]):
                gap = b["x0"] - a["x1"]
                if gap > max_gap:
                    max_gap = gap
                    split_x = (a["x1"] + b["x0"]) / 2

        if max_gap >= 20:
            middle_left = page.crop((0, y_annot - 2, split_x, y_cit + 2)).extract_text() or ""
            middle_right = page.crop((split_x, y_annot - 2, width, y_cit + 2)).extract_text() or ""
        else:
            middle_left = page.crop((0, y_annot - 2, width, y_cit + 2)).extract_text() or ""
            middle_right = ""

        data = {}

        # УДК
        m = re.search(r"УДК\s*([0-9][0-9\.\+]+)", top_text)
        data["udc"] = m.group(1).strip() if m else ""

        # DOI
        m = re.search(r"DOI\s*([^\s]+)", top_text)
        data["doi"] = m.group(1).strip() if m else ""

        # Для цитирования -> журнал, год, выпуск, страницы, название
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

            # Убираем автора в начале: "Павлова Л.Б. "
            title = re.sub(
                r"^[А-ЯЁ][а-яё\-]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.\s*",
                "",
                authors_title,
            )
            data["title"] = clean_paragraph(title)
        else:
            data["journal"] = ""
            data["year"] = ""
            data["issue"] = ""
            data["pages"] = ""
            data["title"] = ""

        # Полное ФИО автора
        head = top_text.split("ORCID", 1)[0]
        matches = re.findall(
            r"\n([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\s*\n",
            head,
        )
        if not matches:
            matches = re.findall(
                r"\b([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\b",
                head,
            )
        data["author_full"] = matches[-1].strip() if matches else ""

        # Аннотация
        abstract_raw = middle_left
        abstract_raw = re.sub(r"^\s*Аннотация\s*", "", abstract_raw)
        abstract_raw = re.split(r"\n\s*Ключевые слова", abstract_raw)[0]
        data["abstract"] = clean_paragraph(abstract_raw)

        # Ключевые слова
        kw_raw = middle_right
        if kw_raw:
            kw_raw = re.sub(r"^\s*Ключевые слова\s*", "", kw_raw)
            kw_raw = re.split(r"\n\s*Для цитирования", kw_raw)[0]
            kw_text = clean_paragraph(kw_raw)
            data["keywords"] = [w.strip() for w in re.split(r"\s*,\s*", kw_text) if w.strip()]
        else:
            m = re.search(r"Ключевые слова\s*\n?(.+?)(?:\n\s*Для цитирования|\Z)", top_text + "\n" + middle_left, re.DOTALL)
            kw_text = clean_paragraph(m.group(1)) if m else ""
            data["keywords"] = [w.strip() for w in re.split(r"\s*,\s*", kw_text) if w.strip()]

        data["language"] = "русский" if "Аннотация" in top_text or "Аннотация" in middle_left else "английский"
        if not data.get("year"):
            m = re.search(r"\b(19|20)\d{2}\b", top_text + bottom_text)
            data["year"] = m.group(0) if m else ""

        return data


# ============================================================
# SELENIUM-ХЕЛПЕРЫ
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


def set_input(el, value: str):
    el.click()
    try:
        el.clear()
    except Exception:
        el.send_keys(Keys.CONTROL, "a")
        el.send_keys(Keys.DELETE)
    el.send_keys(value)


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


def ask_user_safe(root, title: str, text: str):
    """Показывает messagebox из главного потока и ждёт нажатия ОК."""
    ev = threading.Event()

    def show():
        messagebox.showinfo(title, text, parent=root)
        ev.set()

    root.after(0, show)
    ev.wait()


# ============================================================
# ЗАПОЛНЕНИЕ ФОРМЫ
# ============================================================
def fill_site(root, url: str, data: dict, log_cb, done_cb):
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

        ask_user_safe(
            root,
            "Готово?",
            "Открыт Chrome (отдельное окно).\n\n"
            "1. Если сайт просит войти — войдите в аккаунт.\n"
            "2. Убедитесь, что открыта форма «Загрузка статьи: шаг 2».\n"
            "3. Нажмите ОК — поля заполнятся автоматически.",
        )

        log_cb("Заполняю поля…")

        el = find_by_label(driver, "Год публикации")
        if el and data.get("year"):
            set_input(el, data["year"])
            log_cb(f"  • Год: {data['year']}")
        else:
            log_cb("  ⚠ поле «Год публикации» не найдено")

        el = find_by_label(driver, "Название")
        if el and data.get("title"):
            set_input(el, data["title"])
            log_cb(f"  • Название: {data['title'][:80]}…")
        else:
            log_cb("  ⚠ поле «Название» не найдено")

        if data.get("abstract"):
            mode = fill_rich_text(driver, "Аннотация", data["abstract"])
            log_cb(f"  • Аннотация: способ {mode}")
        else:
            log_cb("  ⚠ аннотация пустая")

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
                    log_cb("  ⚠ поле соавтора не найдено")
            except Exception as e:
                log_cb(f"  ⚠ соавтор не добавлен: {e}")

        el = find_by_label(driver, "Журнал")
        if el and data.get("journal"):
            set_input(el, data["journal"])
            log_cb(f"  • Журнал: {data['journal']}")
        else:
            log_cb("  ⚠ поле «Журнал» не найдено")

        el = find_by_label(driver, "Рубрики УДК") or find_by_label(driver, "УДК")
        if el and data.get("udc"):
            set_input(el, data["udc"])
            log_cb(f"  • УДК: {data['udc']}")
        else:
            log_cb("  ⚠ поле «УДК» не найдено")

        el = find_by_label(driver, "Ключевые фразы")
        if el and data.get("keywords"):
            set_input(el, ", ".join(data["keywords"]))
            log_cb(f"  • Ключевые фразы: {len(data['keywords'])} шт.")
        else:
            log_cb("  ⚠ поле «Ключевые фразы» не найдено")

        log_cb("✅ Поля заполнены. Проверьте и сохраните форму вручную.")
        ask_user_safe(root, "Готово", "Поля заполнены.\nПроверьте и сохраните форму вручную.\n\nНажмите ОК, чтобы закрыть Chrome.")

    except Exception as e:
        log_cb(f"❌ Ошибка: {e}")
        root.after(0, lambda: messagebox.showerror("Ошибка", str(e), parent=root))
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
            activebackground="#1b5e20",
            activeforeground="white",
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

        self.settings["form_url"] = url
        save_settings(self.settings)

        try:
            data = parse_pdf(pdf)
        except Exception as e:
            messagebox.showerror("Ошибка PDF", str(e))
            return

        self.log_write("=== Извлечённые поля ===")
        for k, v in data.items():
            v_str = ", ".join(v) if isinstance(v, list) else str(v)
            preview = v_str[:300] + ("…" if len(v_str) > 300 else "")
            self.log_write(f"{k}: {preview}")
        self.log_write("")
        self.log_write("=== Заполнение формы ===")

        self.btn.config(state="disabled")
        threading.Thread(
            target=fill_site,
            args=(self, url, data, self.log_write, lambda: self.btn.config(state="normal")),
            daemon=True,
        ).start()


if __name__ == "__main__":
    App().mainloop()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SCI Bot — загрузка научной статьи на sci.ru (форма «Загрузка статьи: шаг 2»).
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
from selenium.common.exceptions import NoSuchElementException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import Select, WebDriverWait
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


# ============================================================
# ПАРСИНГ PDF
# ============================================================
def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def parse_pdf(pdf_path: str) -> dict:
    with pdfplumber.open(pdf_path) as pdf:
        page0 = pdf.pages[0]
        text = page0.extract_text() or ""

        # Режем первую страницу на две колонки — на случай двухколоночной вёрстки
        left_text = right_text = ""
        try:
            w = page0.width
            left_text = page0.crop((0, 0, w / 2, page0.height)).extract_text() or ""
            right_text = page0.crop((w / 2, 0, w, page0.height)).extract_text() or ""
        except Exception:
            pass

    data = {}

    # --- УДК (без требования \n в конце) ---
    m = re.search(r"УДК\s*([0-9][0-9\.\+]*)", text)
    udk_raw = m.group(1).strip() if m else ""
    data["udc_raw"] = udk_raw
    data["udk_list"] = [x.strip() for x in re.split(r"[+,;\s]+", udk_raw) if x.strip()]

    # --- DOI ---
    m = re.search(r"DOI\s*([^\s]+)", text)
    data["doi"] = m.group(1).strip() if m else ""
    if data["doi"]:
        parts = data["doi"].split("/")
        if len(parts) >= 2:
            suffix_head = "-".join(parts[1].split("-")[:2])
            data["doi_prefix"] = f"{parts[0]}/{suffix_head}"
        else:
            data["doi_prefix"] = data["doi"]
    else:
        data["doi_prefix"] = ""

    # --- Цитирование ---
    m = re.search(
        r"Для цитирования:\s*(.+?)\s*//\s*(.+?)\.\s*(\d{4})\.\s*№\s*(\d+)\.\s*С\.\s*([0-9\-–]+)",
        text,
        re.DOTALL,
    )
    if m:
        authors_title = _clean(m.group(1))
        data["journal"] = _clean(m.group(2))
        data["year"] = m.group(3).strip()
        data["issue"] = m.group(4).strip()
        data["pages"] = m.group(5).strip()
        data["biblio"] = (
            f"{authors_title} // {data['journal']}. {data['year']}. "
            f"№ {data['issue']}. С. {data['pages']}."
        )

        # Теперь authors_title без переносов строк — регэксп сработает
        m2 = re.match(
            r"^([А-ЯЁ][а-яё]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.)\s*(.+)$",
            authors_title,
        )
        if m2:
            data["author_short"] = m2.group(1).strip()
            data["title"] = m2.group(2).strip()
        else:
            data["title"] = authors_title
    else:
        data["biblio"] = ""

    # --- Полное ФИО автора (перед ORCID) ---
    head = text.split("ORCID", 1)[0]
    matches = re.findall(
        r"\n([А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\s*\n",
        head,
    )
    if matches:
        data["author_full"] = matches[-1].strip()

    # --- Аннотация: сначала пробуем весь текст, потом колонки ---
    abstract = ""
    m = re.search(r"Аннотация\s*\n(.+?)\n\s*Ключевые слова", text, re.DOTALL)
    if m:
        abstract = _clean(m.group(1))
    if not abstract:
        for t in (left_text, right_text):
            m = re.search(
                r"Аннотация\s*\n(.+?)(?:\n\s*Ключевые слова|\Z)",
                t,
                re.DOTALL,
            )
            if m:
                abstract = _clean(m.group(1))
                break
    data["abstract"] = abstract

    # --- Ключевые слова: аналогично ---
    kw_text = ""
    m = re.search(r"Ключевые слова\s*\n(.+?)\n\s*Для цитирования", text, re.DOTALL)
    if m:
        kw_text = _clean(m.group(1))
    if not kw_text:
        for t in (left_text, right_text):
            m = re.search(
                r"Ключевые слова\s*\n(.+?)(?:\n\s*Для цитирования|\Z)",
                t,
                re.DOTALL,
            )
            if m:
                kw_text = _clean(m.group(1))
                break
    data["keywords"] = [w.strip() for w in re.split(r"\s*,\s*", kw_text) if w.strip()]

    data["language"] = "русский" if "Аннотация" in text else "английский"
    if not data.get("year"):
        m = re.search(r"\b(19|20)\d{2}\b", text)
        data["year"] = m.group(0) if m else ""

    # Рубрика SCI: 35 = Психология
    data["sci_value"] = "35"
    return data


# ============================================================
# JS-ПОМОЩНИКИ
# ============================================================
def js_set_value(driver, selector: str, value: str) -> bool:
    script = r"""
    (function(sel, val) {
        const el = document.querySelector(sel);
        if (!el) return false;
        el.focus();
        try { el.value = val; } catch(e) {}
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        el.dispatchEvent(new Event('blur', {bubbles: true}));
        if (window.jQuery) { try { jQuery(el).trigger('change'); } catch(e) {} }
        return true;
    })(arguments[0], arguments[1])
    """
    return bool(driver.execute_script(script, selector, value))


def js_fill_wysiwyg(driver, textarea_id: str, value: str) -> str:
    script = r"""
    (function(taId, val) {
        const ta = document.getElementById(taId);
        if (!ta) return 'textarea-not-found';

        let root = ta.closest('.form-item__value-wrapper') || ta.parentElement;
        const ce = root
            ? root.querySelector('[contenteditable="true"]')
            : null;

        let method = 'textarea-fallback';

        if (ce) {
            ce.focus();
            try {
                document.execCommand('selectAll', false, null);
                document.execCommand('delete', false, null);
                document.execCommand('insertText', false, val);
                method = 'contenteditable-execCommand';
            } catch (e) {
                const safe = val
                    .replace(/&/g, '&amp;')
                    .replace(/</g, '&lt;')
                    .replace(/>/g, '&gt;');
                ce.innerHTML = safe.split(/\n+/).map(p => '<p>' + p + '</p>').join('');
                method = 'contenteditable-innerHTML';
            }
            ce.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: val}));
            ce.dispatchEvent(new Event('change', {bubbles: true}));
            ce.dispatchEvent(new Event('blur', {bubbles: true}));
        }

        ta.value = val;
        ta.dispatchEvent(new Event('input', {bubbles: true}));
        ta.dispatchEvent(new Event('change', {bubbles: true}));
        ta.dispatchEvent(new Event('blur', {bubbles: true}));
        if (window.jQuery) { try { jQuery(ta).trigger('change'); } catch(e) {} }

        return method;
    })(arguments[0], arguments[1])
    """
    return driver.execute_script(script, textarea_id, value)


def set_input(el, value: str):
    el.click()
    try:
        el.clear()
    except Exception:
        el.send_keys(Keys.CONTROL, "a")
        el.send_keys(Keys.DELETE)
    el.send_keys(value)


def find_visible_field(driver, container_id: str):
    """
    Ищет ВИДИМОЕ поле внутри контейнера .form-item с данным id.
    Нужно для полей с автодополнением: исходный textarea/input скрыт JS-виджетом.
    """
    try:
        container = driver.find_element(By.ID, container_id)
    except Exception:
        return None

    for tag in ("textarea", "input"):
        for el in container.find_elements(By.TAG_NAME, tag):
            try:
                if el.is_displayed() and el.is_enabled():
                    return el
            except Exception:
                continue

    for el in container.find_elements(By.CSS_SELECTOR, "[contenteditable='true']"):
        try:
            if el.is_displayed():
                return el
        except Exception:
            continue

    return None


def try_click_dropdown_option(driver) -> bool:
    selectors = [
        ".selectize-dropdown-content .option",
        ".selectize-dropdown .option",
        ".ui-autocomplete .ui-menu-item",
        ".b-fieldautocomplete__dropdown .b-fieldautocomplete__item",
        ".b-fieldautocomplete__item",
        ".b-tags-field .b-tag-suggestion",
    ]
    for sel in selectors:
        try:
            for opt in driver.find_elements(By.CSS_SELECTOR, sel):
                if opt.is_displayed():
                    opt.click()
                    return True
        except Exception:
            continue
    return False


# ============================================================
# ОСНОВНАЯ ЛОГИКА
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

        messagebox.showinfo(
            "Готово?",
            "Открыт браузер.\n\n"
            "Если нужно — войдите в аккаунт и дождитесь формы "
            "«Загрузка статьи: шаг 2».\n\n"
            "Затем нажмите ОК — скрипт примет правила (если они есть) "
            "и заполнит поля.",
        )

        wait = WebDriverWait(driver, 15)

        # 1. Принять правила, если они есть
        try:
            rules_btn = driver.find_element(
                By.CSS_SELECTOR, ".b-form-article-edit-rules .btn-primary"
            )
            if rules_btn.is_displayed():
                log_cb("Принимаю правила публикации (кнопка «Продолжить!»)…")
                rules_btn.click()
                time.sleep(1.5)
        except NoSuchElementException:
            pass

        # 2. Дождаться формы
        try:
            wait.until(EC.presence_of_element_located((By.ID, "form-article-edit")))
        except Exception:
            log_cb("⚠ Не нашёл форму #form-article-edit, продолжаю…")

        filled = 0
        total = 10

        # --- Год публикации ---
        try:
            el = driver.find_element(By.ID, "edit-publish-year")
            if el.is_displayed() and data.get("year"):
                set_input(el, data["year"])
                filled += 1
                log_cb(f"✅ Год публикации: {data['year']}")
            else:
                log_cb("⚠ Поле «Год публикации» не найдено/не видно")
        except Exception as e:
            log_cb(f"⚠ Год публикации: {e}")

        # --- Название ---
        try:
            el = driver.find_element(By.ID, "edit-title")
            if data.get("title"):
                set_input(el, data["title"])
                filled += 1
                log_cb(f"✅ Название: {data['title'][:80]}…")
            else:
                log_cb("⚠ Название пустое в PDF")
        except Exception as e:
            log_cb(f"⚠ Название: {e}")

        # --- Аннотация (Toast UI) ---
        try:
            if data.get("abstract"):
                method = js_fill_wysiwyg(driver, "edit-description", data["abstract"])
                filled += 1
                log_cb(f"✅ Аннотация заполнена ({method})")
            else:
                log_cb("⚠ Аннотация пустая в PDF")
        except Exception as e:
            log_cb(f"⚠ Аннотация: {e}")

        # --- Соавтор(ы) ---
        coauthor = data.get("author_full") or data.get("author_short") or ""
        if coauthor:
            try:
                el = find_visible_field(driver, "element-edit-subAuthors")
                if el is None:
                    raise RuntimeError("видимое поле не найдено")
                el.click()
                try:
                    el.clear()
                except Exception:
                    el.send_keys(Keys.CONTROL, "a")
                    el.send_keys(Keys.DELETE)
                el.send_keys(coauthor)
                time.sleep(1.5)
                if try_click_dropdown_option(driver):
                    log_cb(f"✅ Соавтор выбран из подсказок: {coauthor}")
                else:
                    el.send_keys(Keys.ENTER)
                    log_cb(f"✅ Соавтор введён (без подсказки): {coauthor}")
                filled += 1
            except Exception as e:
                log_cb(f"⚠ Соавтор: {e}")
        else:
            log_cb("⚠ Соавтор не извлечён")

        # --- Журнал ---
        journal = data.get("journal", "")
        if journal:
            journal_done = False
            try:
                el = find_visible_field(driver, "element-edit-periodical-id")
                if el is None:
                    raise RuntimeError("видимое поле не найдено")
                el.click()
                try:
                    el.clear()
                except Exception:
                    el.send_keys(Keys.CONTROL, "a")
                    el.send_keys(Keys.DELETE)
                el.send_keys(journal)
                time.sleep(2.0)
                if try_click_dropdown_option(driver):
                    log_cb(f"✅ Журнал выбран из справочника: {journal}")
                    journal_done = True
                else:
                    el.send_keys(Keys.ENTER)
                    log_cb("ℹ Журнал не найден в подсказках — пробую свободную форму")
            except Exception as e:
                log_cb(f"⚠ Журнал (автодополнение): {e}")

            if not journal_done:
                try:
                    toggle = driver.find_element(By.CSS_SELECTOR, ".b-periodical-info-toggle")
                    if toggle.is_displayed():
                        toggle.click()
                        time.sleep(0.7)
                    js_set_value(driver, "#edit-periodicalInfo", journal)
                    filled += 1
                    log_cb(f"✅ Журнал (свободная форма): {journal}")
                except Exception as e:
                    log_cb(f"⚠ Журнал (свободная форма): {e}")
            else:
                filled += 1

        # --- Рубрика SCI ---
        try:
            sel_el = driver.find_element(By.ID, "edit-sci")
            Select(sel_el).select_by_value(data.get("sci_value", "35"))
            filled += 1
            log_cb("✅ Рубрика SCI: Психология (35)")
        except Exception as e:
            log_cb(f"⚠ Рубрика SCI: {e}")

        # --- Ключевые фразы ---
        try:
            keywords = data.get("keywords", [])
            if keywords:
                el = find_visible_field(driver, "element-edit-tags")
                if el is None:
                    raise RuntimeError("видимое поле не найдено")
                el.click()
                try:
                    el.clear()
                except Exception:
                    el.send_keys(Keys.CONTROL, "a")
                    el.send_keys(Keys.DELETE)
                el.send_keys(", ".join(keywords))
                time.sleep(0.5)
                filled += 1
                log_cb(f"✅ Ключевые фразы: {len(keywords)} шт.")
            else:
                log_cb("⚠ Ключевые фразы пустые")
        except Exception as e:
            log_cb(f"⚠ Ключевые фразы: {e}")

        # --- Рубрики УДК ---
        try:
            udk_list = data.get("udk_list", [])
            if udk_list:
                el = find_visible_field(driver, "element-edit-udk")
                if el is None:
                    raise RuntimeError("видимое поле не найдено")
                el.click()
                try:
                    el.clear()
                except Exception:
                    el.send_keys(Keys.CONTROL, "a")
                    el.send_keys(Keys.DELETE)
                for code in udk_list:
                    el.send_keys(code)
                    time.sleep(1.2)
                    if try_click_dropdown_option(driver):
                        log_cb(f"  • УДК {code} — выбран из подсказок")
                    else:
                        el.send_keys(Keys.ENTER)
                        log_cb(f"  • УДК {code} — введён вручную")
                    el.send_keys(",")
                    time.sleep(0.3)
                filled += 1
                log_cb(f"✅ Рубрики УДК: {', '.join(udk_list)}")
            else:
                log_cb("⚠ УДК не извлечён из PDF")
        except Exception as e:
            log_cb(f"⚠ УДК: {e}")

        # --- Префикс DOI ---
        try:
            if data.get("doi_prefix"):
                el = driver.find_element(By.ID, "edit-uri")
                if el.is_displayed():
                    set_input(el, data["doi_prefix"])
                    filled += 1
                    log_cb(f"✅ Префикс DOI: {data['doi_prefix']}")
        except Exception as e:
            log_cb(f"⚠ Префикс DOI: {e}")

        # --- Библиографическая запись ---
        try:
            if data.get("biblio"):
                el = driver.find_element(By.ID, "edit-biblio")
                set_input(el, data["biblio"])
                filled += 1
                log_cb(f"✅ Библиогр. запись: {data['biblio'][:100]}…")
        except Exception as e:
            log_cb(f"⚠ Библиогр. запись: {e}")

        log_cb("")
        log_cb("ℹ Поля «Список литературы» и «Текстовый фрагмент статьи» не заполняются — проверьте вручную.")
        log_cb(f"Итого заполнено: {filled} / {total}")
        if filled == 0:
            log_cb("⚠ Ни одно поле не заполнено. Проверьте URL/форму.")
        else:
            log_cb("✅ Готово. Проверьте поля и нажмите «Сохранить» вручную.")

        messagebox.showinfo(
            "Готово",
            f"Заполнено полей: {filled} / {total}.\n\n"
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
# GUI
# ============================================================
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SCI Bot — загрузка статьи")
        self.geometry("820x640")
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
            self, height=22, state="disabled", font=("Consolas", 10), wrap="word"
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
            preview = v_str[:200] + ("…" if len(v_str) > 200 else "")
            self.log_write(f"{k}: {preview}")
        self.log_write("")
        self.log_write("=== Заполнение формы ===")

        self.btn.config(state="disabled")
        threading.Thread(
            target=fill_site,
            args=(url, data, self.log_write, lambda: self.btn.config(state="normal")),
            daemon=True,
        ).start()


if __name__ == "__main__":
    App().mainloop()

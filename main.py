"""Облако — учебное веб-хранилище текстовых файлов на Flask."""

import hmac
import os
import re
import unicodedata
from datetime import datetime
from io import BytesIO
from pathlib import Path
from secrets import token_urlsafe
from zipfile import ZIP_DEFLATED, ZipFile

from flask import (
    Flask, abort, flash, g, redirect, render_template, request, send_file, session, url_for,
)
from werkzeug.exceptions import HTTPException

import storage

ROOT = Path(__file__).resolve().parent
RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])$")


def file_name(raw):
    """Проверить имя файла и вернуть имя с типом."""
    name = unicodedata.normalize("NFC", raw).strip()
    stem, dot, kind = name.rpartition(".")
    if (not dot or not stem or stem.startswith(".") or len(name.encode("utf-8")) > 220
            or not name.isprintable() or any(ch in name for ch in '\\/:*?"<>|')
            or RESERVED.fullmatch(stem.split(".")[0].rstrip()) or kind.lower() not in storage.TYPES):
        raise storage.StorageError(400, "Укажите имя и расширение TXT, MD, CSV, JSON или LOG.")
    return name, kind.lower()


def validate_bytes(data):
    """Проверить объём и формат текста, сохраняя исходные байты загрузки."""
    if len(data) > storage.FILE_LIMIT:
        raise storage.StorageError(413, "Размер файла превышает 256 КБ.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise storage.StorageError(400, "Сохраните файл в UTF-8 и повторите загрузку.") from error
    if "\0" in text:
        raise storage.StorageError(400, "Выберите текстовый файл в UTF-8 без двоичных данных.")
    return data


def text_bytes(content):
    """Сохранить новый текст как UTF-8 с переводами строк LF."""
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    return validate_bytes(text.encode("utf-8"))


def create_app(config=None):
    """Настроить Flask, хранилище, маршруты и проверку форм."""
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE=Path(os.environ.get("DATA_DIR", ROOT / "cloud_storage")) / "files.sqlite3",
        SECRET_KEY=os.environ.get("FLASK_SECRET_KEY"),
        SESSION_COOKIE_NAME="study_cloud",
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("PUBLIC_MODE") == "1",
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
        MAX_FORM_MEMORY_SIZE=1024 * 1024,
        MAX_FORM_PARTS=8,
    )
    if config:
        app.config.update(config)
    database = Path(app.config["DATABASE"])
    app.secret_key = storage.initialize(database, app.secret_key)

    def db():
        """Открыть соединение для текущего запроса."""
        if "db" not in g:
            g.db = storage.connect(database)
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        """Освободить соединение после обработки запроса."""
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    def owner():
        """Прочитать или создать идентификатор из подписанной сессии Flask."""
        if "owner" not in session:
            session["owner"] = token_urlsafe(32)
        return session["owner"]

    def current_file(file_id):
        """Получить открытый файл текущего пространства."""
        return storage.file_by_id(db(), owner(), file_id)

    @app.context_processor
    def template_context():
        """Добавить токен форм и список поддерживаемых расширений."""
        if "csrf" not in session:
            session["csrf"] = token_urlsafe(32)
        return {"csrf_token": session["csrf"], "types": sorted(storage.TYPES)}

    @app.before_request
    def check_form():
        """Проверить токен на каждом запросе, который меняет состояние."""
        if request.method == "POST":
            token = request.form.get("csrf_token", "")
            if not token.isascii() or not hmac.compare_digest(token, session.get("csrf") or "!"):
                abort(400, "Форма устарела. Обновите страницу и повторите действие.")

    @app.after_request
    def set_headers(response):
        """Запретить встраивание страниц и кеширование данных посетителя."""
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.template_filter("local_time")
    def local_time(timestamp):
        """Показать время в UTC с точностью до секунды."""
        return datetime.fromisoformat(timestamp).strftime("%d.%m.%Y %H:%M:%S")

    @app.template_filter("file_size")
    def file_size(size):
        """Показать точный размер небольших файлов и КБ для остальных."""
        return f"{size} Б" if size < 1024 else f"{size / 1024:.1f} КБ".replace(".", ",")

    @app.get("/")
    def index():
        """Показать файлы, найденные по имени и типу, и остаток квоты."""
        search = unicodedata.normalize("NFC", request.args.get("search", "").strip()[:120])
        kind = request.args.get("kind", "")
        if kind not in storage.TYPES:
            kind = ""
        sort = request.args.get("sort", "recent")
        if sort not in storage.ORDERS:
            sort = "recent"
        workspace = owner()
        files = storage.list_files(db(), workspace, search.casefold(), kind, sort)
        return render_template(
            "index.html", files=files, total=storage.usage(db(), workspace),
            search=search, kind=kind, sort=sort, limit=storage.SPACE_FILES,
        )

    @app.get("/healthz")
    def health():
        """Проверить готовность HTTP-сервиса и доступность SQLite."""
        db().execute("SELECT id FROM files LIMIT 1").fetchone()
        return {"status": "ok"}

    @app.post("/upload")
    def upload_file():
        """Загрузить поддерживаемый текстовый файл."""
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            abort(400, "Выберите файл.")
        name, kind = file_name(uploaded.filename)
        data = validate_bytes(uploaded.read(storage.FILE_LIMIT + 1))
        storage.create(db(), owner(), name, kind, data)
        flash(f"Файл «{name}» загружен.")
        return redirect(url_for("index"), code=303)

    @app.route("/new", methods=["GET", "POST"])
    def new_file():
        """Создать текст в браузере или открыть форму с учебным примером."""
        if request.method == "GET":
            example = request.args.get("example") == "1"
            sample = (ROOT / "examples" / "example.txt").read_text(encoding="utf-8") if example else ""
            return render_template("edit.html", item=None, content=sample, name="example.txt" if example else "")
        name = request.form.get("name", "")
        content = request.form.get("content", "")
        try:
            checked, kind = file_name(name)
            item_id = storage.create(db(), owner(), checked, kind, text_bytes(content))
        except storage.StorageError as error:
            return render_template("edit.html", item=None, content=content, name=name, warning=str(error)), error.status
        flash("Файл создан.")
        return redirect(url_for("preview_file", file_id=item_id), code=303)

    @app.get("/files/<int:file_id>")
    def preview_file(file_id):
        """Открыть безопасный предварительный просмотр в виде текста."""
        item = current_file(file_id)
        return render_template("preview.html", item=item, content=item["content"].decode("utf-8-sig"))

    @app.get("/edit/<int:file_id>")
    def edit_file(file_id):
        """Открыть текст и текущую версию в редакторе."""
        item = current_file(file_id)
        return render_template("edit.html", item=item, content=item["content"].decode("utf-8-sig"))

    @app.post("/save/<int:file_id>")
    def save_file(file_id):
        """Сохранить правки или оставить введённый текст на экране при ошибке."""
        item = current_file(file_id)
        content = request.form.get("content")
        revision = request.form.get("revision", type=int)
        if content is None or revision is None:
            abort(400, "В форме отсутствует текст или номер версии.")
        try:
            storage.save(db(), owner(), file_id, revision, text_bytes(content))
        except storage.StorageError as error:
            if error.status == 404:
                raise
            conflict = error.status == 409 and current_file(file_id)["revision"] != revision
            return render_template(
                "edit.html", item=current_file(file_id), content=content, warning=str(error),
                conflict=conflict,
            ), error.status
        flash("Изменения сохранены.")
        return redirect(url_for("preview_file", file_id=file_id), code=303)

    @app.post("/rename/<int:file_id>")
    def rename_file(file_id):
        """Сохранить новое имя файла."""
        name, kind = file_name(request.form.get("name", ""))
        storage.rename(db(), owner(), file_id, name, kind)
        flash("Имя файла изменено.")
        return redirect(url_for("preview_file", file_id=file_id), code=303)

    @app.get("/download/<int:file_id>")
    def download_file(file_id):
        """Скачать исходные байты файла как вложение."""
        item = current_file(file_id)
        return send_file(BytesIO(item["content"]), as_attachment=True,
                         download_name=item["name"], mimetype="text/plain")

    @app.get("/export")
    def export_files():
        """Собрать всё пространство в ZIP без записи промежуточного файла."""
        buffer = BytesIO()
        with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
            for item in storage.archive_items(db(), owner()):
                archive.writestr(item["name"], item["content"])
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name="cloud-files.zip",
                         mimetype="application/zip")

    @app.post("/delete/<int:file_id>")
    def delete_file(file_id):
        """Удалить файл из текущего пространства."""
        storage.delete(db(), owner(), file_id)
        flash("Файл удалён.")
        return redirect(url_for("index"), code=303)

    @app.errorhandler(storage.StorageError)
    def storage_error(error):
        """Показать пользователю причину отказа хранилища."""
        return render_template("error.html", code=error.status, message=str(error)), error.status

    @app.errorhandler(HTTPException)
    def http_error(error):
        """Показать человекочитаемую страницу ошибки HTTP."""
        message = {
            404: "Страница или файл не найдены.",
            405: "Откройте страницу файла и воспользуйтесь формой.",
            413: "Допустимый размер файла или текста — до 256 КБ.",
        }.get(error.code, error.description)
        return render_template("error.html", code=error.code, message=message), error.code

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=5000)

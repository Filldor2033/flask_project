"""Проверки HTTP-сценариев с отдельной временной базой."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from main import create_app
import storage


class CloudFiles(unittest.TestCase):
    """Проверить действия пользователя и границы пространств."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = {"TESTING": True, "DATABASE": Path(directory.name) / "test.sqlite3"}
        self.client = create_app(self.config).test_client()
        self.token = self.open_workspace(self.client)

    def open_workspace(self, client):
        """Получить токен из сессии после открытия списка файлов."""
        self.assertEqual(client.get("/").status_code, 200)
        with client.session_transaction() as state:
            return state["csrf"]

    def post(self, url, token=None, **data):
        """Отправить действительную форму из первого пространства."""
        return self.client.post(url, data={**data, "csrf_token": token or self.token})

    def test_create_preview_rename_edit_download_and_delete(self):
        self.assertEqual(self.post("/new", name="План.txt", content="Привет").location, "/files/1")
        self.assertIn("Привет", self.client.get("/files/1").get_data(as_text=True))
        self.assertEqual(self.post("/rename/1", name="План.md").status_code, 303)
        self.assertEqual(self.post("/save/1", content="Новый план", revision=2).status_code, 303)
        download = self.client.get("/download/1")
        self.assertEqual(download.data, "Новый план".encode())
        self.assertIn("attachment", download.headers["Content-Disposition"])
        with ZipFile(BytesIO(self.client.get("/export").data)) as archive:
            self.assertEqual(archive.namelist(), ["План.md"])
            self.assertEqual(archive.read("План.md"), download.data)
        self.assertEqual(self.client.get("/delete/1").status_code, 405)
        self.assertEqual(self.post("/delete/1").status_code, 303)
        self.assertEqual(self.client.get("/files/1").status_code, 404)

    def test_filters_and_conflict(self):
        self.post("/upload", file=(BytesIO(b"notes"), "Заметки.MD"))
        self.post("/new", name="Расписание.txt", content="Понедельник")
        page = self.client.get("/?search=ЗАМ&kind=md&sort=name").get_data(as_text=True)
        self.assertIn("Заметки.MD", page)
        self.assertNotIn('href="/files/2"', page)
        self.assertEqual(self.post("/new", name="ЗАМЕТКИ.md", content="duplicate").status_code, 409)
        self.assertEqual(self.post("/save/1", content="изменено", revision=1).status_code, 303)
        stale = self.post("/save/1", content="старая вкладка", revision=1)
        self.assertEqual(stale.status_code, 409)
        self.assertIn("старая вкладка", stale.get_data(as_text=True))

    def test_isolation_and_persistence(self):
        self.post("/new", name="Запись.txt", content="persistence")
        other = self.client.application.test_client()
        other_token = self.open_workspace(other)
        self.assertEqual(other.get("/files/1").status_code, 404)
        self.assertEqual(other.post("/delete/1", data={"csrf_token": other_token}).status_code, 404)
        self.assertEqual(self.post("/delete/1", token="invalid").status_code, 400)
        cookie = self.client.get_cookie("study_cloud")
        restarted = create_app(self.config).test_client()
        restarted.set_cookie(cookie.key, cookie.value)
        self.assertEqual(restarted.get("/download/1").data, b"persistence")

    def test_validation_and_quota(self):
        self.assertEqual(self.post("/upload", file=(BytesIO(b"\xff"), "broken.txt")).status_code, 400)
        self.assertEqual(self.post("/new", name="Запись.exe", content="wrong").status_code, 400)
        self.assertEqual(
            self.post("/upload", file=(BytesIO(b"a" * (storage.FILE_LIMIT + 1)), "large.txt")).status_code,
            413,
        )
        with patch("storage.SPACE_FILES", 1):
            self.assertEqual(self.post("/new", name="one.txt").status_code, 303)
            self.assertEqual(self.post("/new", name="two.txt").status_code, 409)
            self.assertEqual(self.post("/delete/1").status_code, 303)
            self.assertEqual(self.post("/new", name="two.txt").status_code, 303)

    def test_example_and_health(self):
        self.assertEqual(self.client.get("/healthz").json, {"status": "ok"})
        sample = self.client.get("/new?example=1").get_data(as_text=True)
        self.assertIn('value="example.txt"', sample)
        self.assertIn((Path(__file__).parent / "examples/example.txt").read_text(encoding="utf-8").strip(), sample)

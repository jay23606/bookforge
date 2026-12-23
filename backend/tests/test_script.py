import os

import pytest

from app import jsonfile
from app.projects import store
from tests.fixtures import DE_PARAGRAPHS, make_epub, make_pdf


def test_upload_list_read_delete_script(client, project):
    slug = project["slug"]
    response = client.post(
        f"/api/projects/{slug}/script",
        files=[
            ("files", ("01 Anfang.md", "# Kapitel 1\r\nMara erreicht die Küste.".encode())),
            ("files", ("notizen.txt", "﻿Lose Ideen".encode())),
        ],
    )
    assert response.status_code == 201
    assert {f["name"] for f in response.json()} == {"01 Anfang.md", "notizen.txt"}

    content = client.get(f"/api/projects/{slug}/script/01 Anfang.md").json()["content"]
    assert content == "# Kapitel 1\nMara erreicht die Küste."
    assert client.get(f"/api/projects/{slug}/script/notizen.txt").json()["content"] == (
        "Lose Ideen"
    )

    assert client.delete(f"/api/projects/{slug}/script/notizen.txt").status_code == 204
    assert [f["name"] for f in client.get(f"/api/projects/{slug}/script").json()] == [
        "01 Anfang.md"
    ]


def test_rejects_wrong_type_and_traversal(client, project):
    slug = project["slug"]
    bad = client.post(f"/api/projects/{slug}/script", files=[("files", ("buch.docx", b"PK"))])
    assert bad.status_code == 400
    assert bad.json()["detail"]["code"] == "script.invalid_type"

    sneaky = client.post(f"/api/projects/{slug}/script", files=[("files", ("../../evil.md", b"x"))])
    assert sneaky.status_code == 201
    assert sneaky.json()[0]["name"] == "evil.md"


def test_epub_and_pdf_are_converted_to_markdown(client, project, tmp_path):
    slug = project["slug"]
    epub = make_epub(tmp_path / "Entwurf.epub", DE_PARAGRAPHS, "Entwurf", "Test Autorin")
    pdf = make_pdf(tmp_path / "Notizen.pdf", [DE_PARAGRAPHS[:2], DE_PARAGRAPHS[2:]], header="Kopf")
    response = client.post(
        f"/api/projects/{slug}/script",
        files=[
            ("files", ("Entwurf.epub", epub.read_bytes())),
            ("files", ("Notizen.pdf", pdf.read_bytes())),
        ],
    )
    assert response.status_code == 201
    assert {f["name"] for f in response.json()} == {"Entwurf.md", "Notizen.md"}
    first_words = " ".join(DE_PARAGRAPHS[0].split()[:4])
    for name in ("Entwurf.md", "Notizen.md"):
        content = client.get(f"/api/projects/{slug}/script/{name}").json()["content"]
        assert first_words in content


def test_unreadable_pdf_is_rejected(client, project):
    slug = project["slug"]
    bad = client.post(f"/api/projects/{slug}/script", files=[("files", ("x.pdf", b"%PDF kaputt"))])
    assert bad.status_code == 400
    assert bad.json()["detail"]["code"] == "library.unreadable"


def test_interrupted_script_upload_keeps_the_previous_script(client, project, monkeypatch):
    slug = project["slug"]
    response = client.post(
        f"/api/projects/{slug}/script",
        files=[("files", ("Kapitel.md", "Alter Text.".encode()))],
    )
    assert response.status_code == 201

    real_fdopen = os.fdopen

    def failing_fdopen(fd, *args, **kwargs):
        # The write stops halfway, as on a full disk or a refused cloud-folder write.
        file = real_fdopen(fd, *args, **kwargs)
        real_write = file.write

        def half_write(text):
            real_write(text[: len(text) // 2])
            raise OSError("disk full")

        file.write = half_write
        return file

    monkeypatch.setattr(jsonfile.os, "fdopen", failing_fdopen)
    with pytest.raises(OSError):
        store.save_script_file(slug, "Kapitel.md", "Neuer, längerer Text.".encode())
    monkeypatch.undo()

    assert store.read_script_file(slug, "Kapitel.md") == "Alter Text."
    script_dir = store.project_dir(slug) / store.SCRIPT_DIR
    assert list(script_dir.glob("*.tmp")) == []

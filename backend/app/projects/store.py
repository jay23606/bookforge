"""Storage of projects in the file system: data/projects/<slug>/project.yaml and script/."""

import re
import tempfile
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

import yaml

from app import jsonfile
from app.config import get_settings
from app.errors import bad_request, conflict, not_found
from app.ingest import Extracted
from app.projects.models import Project, ProjectCreate, ProjectUpdate, ScriptFile

PROJECT_FILE = "project.yaml"
SCRIPT_DIR = "script"
ALLOWED_SCRIPT_SUFFIXES = {".md", ".txt"}
# EPUB and PDF are converted to text on upload and stored as .md.
CONVERTED_SCRIPT_SUFFIXES = {".epub", ".pdf"}
UPLOAD_SCRIPT_SUFFIXES = ALLOWED_SCRIPT_SUFFIXES | CONVERTED_SCRIPT_SUFFIXES
MAX_SCRIPT_BYTES = 5 * 1024 * 1024
MAX_CONVERTED_SCRIPT_BYTES = 50 * 1024 * 1024


def projects_root() -> Path:
    root = get_settings().bookforge_data / "projects"
    root.mkdir(parents=True, exist_ok=True)
    return root


def slugify(text: str) -> str:
    for src, dst in {
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "Ä": "Ae",
        "Ö": "Oe",
        "Ü": "Ue",
        "ß": "ss",
    }.items():
        text = text.replace(src, dst)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:63] or "projekt"


def project_dir(slug: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", slug):
        raise not_found("project.not_found", slug=slug)
    path = projects_root() / slug
    if not (path / PROJECT_FILE).is_file():
        raise not_found("project.not_found", slug=slug)
    return path


def require_original(project: Project, code: str) -> Project:
    """Raises the bad request `code` for a translation project (features that only work on
    the original book)."""
    if project.translation_of:
        raise bad_request(code)
    return project


def _write(project: Project) -> None:
    path = projects_root() / project.slug
    path.mkdir(parents=True, exist_ok=True)
    jsonfile.write_yaml(path / PROJECT_FILE, project.model_dump(mode="json"))


def _stored(path: Path) -> Project:
    return Project.model_validate(yaml.safe_load((path / PROJECT_FILE).read_text("utf-8")))


def _resolved(project: Project) -> Project:
    # M18: a volume takes the shared settings from its series.
    from app.series.store import resolve

    return resolve(project)


def _read(path: Path) -> Project:
    return _resolved(_stored(path))


def replace_project(project: Project) -> None:
    """Write a project as it is (used by the series module to detach volumes)."""
    _write(project)


def _all_stored() -> list[Project]:
    return [_stored(p) for p in projects_root().iterdir() if (p / PROJECT_FILE).is_file()]


def list_projects(variants: bool = False) -> list[Project]:
    """All books, the latest first; plot variants (M31) only on request."""
    found = [_resolved(p) for p in _all_stored() if variants or not p.variant_of]
    return sorted(found, key=lambda p: p.updated_at, reverse=True)


# --- Plot variants (M31) ----------------------------------------------------


def variants_of(slug: str) -> list[Project]:
    """The plot variants of a book, the oldest first. A restored copy has the creation time of
    the variant it came from; the slug keeps their order the same on every file system."""
    found = [_resolved(p) for p in _all_stored() if p.variant_of == slug]
    return sorted(found, key=lambda p: (p.created_at, p.slug))


def stored(slug: str) -> Project | None:
    """The project as written, without its series settings; None if there is none."""
    path = projects_root() / slug
    return _stored(path) if (path / PROJECT_FILE).is_file() else None


def book_of(slug: str) -> str:
    """The original's slug for a plot variant, else the slug itself."""
    project = stored(slug)
    return project.variant_of if project and project.variant_of else slug


def is_variant(slug: str) -> bool:
    return book_of(slug) != slug


def _validate_genre(project: Project) -> None:
    from app.genres.service import validate_settings

    validate_settings(project.genre, project.genre_settings, project.language, project.extra_genres)


def create_project(data: ProjectCreate) -> Project:
    slug = data.slug or slugify(data.title)
    if (projects_root() / slug).exists():
        raise conflict("project.slug_taken", slug=slug)
    project = Project(slug=slug, **data.model_dump(exclude={"slug", "template_id"}))
    _validate_genre(project)
    _write(project)
    (projects_root() / slug / SCRIPT_DIR).mkdir(exist_ok=True)
    return project


def get_project(slug: str) -> Project:
    return _read(project_dir(slug))


def update_project(slug: str, data: ProjectUpdate) -> Project:
    project = get_project(slug)
    changes = data.model_dump(mode="json", exclude_unset=True)
    merged = {**project.model_dump(mode="json"), **changes, "updated_at": datetime.now(UTC)}
    updated = Project.model_validate(merged)
    if "genre_settings" not in changes and updated.genres != project.genres:
        # Subgenres and deselected guidelines belong to the old genre mix
        settings = updated.genre_settings
        if updated.genre != project.genre:
            settings = settings.model_copy(update={"subgenre": None, "disabled": []})
        settings.disabled = [
            d for d in settings.disabled if ":" not in d or d.split(":")[0] in updated.extra_genres
        ]
        updated.genre_settings = settings
    if project.series:
        from app.series.store import track_overrides

        updated = track_overrides(project, updated, changes)
    _validate_genre(updated)
    _write(updated)
    return get_project(slug)


# --- Script files ---------------------------------------------------------


def _script_dir(slug: str) -> Path:
    path = project_dir(slug) / SCRIPT_DIR
    path.mkdir(exist_ok=True)
    return path


def safe_script_name(name: str, allowed: set[str] = ALLOWED_SCRIPT_SUFFIXES) -> str:
    base = Path(name).name
    stem, suffix = Path(base).stem, Path(base).suffix.lower()
    if suffix not in allowed:
        raise bad_request("script.invalid_type", allowed=sorted(UPLOAD_SCRIPT_SUFFIXES))
    clean = re.sub(r"[^\w\- ]+", "", stem, flags=re.UNICODE).strip()
    if not clean:
        raise bad_request("script.invalid_name")
    return f"{clean}{suffix}"


def list_script_files(slug: str) -> list[ScriptFile]:
    files = []
    for f in sorted(_script_dir(slug).iterdir()):
        if f.is_file() and f.suffix.lower() in ALLOWED_SCRIPT_SUFFIXES:
            stat = f.stat()
            files.append(
                ScriptFile(
                    name=f.name,
                    size=stat.st_size,
                    updated_at=datetime.fromtimestamp(stat.st_mtime, UTC),
                )
            )
    return files


def _convert_document(filename: str, content: bytes) -> Extracted:
    """Convert EPUB/PDF to text plus title and author (same extraction as in the library)."""
    from app.ingest import extract

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / filename
        path.write_bytes(content)
        return extract(path)


def document_extract(filename: str, content: bytes) -> Extracted:
    """Text of an uploaded document (MD/TXT as UTF-8, EPUB/PDF converted), LF line ends,
    with the file's title and author metadata where the format has them."""
    if Path(filename).suffix in CONVERTED_SCRIPT_SUFFIXES:
        if len(content) > MAX_CONVERTED_SCRIPT_BYTES:
            raise bad_request(
                "script.too_large", max_mb=MAX_CONVERTED_SCRIPT_BYTES // (1024 * 1024)
            )
        extracted = _convert_document(filename, content)
    else:
        if len(content) > MAX_SCRIPT_BYTES:
            raise bad_request("script.too_large", max_mb=MAX_SCRIPT_BYTES // (1024 * 1024))
        try:
            extracted = Extracted(content.decode("utf-8-sig"))
        except UnicodeDecodeError:
            raise bad_request("script.not_utf8") from None
    extracted.text = extracted.text.replace("\r\n", "\n")
    return extracted


def document_text(filename: str, content: bytes) -> str:
    """Text of an uploaded document, see document_extract()."""
    return document_extract(filename, content).text


def save_script_file(slug: str, name: str, content: bytes) -> ScriptFile:
    filename = safe_script_name(name, UPLOAD_SCRIPT_SUFFIXES)
    text = document_text(filename, content)
    if Path(filename).suffix in CONVERTED_SCRIPT_SUFFIXES:
        filename = f"{Path(filename).stem}.md"
    target = _script_dir(slug) / filename
    jsonfile.write_text(target, text)
    return next(f for f in list_script_files(slug) if f.name == filename)


def read_script_file(slug: str, name: str) -> str:
    path = _script_dir(slug) / safe_script_name(name)
    if not path.is_file():
        raise not_found("script.not_found", name=name)
    return jsonfile.read_text(path)


def delete_script_file(slug: str, name: str) -> None:
    path = _script_dir(slug) / safe_script_name(name)
    if not path.is_file():
        raise not_found("script.not_found", name=name)
    path.unlink()


def set_translation_of(slug: str, source_slug: str) -> Project:
    """Mark a project as a translation of another one."""
    project = get_project(slug).model_copy(
        update={"translation_of": source_slug, "updated_at": datetime.now(UTC)}
    )
    _write(project)
    return project

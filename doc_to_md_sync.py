#!/usr/bin/env python3
"""
doc_to_md_sync.py  v2.2
-----------------------
Sincroniza un directorio de documentos (Windows/WSL) con un directorio espejo
de ficheros Markdown (Ubuntu/WSL), preservando la estructura de subdirectorios.

Motor principal : MarkItDown (Microsoft)
Fallback        : LibreOffice headless (para formatos binarios antiguos: .doc, .ppt, .xls, ...)

Para cada fichero encontrado recursivamente:
  - Si no existe el .md espejo → lo crea.
  - Si existe pero el fichero origen ha cambiado (hash MD5 distinto) → lo actualiza.
  - Si ya está al día → lo omite.

Seguimiento     : SQLite en {src-dir}/.script/tracker.db
  - Registra source_path, source_hash, dest_path, created_at, last_processed y action
    para cada fichero procesado (solo cuando hay acción real: created/updated).
  - created_at se fija la primera vez y no cambia en actualizaciones posteriores.
  - En --dry-run no se escribe en la BD.

Salida Markdown : Frontmatter YAML compatible con Obsidian
  - title, source, created, updated, tags (doc-sync + fmt/<extensión>)

Uso:
    python3 doc_to_md_sync.py --src-dir /mnt/c/Users/TuUsuario/SAP_docs \\
                              --out-dir ~/opencode-notes/SAP

Dependencias:
    pip3 install 'markitdown[all]' --break-system-packages
    sudo apt install libreoffice-nogui      # Ubuntu/WSL
    sudo pacman -S libreoffice-still        # CachyOS/Arch

Opciones:
    --dry-run    Muestra qué haría sin escribir nada.
    --verbose    Muestra también los ficheros omitidos por estar al día.
    --ext        Extensiones adicionales separadas por comas (ej: --ext .pptx,.epub)
    --no-lo      Desactiva el fallback de LibreOffice.
"""

import argparse
import os
import hashlib
import logging
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import warnings
from datetime import datetime
from pathlib import Path

# Suprimir aviso informativo de NumExpr sobre número de hilos
os.environ.setdefault("NUMEXPR_MAX_THREADS", "8")

# Suprimir aviso de pydub cuando ffmpeg no está instalado
warnings.filterwarnings("ignore", category=RuntimeWarning, module="pydub")

# Suprimir aviso de fuentes PDF con FontBBox malformado
warnings.filterwarnings("ignore", message="Could not get FontBBox.*")

DEFAULT_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx",
    ".txt", ".html", ".htm", ".xhtml", ".csv", ".json",
    ".xml", ".epub", ".zip",
    ".jpg", ".jpeg", ".png", ".bmp", ".gif", ".tiff", ".tif", ".webp",
}

# Formatos binarios antiguos que MarkItDown no soporta → convertir con LibreOffice
# Se mapean al formato moderno equivalente que sí soporta MarkItDown
LIBREOFFICE_TARGETS = {
    ".doc":  "docx",
    ".ppt":  "pptx",
    ".xls":  "xlsx",
    ".dot":  "docx",   # plantilla Word antigua
    ".pot":  "pptx",   # plantilla PowerPoint antigua
    ".xlt":  "xlsx",   # plantilla Excel antigua
}

INDEX_FILENAME = "INDICE.md"


# ─────────────────────────── tracker sqlite ─────────────────────────────────

class Tracker:
    """
    Gestiona el fichero SQLite de seguimiento ubicado en:
        {src_root}/.script/tracker.db

    Schema:
        source_path    TEXT PRIMARY KEY
        source_hash    TEXT NOT NULL
        dest_path      TEXT
        created_at     TIMESTAMP   -- se fija la primera vez, nunca cambia
        last_processed TIMESTAMP   -- se actualiza en cada acción real
        action         TEXT        -- 'created' | 'updated'

    - Si el fichero no existe y no estamos en dry-run, lo crea junto con
      el directorio .script/ y la tabla 'ficheros'.
    - En dry-run solo lee (si la BD existe); nunca crea ficheros ni escribe.
    - upsert() solo debe llamarse para acciones reales: 'created' o 'updated'.
    """

    DB_DIR  = ".script"
    DB_FILE = "tracker.db"

    _CREATE_SQL = """
        CREATE TABLE IF NOT EXISTS ficheros (
            source_path    TEXT PRIMARY KEY,
            source_hash    TEXT NOT NULL,
            dest_path      TEXT,
            created_at     TIMESTAMP,
            last_processed TIMESTAMP,
            action         TEXT
        );
    """

    def __init__(self, src_root: Path, dry_run: bool) -> None:
        self._dry_run = dry_run
        self._conn: sqlite3.Connection | None = None

        db_path = src_root / self.DB_DIR / self.DB_FILE

        if dry_run:
            # En dry-run solo abrimos si ya existe; si no, nos quedamos sin BD.
            if db_path.exists():
                self._conn = sqlite3.connect(str(db_path))
                logging.info("🔍 Tracker (solo lectura): %s", db_path)
            else:
                logging.info(
                    "🔍 Tracker: no existe BD — todos los ficheros se tratarán "
                    "como nuevos (dry-run)."
                )
        else:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not db_path.exists()
            self._conn = sqlite3.connect(str(db_path))
            self._conn.execute(self._CREATE_SQL)
            self._conn.commit()
            if is_new:
                logging.info("✚ Tracker creado: %s", db_path)
            else:
                logging.info("✓ Tracker cargado: %s", db_path)

    def get_record(self, source_path: Path) -> dict | None:
        """
        Devuelve el registro completo de source_path como dict, o None si no existe.
        Claves: source_hash, dest_path, created_at, last_processed, action.
        """
        if self._conn is None:
            return None
        row = self._conn.execute(
            """
            SELECT source_hash, dest_path, created_at, last_processed, action
            FROM ficheros
            WHERE source_path = ?
            """,
            (str(source_path),),
        ).fetchone()
        if row is None:
            return None
        return {
            "source_hash":    row[0],
            "dest_path":      row[1],
            "created_at":     row[2],
            "last_processed": row[3],
            "action":         row[4],
        }

    def get_hash(self, source_path: Path) -> str | None:
        """Devuelve solo el hash guardado para source_path, o None si no hay registro."""
        rec = self.get_record(source_path)
        return rec["source_hash"] if rec else None

    def upsert(
        self,
        source_path: Path,
        source_hash: str,
        dest_path: Path,
        action: str,
        now: str,
    ) -> None:
        """
        Inserta o actualiza el registro de un fichero.
        - created_at se fija solo en la inserción inicial; en updates no cambia.
        - last_processed se actualiza siempre.
        Solo llamar cuando action es 'created' o 'updated'.
        """
        if self._conn is None or self._dry_run:
            return
        self._conn.execute(
            """
            INSERT INTO ficheros
                (source_path, source_hash, dest_path, created_at, last_processed, action)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_path) DO UPDATE SET
                source_hash    = excluded.source_hash,
                dest_path      = excluded.dest_path,
                last_processed = excluded.last_processed,
                action         = excluded.action
            """,
            (
                str(source_path),
                source_hash,
                str(dest_path),
                now,   # created_at — solo se usa en INSERT, ignorado en UPDATE
                now,   # last_processed — siempre actualizado
                action,
            ),
        )
        self._conn.commit()

    def get_all_records(self) -> list[dict]:
        """Devuelve todos los registros de la BD como lista de dicts."""
        if self._conn is None:
            return []
        rows = self._conn.execute(
            "SELECT source_path, dest_path FROM ficheros"
        ).fetchall()
        return [{"source_path": r[0], "dest_path": r[1]} for r in rows]

    def delete(self, source_path: Path) -> None:
        """Elimina el registro de source_path de la BD."""
        if self._conn is None or self._dry_run:
            return
        self._conn.execute(
            "DELETE FROM ficheros WHERE source_path = ?",
            (str(source_path),),
        )
        self._conn.commit()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


# ─────────────────────────── utilidades ─────────────────────────────────────

def md5_of_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def relative_out_path(src_path: Path, src_root: Path, out_root: Path) -> Path:
    rel = src_path.relative_to(src_root)
    return out_root / rel.with_suffix(".md")


def cmd_available(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def _yaml_str(value: str) -> str:
    """Devuelve el valor como cadena YAML segura (entrecomillada si contiene caracteres especiales)."""
    needs_quotes = any(c in value for c in (':', '#', '[', ']', '{', '}', ',', '&', '*', '?', '|', '-', '<', '>', '=', '!', '%', '@', '`', '"', "'", '\n'))
    if needs_quotes:
        escaped = value.replace('"', '\\"')
        return f'"{escaped}"'
    return value


def build_frontmatter(
    src_path: Path,
    src_root: Path,
    created_at: str,
    updated_at: str,
) -> str:
    """
    Genera el bloque frontmatter YAML compatible con Obsidian.

    Campos:
        title   : nombre del fichero origen sin extensión
        source  : wikilink [[título]] al propio nodo (navegable en Obsidian)
        created : fecha ISO de la primera generación del .md
        updated : fecha ISO de la última actualización del .md
        tags    : [doc-sync, fmt/<extensión>]
    """
    title   = src_path.stem
    fmt_tag = f"fmt/{src_path.suffix.lstrip('.').lower()}"

    # Los wikilinks contienen '[' y ']' → siempre van entre comillas en YAML
    wikilink = f'"[[{title}]]"'

    lines = [
        "---",
        f"title: {_yaml_str(title)}",
        f"source: {wikilink}",
        f"created: {created_at}",
        f"updated: {updated_at}",
        f"tags:",
        f"  - doc-sync",
        f"  - {fmt_tag}",
        "---",
        "",
    ]
    return "\n".join(lines)


def split_frontmatter(text: str) -> tuple[str, str]:
    """Separa frontmatter YAML del cuerpo Markdown."""
    import re

    fm_match = re.match(r'^---\n.*?\n---\n', text, re.DOTALL)
    if fm_match:
        return fm_match.group(0), text[fm_match.end():]
    return "", text


def extract_wikilink_tokens(text: str) -> list[str]:
    """Extrae wikilinks [[...]] del cuerpo, sin duplicados y en orden."""
    import re

    _fm, body = split_frontmatter(text)
    tokens = re.findall(r'\[\[[^\]]+\]\]', body)
    return list(dict.fromkeys(tokens))


def preserve_existing_wikilinks(existing_text: str, new_text: str, own_title: str) -> str:
    """
    Reaplica en el nuevo contenido los wikilinks que ya existian en la version
    anterior del .md (cuando haya una coincidencia textual para el label).
    """
    import re

    old_links = extract_wikilink_tokens(existing_text)
    if not old_links:
        return new_text

    new_frontmatter, new_body = split_frontmatter(new_text)

    for token in old_links:
        match = re.fullmatch(r'\[\[([^|\]]+)(?:\|([^\]]+))?\]\]', token)
        if not match:
            continue

        target = match.group(1).strip()
        label = (match.group(2) or target).strip()

        if not label or label == own_title:
            continue
        if token in new_body:
            continue

        pattern = re.compile(
            r'(?<!\[\[)' + re.escape(label) + r'(?!\]\])'
        )
        if pattern.search(new_body):
            new_body = pattern.sub(token, new_body, count=1)

    return new_frontmatter + new_body


# ─────────────────────────── conversión ─────────────────────────────────────

def convert_markitdown(path: Path) -> str:
    """Convierte un fichero a Markdown usando MarkItDown."""
    from markitdown import MarkItDown
    md = MarkItDown(enable_plugins=False)
    result = md.convert(str(path))
    return result.text_content or ""


def convert_with_libreoffice(path: Path, target_format: str) -> Path | None:
    """
    Convierte un fichero al formato moderno equivalente usando LibreOffice headless.
    Devuelve la ruta al fichero convertido (en un directorio temporal) o None si falla.
    El llamador es responsable de borrar el directorio temporal.
    """
    tmpdir = Path(tempfile.mkdtemp())
    try:
        result = subprocess.run(
            [
                "libreoffice", "--headless", "--invisible",
                "--convert-to", target_format,
                "--outdir", str(tmpdir),
                str(path),
            ],
            capture_output=True,
            timeout=120,
        )
        if result.returncode != 0:
            logging.warning(
                "    LibreOffice error: %s",
                result.stderr.decode(errors="replace").strip(),
            )
            shutil.rmtree(tmpdir, ignore_errors=True)
            return None

        converted = list(tmpdir.glob(f"*.{target_format}"))
        if not converted:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return None

        return converted[0]

    except subprocess.TimeoutExpired:
        logging.warning("    LibreOffice timeout convirtiendo %s", path.name)
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None
    except Exception as e:
        logging.warning("    LibreOffice excepción: %s", e)
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None


def convert(src_path: Path, use_libreoffice: bool, lo_available: bool) -> tuple[str, str]:
    """
    Convierte src_path a Markdown.
    Devuelve (contenido_markdown, método_usado).
    """
    ext = src_path.suffix.lower()

    # ── Intento directo con MarkItDown ───────────────────────────────────────
    try:
        text = convert_markitdown(src_path)
        if text.strip():
            return text, "markitdown"
    except Exception as e:
        direct_error = str(e)
        logging.debug("    MarkItDown directo falló: %s", direct_error)
    else:
        direct_error = "sin contenido"

    # ── Fallback LibreOffice para formatos binarios antiguos ─────────────────
    if ext in LIBREOFFICE_TARGETS:
        if not use_libreoffice:
            return (
                f"[MarkItDown no soporta {ext} (formato binario antiguo). "
                f"Activa LibreOffice con --no-lo desactivado.]\n",
                "unsupported",
            )
        if not lo_available:
            return (
                f"[MarkItDown no soporta {ext} y LibreOffice no está instalado.]\n"
                f"Instálalo con:\n"
                f"  Ubuntu: sudo apt install libreoffice-nogui\n"
                f"  Arch:   sudo pacman -S libreoffice-still\n",
                "unsupported",
            )

        target_format = LIBREOFFICE_TARGETS[ext]
        logging.info("    ↳ fallback LibreOffice → convirtiendo a .%s ...", target_format)

        converted_path = convert_with_libreoffice(src_path, target_format)
        if converted_path:
            tmpdir = converted_path.parent
            try:
                text = convert_markitdown(converted_path)
                if text.strip():
                    return text, "libreoffice→markitdown"
            except Exception as e:
                logging.warning("    MarkItDown sobre convertido falló: %s", e)
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)

    # ── Sin resultado ────────────────────────────────────────────────────────
    return (
        f"[Sin contenido extraíble: {src_path.name}]\n"
        f"[Error MarkItDown: {direct_error}]\n",
        "failed",
    )


# ─────────────────────────── wikilinks (segunda pasada) ─────────────────────

def collect_vault_titles(out_root: Path) -> list[str]:
    """
    Devuelve una lista de títulos (stem) de todos los .md del vault,
    ordenados de mayor a menor longitud para que los títulos más largos
    tengan prioridad en el reemplazo (evita sustituir un subtítulo antes
    que el título completo que lo contiene).
    """
    titles = [p.stem for p in out_root.rglob("*.md")]
    return sorted(set(titles), key=len, reverse=True)


def load_index_link_map(out_root: Path) -> dict[str, str]:
    """
    Lee INDICE.md y construye un mapa {label: label} para wikilinks
    en formato Obsidian (sin rutas relativas).

    Soporta entradas del tipo:
      - [[Etiqueta]]
      - [[target|Etiqueta]]  (se normaliza a [[Etiqueta]])
      - [[Etiqueta]]
    """
    import re

    index_path = out_root / INDEX_FILENAME
    if not index_path.exists():
        return {}

    text = index_path.read_text(encoding="utf-8")
    pattern = re.compile(r"\[\[([^|\]]+)(?:\|([^\]]+))?\]\]")

    link_map: dict[str, str] = {}
    for target, label in pattern.findall(text):
        lbl = (label or Path(target).name).strip()
        if lbl:
            link_map[lbl] = lbl

    return link_map


def inject_wikilinks(text: str, link_map: dict[str, str], own_title: str) -> str:
    """
    Recorre el cuerpo de un .md e inserta [[título]] en la primera aparición
    de cada título de otro nodo del vault.

    Reglas:
    - Solo afecta al cuerpo (después del frontmatter ---...---).
    - No modifica texto dentro de bloques de código (``` o ~~~).
    - No enlaza el propio título del documento.
    - Solo la primera aparición de cada título recibe el wikilink.
    - La coincidencia es sensible a mayúsculas/minúsculas tal cual aparece.
    """
    import re

    # ── Separar frontmatter del cuerpo ───────────────────────────────────────
    fm_match = re.match(r'^---\n.*?\n---\n', text, re.DOTALL)
    if fm_match:
        frontmatter = fm_match.group(0)
        body = text[fm_match.end():]
    else:
        frontmatter = ""
        body = text

    # ── Dividir el cuerpo en segmentos: código vs. texto normal ─────────────
    # Los bloques de código (``` o ~~~) se dejan intactos.
    CODE_FENCE = re.compile(r'(```[^\n]*\n.*?```|~~~[^\n]*\n.*?~~~)', re.DOTALL)
    segments = CODE_FENCE.split(body)
    # split() con un grupo capturador alterna: [texto, bloque, texto, bloque, ...]

    titles = sorted(link_map.keys(), key=len, reverse=True)
    already_linked: set[str] = set()

    new_segments: list[str] = []
    for i, seg in enumerate(segments):
        # Los segmentos en posición impar son bloques de código → no tocar
        if i % 2 == 1:
            new_segments.append(seg)
            continue

        # ── Segmento de texto normal: buscar títulos del indice ──────────────
        for title in titles:
            if title == own_title:
                continue
            if title in already_linked:
                continue

            # Buscar coincidencia exacta como palabra/frase completa
            # (no sustituir si ya está dentro de un wikilink [[ ]])
            pattern = re.compile(
                r'(?<!\[\[)'          # no precedido de [[
                + re.escape(title) +
                r'(?!\]\])'           # no seguido de ]]
            )
            if pattern.search(seg):
                seg = pattern.sub(f"[[{title}]]", seg, count=1)
                already_linked.add(title)

        # Convertir enlaces Markdown [Texto](url) a wikilinks.
        # Si el texto existe en el indice, enlaza al target real; si no,
        # deja un wikilink pendiente [[Texto]] para crearlo mas adelante.
        def _md_link_to_wikilink(match: re.Match[str]) -> str:
            label = match.group(1).strip()
            if not label:
                return match.group(0)
            if label == own_title:
                return match.group(0)

            target = link_map.get(label)
            if target:
                return f"[[{label}]]"
            return f"[[{label}]]"

        seg = re.sub(r"(?<!!)\[([^\[\]]+)\]\(([^)]+)\)", _md_link_to_wikilink, seg)

        new_segments.append(seg)

    return frontmatter + "".join(new_segments)


def run_wikilink_pass(out_root: Path, dry_run: bool) -> int:
    """
    Segunda pasada: recorre todos los .md del vault e inyecta wikilinks
    cruzados. Devuelve el número de ficheros modificados.
    """
    link_map = load_index_link_map(out_root)
    if not link_map:
        # Fallback: si no hay indice, usar los titulos detectados en el vault.
        link_map = {title: title for title in collect_vault_titles(out_root)}

    if not link_map:
        return 0

    modified = 0
    index_path = out_root / INDEX_FILENAME
    for md_path in sorted(
        p for p in out_root.rglob("*.md") if p.resolve() != index_path.resolve()
    ):
        try:
            original = md_path.read_text(encoding="utf-8")
            updated  = inject_wikilinks(original, link_map, own_title=md_path.stem)
            if updated != original:
                if not dry_run:
                    md_path.write_text(updated, encoding="utf-8")
                modified += 1
        except Exception as e:
            logging.warning("  ⚠️  wikilinks: error en %s: %s", md_path.name, e)

    return modified


def build_index_file(out_root: Path, dry_run: bool) -> str:
    """
    Crea/actualiza un indice en la raiz de out_root con wikilinks a todos
    los .md del vault.

    Devuelve: 'created' | 'updated' | 'skipped' | 'dry-run:created' | 'dry-run:updated' | 'dry-run:skipped'
    """
    index_path = out_root / INDEX_FILENAME

    docs = sorted(p for p in out_root.rglob("*.md") if p.resolve() != index_path.resolve())

    now = datetime.now().isoformat(timespec="seconds")
    lines = [
        "---",
        "title: Indice",
        f"updated: {now}",
        "tags:",
        "  - doc-sync",
        "  - index",
        "---",
        "",
        "# Indice de documentacion",
        "",
    ]

    if docs:
        for md in docs:
            label = md.stem
            lines.append(f"- [[{label}]]")
    else:
        lines.append("_No hay documentos en el destino._")

    content = "\n".join(lines) + "\n"

    if index_path.exists():
        old = index_path.read_text(encoding="utf-8")
        action = "updated" if old != content else "skipped"
    else:
        action = "created"

    if dry_run:
        return f"dry-run:{action}"

    out_root.mkdir(parents=True, exist_ok=True)
    if action != "skipped":
        index_path.write_text(content, encoding="utf-8")

    return action


# ─────────────────────────── lógica principal ────────────────────────────────

def process_file(
    src_path: Path,
    src_root: Path,
    out_root: Path,
    tracker: Tracker,
    dry_run: bool,
    use_libreoffice: bool,
    lo_available: bool,
) -> str:
    out_path    = relative_out_path(src_path, src_root, out_root)
    current_md5 = md5_of_file(src_path)

    # Recuperar registro existente para comparar hash y preservar created_at
    record = tracker.get_record(src_path)

    # Comparar contra el hash almacenado en la BD
    if out_path.exists() and record and record["source_hash"] == current_md5:
        return "skipped"

    action = "created" if not out_path.exists() else "updated"
    if dry_run:
        return f"dry-run:{action}"

    existing_text = None
    if action == "updated" and out_path.exists():
        try:
            existing_text = out_path.read_text(encoding="utf-8")
        except Exception as e:
            logging.warning("    No se pudo leer .md anterior para preservar wikilinks: %s", e)

    now = datetime.now().isoformat(timespec="seconds")

    # created_at: preservar la fecha original si ya existía el registro
    created_at = record["created_at"] if record and record.get("created_at") else now
    updated_at = now

    content, _method = convert(src_path, use_libreoffice, lo_available)

    out_path.parent.mkdir(parents=True, exist_ok=True)

    frontmatter = build_frontmatter(src_path, src_root, created_at, updated_at)
    final_text = frontmatter + content
    if existing_text:
        final_text = preserve_existing_wikilinks(existing_text, final_text, own_title=src_path.stem)
    out_path.write_text(final_text, encoding="utf-8")

    # Registrar en la BD solo para acciones reales
    tracker.upsert(src_path, current_md5, out_path, action, now)

    return action


# ─────────────────────────── main ───────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sincroniza documentos con Markdown usando MarkItDown + fallback LibreOffice.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--src-dir",  required=True,
                        help="Directorio raíz con los documentos origen")
    parser.add_argument("--out-dir",  required=True,
                        help="Directorio espejo donde se guardarán los .md")
    parser.add_argument("--dry-run",  action="store_true",
                        help="Simula sin escribir nada")
    parser.add_argument("--verbose",  action="store_true",
                        help="Muestra también los ficheros omitidos")
    parser.add_argument("--ext",      default="",
                        help="Extensiones adicionales separadas por comas (ej: .pptx,.epub)")
    parser.add_argument("--no-lo",    action="store_true",
                        help="Desactiva el fallback de LibreOffice")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)

    # Verificar MarkItDown
    try:
        from markitdown import MarkItDown  # noqa: F401
    except ImportError:
        logging.error(
            "❌ MarkItDown no encontrado. Instálalo con:\n"
            "   pip3 install 'markitdown[all]' --break-system-packages"
        )
        sys.exit(1)

    src_root = Path(args.src_dir).expanduser().resolve()
    out_root = Path(args.out_dir).expanduser().resolve()

    if not src_root.exists():
        logging.error("❌ El directorio origen no existe: %s", src_root)
        sys.exit(1)

    use_libreoffice = not args.no_lo
    lo_available    = cmd_available("libreoffice")

    if use_libreoffice and not lo_available:
        logging.warning(
            "⚠️  LibreOffice no encontrado — los formatos binarios antiguos (.doc, .ppt, .xls)\n"
            "    no se podrán convertir. Instálalo con:\n"
            "      Ubuntu: sudo apt install libreoffice-nogui\n"
            "      Arch:   sudo pacman -S libreoffice-still"
        )

    if args.dry_run:
        logging.info("🔍 MODO DRY-RUN — no se escribirá nada.\n")

    # Extensiones activas
    active_extensions = set(DEFAULT_EXTENSIONS)
    if args.ext:
        extras = {
            e.strip() if e.startswith(".") else f".{e.strip()}"
            for e in args.ext.split(",")
        }
        active_extensions |= extras

    # Recoger ficheros (case-insensitive)
    all_files = []
    for ext in active_extensions:
        all_files += list(src_root.rglob(f"*{ext}"))
        all_files += list(src_root.rglob(f"*{ext.upper()}"))
    all_files = sorted({p.resolve() for p in all_files})

    if not all_files:
        logging.info("No se encontraron ficheros soportados en %s", src_root)
        return

    # Inicializar tracker
    tracker = Tracker(src_root, dry_run=args.dry_run)
    logging.info("")

    # ── Purgar ficheros borrados ─────────────────────────────────────────────
    # Compara todos los registros de la BD con el sistema de ficheros real.
    # Si el origen ya no existe, borra el .md espejo y elimina el registro.
    deleted_count = 0
    for rec in tracker.get_all_records():
        src_gone = Path(rec["source_path"])
        if not src_gone.exists():
            dest = Path(rec["dest_path"]) if rec["dest_path"] else None
            if not args.dry_run:
                if dest and dest.exists():
                    dest.unlink()
                tracker.delete(src_gone)
            label = "(dry-run) " if args.dry_run else ""
            logging.info("  🗑  %sborrado         %s", label, src_gone.name)
            deleted_count += 1

    if deleted_count:
        logging.info("")

    counts = {"created": 0, "updated": 0, "skipped": 0, "error": 0}
    icons  = {"created": "✚", "updated": "↻", "skipped": "✓"}

    try:
        for src_path in all_files:
            try:
                status = process_file(
                    src_path, src_root, out_root,
                    tracker, args.dry_run, use_libreoffice, lo_available,
                )
            except Exception as exc:
                logging.error("❌ Error procesando %s: %s", src_path.name, exc)
                counts["error"] += 1
                continue

            base = status.replace("dry-run:", "")
            counts[base] = counts.get(base, 0) + 1
            rel = src_path.relative_to(src_root)

            if base == "skipped":
                if args.verbose:
                    logging.info("  %s  (al día)      %s", icons[base], rel)
            else:
                label = "creado     " if base == "created" else "actualizado"
                logging.info("  %s  %s  %s", icons[base], label, rel)

    finally:
        tracker.close()

    logging.info(
        "\n─── Resumen ────────────────────────────────────────\n"
        "  Creados:      %d\n"
        "  Actualizados: %d\n"
        "  Sin cambios:  %d\n"
        "  Borrados:     %d\n"
        "  Errores:      %d\n"
        "────────────────────────────────────────────────────",
        counts["created"], counts["updated"], counts["skipped"],
        deleted_count, counts["error"],
    )

    # ── Indice global en la raiz del destino ─────────────────────────────────
    logging.info("\n📚 Generando indice global...")
    index_status = build_index_file(out_root, dry_run=args.dry_run)
    index_base = index_status.replace("dry-run:", "")
    index_dry = " (dry-run, sin escritura)" if index_status.startswith("dry-run:") else ""
    if index_base == "created":
        logging.info("   ✚ Indice creado: %s%s", out_root / INDEX_FILENAME, index_dry)
    elif index_base == "updated":
        logging.info("   ↻ Indice actualizado: %s%s", out_root / INDEX_FILENAME, index_dry)
    else:
        logging.info("   ✓ Indice sin cambios: %s%s", out_root / INDEX_FILENAME, index_dry)

    # ── Segunda pasada: wikilinks cruzados ───────────────────────────────────
    logging.info("\n🔗 Segunda pasada: inyectando wikilinks cruzados...")
    wl_modified = run_wikilink_pass(out_root, dry_run=args.dry_run)
    dry_label = " (dry-run, sin escritura)" if args.dry_run else ""
    logging.info("   Ficheros con wikilinks nuevos: %d%s", wl_modified, dry_label)


if __name__ == "__main__":
    main()

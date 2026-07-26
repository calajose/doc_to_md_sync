#!/usr/bin/env python3
"""
doc_to_md_sync.py  v2.1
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
  - Registra source_path, source_hash, dest_path, last_processed y action
    para cada fichero procesado (solo cuando hay acción real: created/updated).
  - En --dry-run no se escribe en la BD.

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
import hashlib
import logging
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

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


# ─────────────────────────── tracker sqlite ─────────────────────────────────

class Tracker:
    """
    Gestiona el fichero SQLite de seguimiento ubicado en:
        {src_root}/.script/tracker.db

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
                logging.info("🔍 Tracker: no existe BD — todos los ficheros se tratarán como nuevos (dry-run).")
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

    def get_hash(self, source_path: Path) -> str | None:
        """Devuelve el hash guardado para source_path, o None si no hay registro."""
        if self._conn is None:
            return None
        row = self._conn.execute(
            "SELECT source_hash FROM ficheros WHERE source_path = ?",
            (str(source_path),),
        ).fetchone()
        return row[0] if row else None

    def upsert(
        self,
        source_path: Path,
        source_hash: str,
        dest_path: Path,
        action: str,
    ) -> None:
        """
        Inserta o actualiza el registro de un fichero.
        Solo llamar cuando action es 'created' o 'updated'.
        """
        if self._conn is None or self._dry_run:
            return
        self._conn.execute(
            """
            INSERT INTO ficheros (source_path, source_hash, dest_path, last_processed, action)
            VALUES (?, ?, ?, ?, ?)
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
                datetime.now().isoformat(),
                action,
            ),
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

    # Comparar contra el hash almacenado en la BD
    if out_path.exists() and tracker.get_hash(src_path) == current_md5:
        return "skipped"

    action = "created" if not out_path.exists() else "updated"
    if dry_run:
        return f"dry-run:{action}"

    content, method = convert(src_path, use_libreoffice, lo_available)

    out_path.parent.mkdir(parents=True, exist_ok=True)

    header = (
        f"<!-- fuente: {src_path} -->\n"
        f"<!-- formato: {src_path.suffix.lower()} -->\n"
        f"<!-- conversión: {method} -->\n"
        f"<!-- md5: {current_md5} -->\n\n"
    )
    out_path.write_text(header + content, encoding="utf-8")

    # Registrar en la BD solo para acciones reales
    tracker.upsert(src_path, current_md5, out_path, action)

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
        "  Errores:      %d\n"
        "────────────────────────────────────────────────────",
        counts["created"], counts["updated"], counts["skipped"], counts["error"],
    )


if __name__ == "__main__":
    main()

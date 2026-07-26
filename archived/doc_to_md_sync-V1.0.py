#!/usr/bin/env python3
"""
doc_to_md_sync.py
-----------------
Sincroniza un directorio de documentos (Windows/WSL) con un directorio espejo
de ficheros Markdown (Ubuntu/WSL), preservando la estructura de subdirectorios.

Utiliza MarkItDown (Microsoft) como motor de conversión, lo que permite
manejar de forma unificada: PDF, DOCX, DOC, PPTX, XLSX, HTML, imágenes,
TXT, CSV, JSON, XML, EPub, ZIP y más.

Para cada fichero encontrado recursivamente:
  - Si no existe el .md espejo → lo crea.
  - Si existe pero el fichero origen ha cambiado (hash MD5 distinto) → lo actualiza.
  - Si ya está al día → lo omite.

Uso:
    python3 doc_to_md_sync.py --src-dir /mnt/c/Users/TuUsuario/SAP_docs \\
                              --out-dir ~/opencode-notes/SAP

Dependencias:
    pip3 install 'markitdown[all]' --break-system-packages

Opciones:
    --dry-run    Muestra qué haría sin escribir nada.
    --verbose    Muestra también los ficheros omitidos por estar al día.
    --ext        Extensiones adicionales a incluir, separadas por comas.
                 Ejemplo: --ext .pptx,.xlsx,.epub
"""

import argparse
import hashlib
import logging
import sys
from pathlib import Path

# Extensiones procesadas por defecto
DEFAULT_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xlsx", ".xls",
    ".txt", ".html", ".htm", ".xhtml", ".csv", ".json",
    ".xml", ".epub", ".zip",
    ".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".webp",
}


# ─────────────────────────── utilidades ─────────────────────────────────────

def md5_of_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_file(out_path: Path) -> Path:
    """Fichero oculto que guarda el MD5 del fichero origen."""
    return out_path.parent / f".{out_path.stem}.src.md5"


def saved_hash(out_path: Path) -> str | None:
    hf = hash_file(out_path)
    if hf.exists():
        return hf.read_text().strip()
    return None


def save_hash(out_path: Path, md5: str) -> None:
    hash_file(out_path).write_text(md5 + "\n")


def relative_out_path(src_path: Path, src_root: Path, out_root: Path) -> Path:
    rel = src_path.relative_to(src_root)
    return out_root / rel.with_suffix(".md")


# ─────────────────────────── conversión ─────────────────────────────────────

def convert_with_markitdown(src_path: Path) -> str:
    """Convierte un fichero a Markdown usando MarkItDown."""
    from markitdown import MarkItDown
    md = MarkItDown(enable_plugins=False)
    result = md.convert(str(src_path))
    return result.text_content or ""


# ─────────────────────────── lógica principal ────────────────────────────────

def process_file(
    src_path: Path,
    src_root: Path,
    out_root: Path,
    dry_run: bool,
) -> str:
    out_path    = relative_out_path(src_path, src_root, out_root)
    current_md5 = md5_of_file(src_path)

    if out_path.exists() and saved_hash(out_path) == current_md5:
        return "skipped"

    action = "created" if not out_path.exists() else "updated"
    if dry_run:
        return f"dry-run:{action}"

    try:
        content = convert_with_markitdown(src_path)
    except Exception as e:
        content = f"[Error convirtiendo {src_path.name}]: {e}\n"
        logging.warning("    ⚠️  %s", e)

    if not content.strip():
        content = f"[Sin contenido extraíble: {src_path.name}]\n"

    out_path.parent.mkdir(parents=True, exist_ok=True)

    header = (
        f"<!-- fuente: {src_path} -->\n"
        f"<!-- formato: {src_path.suffix.lower()} -->\n"
        f"<!-- md5: {current_md5} -->\n\n"
    )
    out_path.write_text(header + content, encoding="utf-8")
    save_hash(out_path, current_md5)

    return action


# ─────────────────────────── main ───────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sincroniza documentos con ficheros Markdown usando MarkItDown.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--src-dir", required=True,
                        help="Directorio raíz con los documentos origen")
    parser.add_argument("--out-dir", required=True,
                        help="Directorio espejo donde se guardarán los Markdown")
    parser.add_argument("--dry-run", action="store_true",
                        help="Simula sin escribir nada")
    parser.add_argument("--verbose", action="store_true",
                        help="Muestra también los ficheros omitidos")
    parser.add_argument("--ext", default="",
                        help="Extensiones adicionales separadas por comas (ej: .pptx,.epub)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)

    # Verificar MarkItDown disponible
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

    # Extensiones activas
    active_extensions = set(DEFAULT_EXTENSIONS)
    if args.ext:
        extras = {e.strip() if e.startswith(".") else f".{e.strip()}"
                  for e in args.ext.split(",")}
        active_extensions |= extras

    if args.dry_run:
        logging.info("🔍 MODO DRY-RUN — no se escribirá nada.\n")

    # Recoger ficheros (case-insensitive)
    all_files = []
    for ext in active_extensions:
        all_files += list(src_root.rglob(f"*{ext}"))
        all_files += list(src_root.rglob(f"*{ext.upper()}"))
    all_files = sorted({p.resolve() for p in all_files})

    if not all_files:
        logging.info("No se encontraron ficheros soportados en %s", src_root)
        return

    counts = {"created": 0, "updated": 0, "skipped": 0, "error": 0}
    icons  = {"created": "✚", "updated": "↻", "skipped": "✓"}

    for src_path in all_files:
        try:
            status = process_file(src_path, src_root, out_root, args.dry_run)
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

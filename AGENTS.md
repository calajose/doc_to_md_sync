# AGENTS.md

## Qué es esto
Herramienta CLI de un solo fichero Python que sincroniza un directorio de documentos (PDF, DOCX, etc.) con un espejo en Markdown. Diseñada para vaults de Obsidian y bases de conocimiento de IA (OpenCode).

## Versión activa
`doc_to_md_sync.py` es la versión actual. Las versiones anteriores se encuentran en la carpeta `archived/` — no editarlas.

## Dependencias
- **MarkItDown** (obligatorio): `pip3 install 'markitdown[all]' --break-system-packages`
- **LibreOffice headless** (opcional, para .doc/.ppt/.xls antiguos): `sudo apt install libreoffice-nogui`

## Ejecución
```bash
python3 doc_to_md_sync.py --src-dir <origen> --out-dir <destino>
python3 doc_to_md_sync.py --src-dir <origen> --out-dir <destino> --dry-run  # vista previa
```

## Internos clave
- Tracker SQLite en `{src-dir}/.script/tracker.db` — sincronización incremental por hashes MD5
- La salida incluye frontmatter YAML para Obsidian, `INDICE.md` auto-generado y wikilinks cruzados
- `--no-lo` desactiva el fallback de LibreOffice; `--ext` añade extensiones adicionales

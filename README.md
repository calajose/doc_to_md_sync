# doc_to_md_sync
 
 Sincroniza un directorio de documentos (Windows/WSL) con un directorio espejo de ficheros **Markdown**, preservando la estructura de subdirectorios. Diseñado para alimentar bases de conocimiento de herramientas de IA como [OpenCode](https://github.com/opencode-ai/opencode) y vaults de **Obsidian**.
 
 | Motor | Rol |
 |---|---|
 | [MarkItDown](https://github.com/microsoft/markitdown) (Microsoft) | Conversión principal |
 | [LibreOffice](https://www.libreoffice.org/) headless | Fallback para formatos binarios antiguos |
 | SQLite (stdlib) | Seguimiento incremental |
 
 ---
 
 ## Versiones
 
 | Fichero | Versión | Descripción |
 |---|---|---|
 | `doc_to_md_sync-V1.0.py` | v1.0 | Solo MarkItDown, sin LibreOffice ni BD |
 | `doc_to_md_sync -v2,0.py` | v2.0 | Añade fallback LibreOffice |
 | `doc_to_md_sync-v2.1.py` | v2.1 | Sustituye ficheros `.md5` por SQLite |
 | `doc_to_md_sync.py` | v2.2 | Frontmatter YAML Obsidian + índice global + wikilinks cruzados + preservación de wikilinks existentes + purga de borrados |
 
 **La versión activa recomendada es `doc_to_md_sync.py`.**
 
 ---
 
 ## Formatos soportados
 
 | Formato | Extensiones | Motor |
 |---|---|---|
 | PDF | `.pdf` | MarkItDown |
 | Word moderno | `.docx` | MarkItDown |
 | Word antiguo (97-2003) | `.doc`, `.dot` | LibreOffice → MarkItDown |
 | PowerPoint moderno | `.pptx` | MarkItDown |
 | PowerPoint antiguo (97-2003) | `.ppt`, `.pot` | LibreOffice → MarkItDown |
 | Excel moderno | `.xlsx` | MarkItDown |
 | Excel antiguo (97-2003) | `.xls`, `.xlt` | LibreOffice → MarkItDown |
 | HTML / Web | `.html`, `.htm`, `.xhtml` | MarkItDown |
 | Texto plano | `.txt`, `.csv`, `.json`, `.xml` | MarkItDown |
 | Imágenes (OCR) | `.jpg`, `.jpeg`, `.png`, `.bmp`, `.gif`, `.tiff`, `.webp` | MarkItDown |
 | Libros electrónicos | `.epub` | MarkItDown |
 | Archivos comprimidos | `.zip` | MarkItDown |
 
 ---
 
 ## Instalación
 
 ### MarkItDown (obligatorio)
 
 ```bash
 pip3 install 'markitdown[all]' --break-system-packages
 ```
 
 ### LibreOffice headless (recomendado, para formatos binarios antiguos)
 
 ```bash
 # Ubuntu / WSL
 sudo apt install libreoffice-nogui
 
 # CachyOS / Arch
 sudo pacman -S libreoffice-still
 ```
 
 ### Verificar
 
 ```bash
 markitdown tu_fichero.pdf
 libreoffice --headless --version
 ```
 
 ---
 
 ## Uso
 
 ### Sincronización básica
 
 ```bash
 python3 doc_to_md_sync.py \
   --src-dir /mnt/c/Users/TuUsuario/SAP_docs \
   --out-dir ~/vault/SAP
 ```
 
 ### Simulación previa sin escribir nada
 
 ```bash
 python3 doc_to_md_sync.py \
   --src-dir /mnt/c/Users/TuUsuario/SAP_docs \
   --out-dir ~/vault/SAP \
   --dry-run
 ```
 
 ### Ver también los ficheros ya al día
 
 ```bash
 python3 doc_to_md_sync.py \
   --src-dir /mnt/c/Users/TuUsuario/SAP_docs \
   --out-dir ~/vault/SAP \
   --verbose
 ```
 
 ### Añadir extensiones extra
 
 ```bash
 python3 doc_to_md_sync.py \
   --src-dir /mnt/c/Users/TuUsuario/SAP_docs \
   --out-dir ~/vault/SAP \
   --ext .odt,.odp
 ```
 
 ### Desactivar fallback LibreOffice
 
 ```bash
 python3 doc_to_md_sync.py \
   --src-dir /mnt/c/Users/TuUsuario/SAP_docs \
   --out-dir ~/vault/SAP \
   --no-lo
 ```
 
 ---
 
 ## Opciones
 
 | Opción | Descripción |
 |---|---|
 | `--src-dir` | Directorio raíz con los documentos origen (obligatorio) |
 | `--out-dir` | Directorio espejo donde se guardarán los `.md` (obligatorio) |
 | `--dry-run` | Simula la ejecución sin escribir ningún fichero ni en la BD |
 | `--verbose` | Muestra también los ficheros omitidos por estar al día |
 | `--ext` | Extensiones adicionales separadas por comas (ej: `.odt,.odp`) |
 | `--no-lo` | Desactiva el fallback de LibreOffice |
 
 ---
 
 ## Cómo funciona
 
 ### Flujo general por ejecución
 
 ```
 1. Inicializar tracker (SQLite)
 2. Purgar ficheros borrados
 3. Descubrir ficheros en --src-dir
 4. Para cada fichero → convertir si ha cambiado
 5. Generar/actualizar INDICE.md en la raíz de --out-dir
 6. Segunda pasada: inyectar wikilinks cruzados en todo el vault usando el índice
 ```
 
 ### 1. Tracker SQLite
 
 El seguimiento incremental se gestiona con una base de datos SQLite en:
 
 ```
 {src-dir}/.script/tracker.db
 ```
 
 Schema:
 
 ```sql
 CREATE TABLE ficheros (
     source_path    TEXT PRIMARY KEY,
     source_hash    TEXT NOT NULL,
     dest_path      TEXT,
     created_at     TIMESTAMP,   -- fijado la primera vez, nunca cambia
     last_processed TIMESTAMP,   -- actualizado en cada acción real
     action         TEXT         -- 'created' | 'updated'
 );
 ```
 
 - Si la BD no existe se crea automáticamente al arrancar.
 - Solo se escribe en la BD cuando hay una acción real (`created` o `updated`). Los ficheros sin cambios (`skipped`) no generan ningún registro.
 - En `--dry-run` la BD se abre en lectura si existe; no se crea ni se modifica.
 
 ### 2. Purga de ficheros borrados
 
 Antes de procesar los ficheros nuevos, el script compara todos los registros de la BD con el sistema de ficheros real. Si un fichero origen ya no existe:
 
 - Se borra el `.md` espejo (si existe en disco).
 - Se elimina el registro de la BD.
 - Se reporta como `🗑 borrado`.
 
 En `--dry-run` se informa de qué se borraría sin ejecutar ninguna acción.
 
 ### 3. Conversión incremental
 
 Para cada fichero encontrado en `--src-dir`:
 
 1. Calcula el hash **MD5** del fichero origen.
 2. Consulta la BD: si el `.md` espejo existe y el hash coincide → `skipped`.
 3. Si no existe el `.md` o el hash ha cambiado → convierte.
 4. Guarda el nuevo registro en la BD con `created_at` (primera vez) o actualiza `last_processed`.
 
 #### Flujo de conversión
 
 ```
 fichero origen
       │
       ▼
  MarkItDown ──── OK ──────────────────→ .md
       │
     falla
       │
       ▼
  ¿formato binario antiguo?
       │
      SÍ
       │
       ▼
  LibreOffice headless
  (.doc→.docx / .ppt→.pptx / .xls→.xlsx)
       │
       ▼
  MarkItDown ──── OK ──────────────────→ .md
       │
     falla
       │
       ▼
  [Sin contenido extraíble: nombre.ext]  → .md con mensaje de error
 ```
 
 ### 4. Frontmatter YAML para Obsidian
 
 Cada `.md` generado incluye un frontmatter YAML compatible con Obsidian:
 
 ```yaml
 ---
 title: Manual de Configuración FI
 source: "[[Manual de Configuración FI]]"
 created: 2026-05-23T10:00:00
 updated: 2026-05-23T12:30:00
 tags:
   - doc-sync
   - fmt/pdf
 ---
 ```
 
 | Campo | Contenido |
 |---|---|
 | `title` | Nombre del fichero origen sin extensión |
 | `source` | Wikilink `[[título]]` al propio nodo (navegable en Obsidian) |
 | `created` | Fecha ISO de la primera generación del `.md` (no cambia en actualizaciones) |
 | `updated` | Fecha ISO de la última actualización del `.md` |
 | `tags` | `doc-sync` (fijo) + `fmt/<extensión>` (ej: `fmt/pdf`, `fmt/docx`) |
 
 ### 5. Índice global (`INDICE.md`)
 
 Antes de la segunda pasada, el script crea/actualiza un fichero `INDICE.md` en la raíz de `--out-dir` con wikilinks a todos los `.md` del vault:
 
 - Una entrada por documento con formato Obsidian estándar: `[[Título]]` (sin rutas relativas).
 - Excluye el propio `INDICE.md` para evitar autoenlace.
 - En `--dry-run` informa si se crearía/actualizaría, pero no escribe.
 
 Ejemplo de entrada:
 
 ```md
 - [[Manual_Configuracion]]
 ```
 
 ### 6. Segunda pasada: wikilinks cruzados
 
 Al final de cada ejecución, el script recorre **todos los `.md` del vault** e inyecta wikilinks cruzados:
 
 - Usa `INDICE.md` como fuente principal de destinos enlazables.
 - Para cada `.md`, busca en el cuerpo (no en el frontmatter ni en bloques de código) la primera aparición exacta de cada etiqueta ajena del índice.
 - Si la etiqueta existe en el índice, enlaza en formato Obsidian estándar `[[Etiqueta]]`.
 - Si detecta un enlace Markdown `[Texto](url)` y `Texto` no existe en índice, lo transforma en `[[Texto]]` como enlace pendiente para resolver más adelante.
 - El propio título del documento nunca se autoenlaza.
 - Solo reescribe los ficheros que efectivamente cambian.
 
 Además, cuando un fichero se actualiza por cambio en origen, el script intenta **preservar los wikilinks ya existentes** del `.md` anterior (reaplicándolos sobre el nuevo contenido cuando encuentra la misma etiqueta en texto plano).
 
 ---
 
 ## Comportamiento ante escenarios especiales
 
 ### BD perdida pero `.md` ya existentes
 
 Si se elimina la BD (o es la primera ejecución con `.md` preexistentes sin BD), el script no tiene forma de saber si los ficheros origen han cambiado. En ese caso:
 
 - Todos los ficheros se **reconvierten** (se reportan como `updated`).
 - Los `.md` se sobreescriben con el frontmatter YAML actualizado (intentando mantener los wikilinks existentes cuando es posible).
 - La BD se repuebla completamente.
 - Las siguientes ejecuciones vuelven a funcionar de forma incremental.
 
 Es un coste puntual, no un bucle infinito.
 
 ### Ficheros que no producen texto
 
 Si ningún motor logra extraer contenido, el `.md` generado incluye un mensaje descriptivo en lugar de fallar silenciosamente:
 
 ```
 [Sin contenido extraíble: nombre.ext]
 [Error MarkItDown: <mensaje>]
 ```
 
 ---
 
 ## Automatización con cron (WSL)
 
 ```bash
 crontab -e
 # Sincronizar cada día a las 8:00
 0 8 * * * python3 ~/scripts/doc_to_md_sync.py --src-dir /mnt/c/Users/TuUsuario/SAP_docs --out-dir ~/vault/SAP
 ```
 
 ---
 
 ## Salida de ejemplo
 
 ```
 ✓ Tracker cargado: /mnt/c/Users/TuUsuario/SAP_docs/.script/tracker.db
 
   🗑  borrado         Modulo_Obsoleto.pdf
   🗑  borrado         Manual_Antiguo.docx
 
   ✚  creado      FI_Configuration_Guide.pdf
   ✚  creado      ABAP_Reference.docx
   ↻  actualizado MM_Module_Overview.doc
     ↳ fallback LibreOffice → convirtiendo a .docx ...
   ✓  (al día)    SD_Config.pdf
 
 ─── Resumen ────────────────────────────────────────
   Creados:      2
   Actualizados: 1
   Sin cambios:  1
   Borrados:     2
   Errores:      0
 ────────────────────────────────────────────────────
 
 📚 Generando indice global...
    ↻ Indice actualizado: /home/usuario/vault/SAP/INDICE.md
 
 🔗 Segunda pasada: inyectando wikilinks cruzados...
    Ficheros con wikilinks nuevos: 8
 ```
 
 ---
 
 ## Notas
 
 - El fallback de LibreOffice usa un directorio temporal que se borra automáticamente tras cada conversión.
 - LibreOffice puede tardar varios segundos por fichero en formatos binarios antiguos. Para directorios grandes con muchos `.doc`/`.ppt`, la primera ejecución puede ser lenta.
 - El script es idempotente: relanzarlo varias veces no modifica ficheros ya procesados si no han cambiado.
 - Los wikilinks cruzados se regeneran en cada ejecución sobre todo el vault y priorizan los destinos declarados en `INDICE.md`.


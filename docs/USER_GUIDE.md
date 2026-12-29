# Посібник користувача `photo-agent` (Milestone 1.2)

Ця інструкція пояснює **кожен крок з нуля**: від підготовки комп'ютера й безпечного встановлення інструментів до щоденної організації фото й відео, локального AI-фільтра (`Ollama`) та інтерактивного помічника `photo-agent chat`.

Програма створена для максимального захисту ваших медіафайлів: вона **ніколи не видаляє** фото з вашого головного архіву (`--library`), спочатку показує план дій (`DryRunPlan`) і запитує підтвердження, а після будь-якого збою безпечно відновлює стан (`reconcile`).

---

## 1. Підготовка комп'ютера та перший запуск

> [!WARNING]
> **Правила безпеки при встановленні (Supply-Chain Protection):**
> Встановлюйте сторонні програми **тільки з офіційних джерел** (`https://brew.sh`, `https://docs.astral.sh/uv/`, `https://ollama.com`).
> **Ніколи** не запускайте неперевірені команди `curl | sh` із рекламних сайтів, не підключайте сторонні `brew tap` (перевірте, що `brew tap` не містить неперевірених репозиторіїв) та не завантажуйте неперевірені моделі (`user/model`). Для захисту від відомих вразливостей встановлюйте **`ExifTool >= 13.68`** (`CVE-2026-151084`) та **`Ollama >= 0.17.1+`**.
>
> Після встановлення перевірте походження бінарників і моделі:
> - `which exiftool ffmpeg uv && codesign -dv $(which exiftool) && shasum -a 256 $(which exiftool)`
> - `lsof -nP -iTCP:11434 -sTCP:LISTEN` (має слухати виключно `127.0.0.1`)
> - `ollama show gemma3:4b --modelfile` (чистий digest без інʼєктованих `SYSTEM`-промптів; модель поширюється за Gemma Terms of Use)

### Крок 1. Встановіть системні утиліти (`exiftool`, `ffmpeg`, `uv`)

#### Для macOS (через офіційний Homebrew `homebrew/core`):
1. Відкрийте **Terminal** (`Cmd + Пробіл` -> введіть `Terminal` -> `Enter`).
2. Якщо у вас ще немає менеджера пакетів Homebrew, встановіть його з офіційного сайту `https://brew.sh`, а далі виконайте:
```bash
brew install exiftool ffmpeg uv
```
Перевірте встановлення:
```bash
exiftool -ver
ffmpeg -version | head -n 1
uv --version
```

#### Для Linux (Ubuntu / Debian):
```bash
sudo apt-get update && sudo apt-get install -y libimage-exiftool-perl ffmpeg
```
Встановіть `uv` з офіційної інструкції `https://docs.astral.sh/uv/`.

### Крок 2. (За бажанням) Встановіть локальний AI (`Ollama`) для розумного відбору M1.2
AI-функції M1.2 (розпізнавання скріншотів/чеків/`photo_of_screen`, вибір найкращого кадру в серії, оцінка невдалого кадрування, визначення пори доби для файлів без дати й чат `photo-agent chat`) працюють **повністю офлайн** на вашому комп'ютері через `Ollama` (`127.0.0.1:11434`).

1. Завантажте офіційний інсталятор `Ollama` (>= `0.17.1+`) із `https://ollama.com`.
2. Завантажте рекомендовану базову мультимодель (перевірену на Mac із 8 GB пам'яті):
```bash
ollama pull gemma3:4b
```
3. Переконайтеся, що Ollama слухає **лише локально** (`127.0.0.1:11434`):
```bash
lsof -nP -iTCP:11434 -sTCP:LISTEN
```
*(Якщо Ollama вимкнена, команди `index`, `ingest` і `apply` все одно працюватимуть у детермінованому режимі — винятки без VLM безпечно пропускаються, або можна явно передати `PLA_VLM_ENABLED=0`.)*

### Крок 3. Встановіть `photo-agent` із перевіреного lockfile
Перейдіть у папку проєкту та виконайте синхронізацію строго за зафіксованим `uv.lock`:
```bash
cd /шлях/до/photo-library-agent
uv sync --locked
```
*(За бажанням установіть коротку глобальну команду `photo-agent`, щоб викликати її з будь-якої папки:)*
```bash
uv tool install .
photo-agent --help
```
Якщо ви не встановлювали глобально через `uv tool install .`, додавайте `uv run ` перед командою (наприклад, `uv run photo-agent --help`).

---

## 2. Ваші папки та одноразове налаштування профілю (`setup`)

Програма розділяє простір на дві ваші папки й автоматичну службову базу:
1. **`--library` (`PhotoLibrary`)** — ваш головний чистий архів (`Рік/Місяць/День/`). Сюди переїжджають уже перевірені фото й відео; нічого не перезаписується й не видаляється.
2. **`--incoming` (`NewPhotos`)** — робоча папка для нових надходжень та перевірки (`_inbox/`, `_needs_date/`, `_review/`, `.tmp_staging/`).
3. **`data_dir` (автоматично прихована)** — база `library.db` і `.agent.lock`. Програма сама зберігає її окремо в системній папці додатків:
   - macOS: `~/Library/Application Support/photo-library-agent/libraries/<назва>-<хеш>/`
   - Linux: `~/.local/share/photo-library-agent/libraries/<назва>-<хеш>/`
   *(За потреби можна змінити прапором `--data-dir` або змінною `PLA_DATA_DIR`.)*

### Налаштуйте робочий профіль один раз (`photo-agent setup`)
```bash
photo-agent setup \
  --library ~/Pictures/PhotoLibrary \
  --incoming ~/Pictures/NewPhotos \
  --tz +02:00
```
Це збереже конфігурацію у `~/.config/photo-library-agent/profile.json` (або в `$XDG_CONFIG_HOME/photo-library-agent/profile.json`, або за прапором `--profile`).

Перевірити активні налаштування без змін на диску:
```bash
photo-agent config show
# або JSON для скриптів:
photo-agent config show --json
```

> [!IMPORTANT]
> **Правила безпеки папок:**
> - `--library` і `--incoming` не можуть збігатися або бути вкладеними одна в одну.
> - Програма відмовляється працювати з символічними посиланнями (symlinks) на кореневі папки чи на `profile.json`.
> - Наявна папка `NewPhotos` не має бути всередині iCloud/Google Photos автосинхронізації, щоб проміжні карантинні файли (`_review/`) не потрапляли у хмарну галерею.

---

## 3. Що лежить всередині `NewPhotos` (`--incoming`) та `PhotoLibrary` (`--library`)

### У робочій папці `NewPhotos` (`--incoming`):
- **`_inbox/`** — сюди ви складаєте нові фото/відео перед запуском `ingest`. Можна класти цілі підпапки (назва підпапки використовується для групування подій і підказок дат).
- **`_needs_date/`** — файли, де дату зйомки не вдалося визначити автоматично (або де виявлено аномалію на кшталт `pre_1995`, фальшивої `1970-01-01` чи часової зони). Вирішуються командою `needs-date resolve`.
- **`_review/`** — автоматично ізольовані файли, щоб не засмічувати головну бібліотеку:
  - `_review/duplicates/` — точні (SHA-256 / pixel-hash) або `RAW+JPEG` дублікати з архівом чи поточною чергою.
  - `_review/variants/` — редаговані/перезбережені копії (`phash_dct64_v1`), Live Photo `.mov` та парні `RAW` файли (`RAW+JPEG/HEIC`).
  - `_review/bursts/` — другорядні кадри серійної зйомки (залишається один найкращий `keeper`, решта переноситься у `_review/bursts/`).
  - `_review/screenshots/` — скріншоти, фото екрану (`photo_of_screen`), чеки, скани документів, меми.
  - `_review/low_quality/` — сильне розмиття (`blur`), критичний пересвіт/чорний кадр (`exposure`) або випадковий кадр (`bad_framing`; діє виняток `DEC-049`: для `RAW` перевірка `blur`/`exposure` виконується лише за наявності прев'ю `>= 1024px`).
  - `_review/corrupted/` — биті файли або зіпсовані `.xmp` sidecar-и.
  - `_review/unsupported/` — непідтримувані формати файлів.
- **`.tmp_staging/`** — тимчасова папка атомарного запису метаданих (прибирається програмою автоматично).

### У головній бібліотеці `PhotoLibrary` (`--library`):
- Точна дата: `YYYY/MM <Назва місяця>/YYYY-MM-DD/YYYY-MM-DD (HH-MM-SS).ext` (або `_01`, `_02` при збігу секунди).
- Орієнтовна дата (`day_approx`): записується у папку вказаної дати `YYYY/MM <Назва місяця>/YYYY-MM-DD/` із синтетичним часом у межах визначеного VLM/FFmpeg часу доби (`morning`/`midday`/`sunset`/`evening`/`night`).
- Місячна або річна приблизна дата (`month_approx`, `year_approx`):
  - `YYYY/MM <Назва місяця>/YYYY-MM (0001).ext`
  - `YYYY/YYYY (0001).ext`

---

## 4. Підтримувані формати медіа

- **Фото:** `.jpg`, `.jpeg`, `.heic`, `.heif`, `.png`, `.tif`, `.tiff`
- **RAW (без прямої зміни бінарника — метадані пишуться у paired `.xmp`):** `.cr2`, `.nef`, `.arw`, `.dng`
- **Відео:** `.mp4`, `.mov`, `.m4v` (прямі метадані), `.avi`, `.mpg`, `.mpeg` (sidecar `.xmp` per `DEC-048`), `.3gp` (динамічний fallback у `.xmp` per `DEC-030`). Відео для оцінки часу доби (`approx`) аналізується через витяг репрезентативного кадру за допомогою `ffmpeg` (із `keep_alive=0` вивантаженням моделі після батчу).
- **Sidecar-и:** `.xmp` (пріоритетно `<stem>.<ext>.xmp`, або `<stem>.xmp` за однозначної прив'язки; в архів переносяться для `RAW`, `.avi`/`.mpg`/`.mpeg` та `.png`/`.3gp` fallback per `DEC-029`/`DEC-030`, інакше ізолюються у `_review/unsupported/`). *(Будь-які інші розширення, як-от `.webp`, `.bmp`, `.cr3`, `.raf`, `.gif`, `.aae`, ізолюються у `_review/unsupported/`.)*

---

## 5. Повний робочий цикл M1.2

### Крок 1. Індексація наявної бібліотеки (`index`)
Сканує `--library` **лише для читання** (read-only) та оновлює `library.db`:
```bash
# Звичайне інкрементальне оновлення індексу:
photo-agent index

# Перше оновлення на M1.2 для побудови перцептивних хешів phash_dct64_v1:
photo-agent index --backfill-phash
```
*(Для бібліотеки 100k файлів повторне сканування займає ~27–30с, повний `--backfill-phash` — менше 1 хвилини за ~845 MB RSS.)*

### Крок 2. Попередній перегляд та імпорт нових файлів (`ingest` і `apply`)
```bash
# 1. Безпечний DryRunPlan (нічого не переміщує, видає токен на 24 години):
photo-agent ingest --tz +02:00

# 2. Переглянувши таблицю змін, підтвердьте виконання за токеном:
photo-agent apply <PLAN_TOKEN>

# Або інтерактивно з питанням підтвердження в одному кроці:
photo-agent ingest --tz +02:00 --yes
```

### Крок 3. Черга невизначених дат (`needs-date`)
Перегляд елементів у `_needs_date/`:
```bash
photo-agent needs-date list
# Фільтри: --batch-id, --folder, --camera, --reason, --ids ID1,ID2, --json
```
Вирішення дат (завжди створює `DryRunPlan` і вимагає `--yes` або `apply <TOKEN>`):
```bash
# Призначити точну дату:
photo-agent needs-date resolve --ids <ID> --assign-date "2024:06:15 14:30:00" --tz +02:00

# Призначити приблизну дату (`YYYY-MM-DD` -> day_approx, `YYYY-MM` -> month_approx, `YYYY` -> year_approx):
photo-agent needs-date resolve --folder "OldAlbum" --assign-approx "2008-05"

# Взяти дату з модифікації файлу (mtime) після CR-001 (явний опти-ін):
photo-agent needs-date resolve --ids <ID> --use-mtime --tz +02:00

# Зсунути час камери або виправити часовий пояс / підтвердити старі кадри до 1995 року:
photo-agent needs-date resolve --camera "Canon EOS" --clock-shift +01:00
photo-agent needs-date resolve --folder "Legacy" --tz-retag +03:00
photo-agent needs-date resolve --ids <ID> --confirm-existing --confirm-pre-1995
photo-agent needs-date resolve --ids <ID> --confirm-existing
```
*(Кожен `needs-date resolve` автоматично проходить повторну перевірку M1.2 на варіанти/сміття/якість — ви не зможете випадково обійти карантин через ручну дату!)*

### Крок 4. Налаштування порогів (`prefs`)
Усі числові пороги M1.2 обмежені безпечними діапазонами Guardrails і зберігаються в SQLite `preference_memory`:
- `blur_laplacian_threshold`: за замовчуванням `100.0`, діапазон `[30.0, 250.0]`
- `exposure_clip_ratio`: за замовчуванням `0.85`, діапазон `[0.70, 0.95]`
- `variant_similarity_threshold`: за замовчуванням `0.90`, діапазон `[0.80, 0.96]`
- `burst_similarity_threshold`: за замовчуванням `0.92`, діапазон `[0.82, 0.97]`

```bash
photo-agent prefs show
photo-agent prefs set blur_laplacian_threshold 85
photo-agent prefs reset blur_laplacian_threshold
photo-agent prefs reset --all
```

### Крок 5. Інтерактивний AI-помічник (`chat`)
Запускає безпечний локальний цикл ReAct поверх `Ollama` (без жодних інструментів видалення файлів чи запуску shell):
```bash
photo-agent chat
# Або з перевизначенням моделі / часової зони:
photo-agent chat --model gemma3:4b --tz +02:00
```
Модель може перевіряти чергу `_needs_date/`, будувати чернетку плану (`DryRunPlan`) чи пропонувати зміну порога `prefs`, але **кожен запис або переміщення потребує вашого явного підтвердження (`y/N`) у терміналі**. Для виходу введіть `exit`, `quit` або `:q`.

### Крок 6. Відновлення після збою (`reconcile`)
Якщо комп'ютер вимкнувся посеред імпорту чи ви закрили термінал, просто виконайте:
```bash
photo-agent reconcile
# або:
photo-agent reconcile --json
```
*(Команди `index`, `ingest`, `apply`, `needs-date resolve` також автоматично запускають `reconcile` першим кроком під `.agent.lock`.)*

---

## 6. Коди завершення (`Exit Codes`) та `--json`

Більшість команд підтримують `--json` для автоматизації (`setup`, `config show`, `reconcile`, `index`, `ingest`, `apply`, `needs-date list`, `needs-date resolve`, `prefs show`, `prefs set`, `prefs reset`).

| Код | Помилка / Статус | Значення |
| :---: | :--- | :--- |
| **`0`** | Успіх | Операція або `DryRunPlan` виконані чисто. |
| **`2`** | `PolicyError` / аргументи | Некоректні прапори, неналаштований профіль (`setup`), перетин папок, вихід порогу за межі Guardrails або symlink. |
| **`3`** | `LockBusyError` | У бібліотеці вже працює інший процес `photo-agent` (тримає `.agent.lock`). |
| **`4`** | `PlanStaleError` / `ConflictAbortError` / `ExternalToolError` | План застарів або змінився `_inbox/`, збіг файлу в архіві (`DEC-037`), відсутній `exiftool`/`ffmpeg` або недоступна локальна `Ollama`. |
| **`5`** | `VolumeIOError` | Апаратна чи дискова помилка: брак місця (`ENOSPC`), збій диска (`EIO`), лише читання (`EROFS`), заборона прав (`EACCES`/`EPERM`). |

# Посібник користувача `photo-agent` (Milestone 1.1)

`photo-agent` — це локальний CLI-агент для детермінованої індексації фото- та відеоархіву, безпечного імпорту нових медіафайлів через попередній план (`DryRunPlan`) і ручного розбору кадрів із проблемними або відсутніми датами.

> **Примітка про версію (M1.1):** На поточному етапі реалізовано детерміноване ядро імпорту (`reconcile`, `index`, `ingest`, `apply`, `needs-date`). Функції `ffmpeg`, перцептивна/CLIP-дедуплікація та AI/LLM-інтерфейс природною мовою заплановані на наступний етап (**M1.2**).

---

## 1. Встановлення та підготовка середовища

### Системні залежності
- **Python:** `>= 3.12` (у репозиторії зафіксовано `3.14` у `.python-version`)
- **Пакетний менеджер:** [`uv`](https://docs.astral.sh/uv/)
- **ExifTool** (обов'язково в `PATH`):
  - **macOS:** `brew install exiftool uv`
  - **Ubuntu / Debian:** `sudo apt-get install -y libimage-exiftool-perl` (та встановлений `uv`)

### Розгортання з нуля
У корені репозиторію виконайте:

```bash
uv sync
uv run photo-agent --help
```

Після `uv sync` CLI також доступний напряму як `.venv/bin/photo-agent`.

---

## 2. Робочі директорії та захисні інваріанти

Усі команди працюють із трьома кореневими директоріями, які можна передати через глобальні прапорці CLI або через змінні середовища:

| Прапорець | Змінна середовища | За замовчуванням | Призначення |
| :--- | :--- | :--- | :--- |
| `--archive-root <path>` | `PLA_ARCHIVE_ROOT` | `sandbox/archive` | Чистий канонічний медіаархів |
| `--staging-root <path>` | `PLA_STAGING_ROOT` | `sandbox/staging` | Вхідна черга (`_inbox/`), карантин (`_review/`) та `_needs_date/` |
| `--data-dir <path>` | `PLA_DATA_DIR` | `sandbox/data` | Директорія для SQLite бази індексу (`library.db`) |

> **Увага:** Без явних опцій і змінних середовища CLI працює в `sandbox/*`. Для реального архіву або окремих тестів завжди задавайте `--archive-root`, `--staging-root`, `--data-dir` (або експортуйте `PLA_*`).

### Вбудовані обмеження безпеки (`GuardrailsPolicy`)
1. **Заборона перетину та symlink'ів:** три кореневі директорії не можуть бути вкладеними одна в одну (чи збігатися) і не можуть бути символьними посиланнями (`symlink`).
2. **Ексклюзивне блокування:** під час операцій у `<STAGING_ROOT>` створюється lock-файл `.agent.lock` (`O_NOFOLLOW` `flock`), тому одночасно може працювати лише один процес `photo-agent`.
3. **Недоторканність наявного архіву при індексації:** `index` читає `<ARCHIVE_ROOT>` лише на читання, не модифікуючи файли.
4. **Захист оригіналів RAW та legacy-відео:** медіабінарники RAW та старих відеоформатів ніколи не перезаписуються — часові й метадані змін зберігаються у sidecar-файлах `<stem>.<ext>.xmp`.

---

## 3. Структура папок

### `<STAGING_ROOT>` (робоча зона)
- `_inbox/` — папка, куди потрібно класти нові медіафайли (разом із їхніми `.xmp`, якщо є) для імпорту.
- `_needs_date/` — черга файлів, для яких дату не вдалося визначити автоматично або виявлено аномалію (обробляються через `needs-date`).
- `_review/` — файли, відсіяні автоматично під час імпорту:
  - `_review/corrupted/` — пошкоджені файли;
  - `_review/unsupported/` — непідтримувані типи файлів або невідповідність magic bytes;
  - `_review/duplicates/` — точні або піксельні (`pixel_hash_v1`) дублікати;
  - `_review/screenshots/` — скріншоти;
  - `_review/variants/` — похідні варіанти / компаньйони.
- `.tmp_staging/`, `.agent.lock` — службові елементи агента (не редагуйте вручну).

### `<ARCHIVE_ROOT>` (канонічне дерево архіву)
Залежно від точності дати файли розкладаються в таку ієрархію (із українськими назвами місяців `01 Січень .. 12 Грудень`):

- **Точна дата або дата до дня** (`exact`, `day_approx`, `filename_parsed`, `shifted_clock`):
  ```text
  YYYY/01 Січень/YYYY-MM-DD/YYYY-MM-DD (HH-MM-SS).ext
  ```
  *(при колізіях часу в одну секунду додається суфікс `_01`, `_02` тощо)*
- **Приблизна дата до місяця** (`month_approx`):
  ```text
  YYYY/01 Січень/YYYY-MM (0001).ext
  ```
- **Приблизна дата до року** (`year_approx`):
  ```text
  YYYY/YYYY (0001).ext
  ```

---

## 4. Підтримувані формати медіа

Тип контейнера перевіряється за **magic bytes** (перші 4 KB) та звіряється з ExifTool, а не лише за розширенням файлу:

- **Фото (self-contained):** `.jpg`, `.jpeg`, `.heic`, `.heif`, `.png`, `.tiff`, `.tif`
- **RAW фото (лише sidecar `.xmp`):** `.cr2`, `.nef`, `.arw`, `.dng`
- **Відео (self-contained):** `.mov`, `.mp4`, `.m4v`, `.3gp`
- **Legacy-відео (лише sidecar `.xmp`):** `.avi`, `.mpg`, `.mpeg`
- **Sidecar-метадані:** `.xmp` (обмеження розміру до `10 MiB` на файл)

---

## 5. Повний робочий цикл (покроково)

Задайте кореневі шляхи один раз у сесії терміналу (або передавайте їх у кожній команді):

```bash
export PLA_ARCHIVE_ROOT="/path/to/archive"
export PLA_STAGING_ROOT="/path/to/staging"
export PLA_DATA_DIR="/path/to/data"
```

### Крок 1. Проіндексуйте наявний архів (`index`)
Перед першим імпортом та після будь-яких ручних/зовнішніх змін у `<ARCHIVE_ROOT>` оновіть SQLite-індекс:

```bash
photo-agent index
# або в JSON-форматі:
photo-agent index --json
```

Індекс дає змогу виявляти дублікати між `_inbox/` та вже існуючими файлами в `<ARCHIVE_ROOT>`.

### Крок 2. Підготуйте `DryRunPlan` та імпортуйте файли (`ingest` і `apply`)
Покладіть файли в `<STAGING_ROOT>/_inbox/` і запустіть:

```bash
photo-agent ingest --tz Europe/Kyiv
```

Опція `--tz` приймає IANA-зону (напр. `Europe/Kyiv`) або зміщення (`+02:00`).

Агент підтримує **три режими підтвердження плану**:

1. **Інтерактивний перегляд (рекомендовано):**
   Без `--yes` і `--json` команда виводить таблицю `DryRunPlan` (перші 20 дій + попередження) і запитує підтвердження:
   `Execute this DryRunPlan? [y/N]`
2. **Двоетапний режим для скриптів і автоматизації (`--json` + `apply`):**
   - Отримати повний JSON-план **без виконання**:
     ```bash
     photo-agent ingest --tz Europe/Kyiv --json > plan.json
     ```
   - Витягти `plan_token` із JSON та застосувати план (токен одноразовий і дійсний протягом `24` годин):
     ```bash
     photo-agent apply <PLAN_TOKEN>
     ```
3. **Негайне виконання без інтерактивного запиту:**
   ```bash
   photo-agent ingest --tz Europe/Kyiv --yes
   ```

### Крок 3. Перегляньте та вирішіть чергу `_needs_date/` (`needs-date`)

#### Перегляд елементів черги (`needs-date list`)
```bash
photo-agent needs-date list
```

Доступні фільтри (працюють як для `list`, так і для `resolve`):
- `--batch-id <str>`
- `--folder <str>`
- `--camera <str>`
- `--reason <str>` (наприклад, `missing_date`, `zero_date`, `future_date`, `epoch_reset`, `pre_1995`, `web_export_chaos`)
- `--ids <str>` — ID елементів через кому (наприклад, `--ids 1,2,3`)
- `--json` — вивід у форматі JSON

#### Вирішення проблемних дат (`needs-date resolve`)
Кожна команда `needs-date resolve` повинна містити **рівно одну** з 5 дій (інакше повертається `PolicyError` із кодом `2`):

1. **`--assign-date <str>`** — задати точну дату й час (EXIF/ISO формат).
   *Валідація:* відхиляються епохи `1970` / `1904`, дати в майбутньому (`> now + 24h`), а також дати раніше `1995` року без прапорця `--confirm-pre-1995`.
   ```bash
   photo-agent needs-date resolve --ids 1,2 --assign-date "2024-08-24 14:30:00" --tz Europe/Kyiv
   ```

2. **`--assign-approx <str>`** — задати приблизну дату в одному з трьох форматів:
   - `YYYY-MM-DD` (`day_approx`)
   - `YYYY-MM` (`month_approx`)
   - `YYYY` (`year_approx`)
   ```bash
   photo-agent needs-date resolve --ids 3 --assign-approx "2024-06" --tz Europe/Kyiv
   ```
   > Для деяких самодостатніх форматів (зокрема `.png`) приблизна дата може супроводжуватися попередженням `dec030_potential_xmp_fallback`.

3. **`--clock-shift <str>`** — змістити годинник камери у форматі `[+|-]HH:MM[:SS]` або `[+|-]NdNhNmNs` (заборонено для `missing_date` та `zero_date`):
   ```bash
   photo-agent needs-date resolve --camera "Sony A7" --clock-shift "+01:00:00" --tz Europe/Kyiv
   ```

4. **`--tz-retag <str>`** — перепризначити часовий пояс (`+HH:MM` або IANA, наприклад `Europe/Kyiv`), зберігаючи локальний час на годиннику і перераховуючи UTC-теги контейнера (заборонено для `missing_date` та `zero_date`):
   ```bash
   photo-agent needs-date resolve --ids 4 --tz-retag "Europe/Kyiv"
   ```

5. **`--confirm-existing`** — підтвердити поточну дату файлу як коректну:
   ```bash
   photo-agent needs-date resolve --ids 5 --confirm-existing --tz Europe/Kyiv
   ```
   *Валідація:* відхиляється для `missing_date`, `zero_date`, `future_date`, `epoch_reset` (`1970`/`1904`), `pre_1995` (без `--confirm-pre-1995`), а також `web_export_chaos` без валідного `EXIF:DateTimeOriginal` (фото) чи тегу створення контейнера (відео).

Так само як і `ingest`, команда `needs-date resolve` без `--yes` спочатку формує `DryRunPlan` (інтерактивно або через `--json` для подальшого `apply <PLAN_TOKEN>`). Для фото, знятих до 1995 року, додавайте `--confirm-pre-1995`.

### Крок 4. Відновлення після аварійного переривання (`reconcile`)
Якщо роботу агента було нештатно перервано під час виконання плану (вимкнення живлення, `SIGKILL` тощо), запустіть відновлення стану перед наступними командами:

```bash
photo-agent reconcile
# або в JSON-форматі:
photo-agent reconcile --json
```

---

## 6. Коди завершення (Exit Codes)

| Код | Помилка | Значення |
| :--- | :--- | :--- |
| **`0`** | Успіх | Команду виконано або `DryRunPlan` сформовано (в режимі `--json` без `--yes`) |
| **`2`** | `PolicyError` | Порушення guardrails/політик (перетин чи symlink коренів, невалідна дата, передано `0` або `>1` дії в `needs-date resolve`) |
| **`3`** | `LockBusyError` | Інший процес `photo-agent` уже тримає `.agent.lock` у `<STAGING_ROOT>` |
| **`4`** | `PlanStaleError` / `ConflictAbortError` / `ExternalToolError` | Прострочений (`> 24h`) або вже використаний `plan_token`, конфлікт стану файлів/БД або помилка `exiftool` |
| **`5`** | `VolumeIOError` | Помилка вводу-виводу тому чи файлової системи |

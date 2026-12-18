# Публикация репозитория на GitHub

Всё готово локально: код, README, скриншоты, social preview, иконка, лицензия, CI и собранный `.exe`.
На машине не установлены `git` и `gh`, поэтому ниже — два пути публикации.

## Что загружать в репозиторий

Репозиторий (ветка `main`):

```text
.github/workflows/build.yml
assets/app_icon.ico
assets/app_icon.png
docs/GITHUB_PUBLISH.md
docs/covers.png
docs/social-preview.png
docs/screenshots/deleted-tracks.png
docs/screenshots/playlist-universal-empty.png
docs/screenshots/playlist-with-spotify.png
docs/screenshots/sources-results.png
tools/render_icon.py
.gitignore
LICENSE
README.md
build_windows.py
requirements.txt
spotik_local_replacer.py
Запустить Нахуй цензуру Спотик.bat
```

`.exe` в репозиторий не коммитится — он прикладывается к GitHub Release.
Папки `build/`, `dist/`, `__pycache__/`, `*.spec` и старые локальные артефакты (`F_ckCensor*`, старые варианты логотипов) перечислены в `.gitignore`.

Готовая чистая папка для загрузки: `github_ready/` (то же содержимое без мусора).
Архив для релиза: `release/Нахуй цензуру Спотик.exe`.

## Вариант 1. Через сайт GitHub (без установки git)

1. Создай новый публичный репозиторий, например `spotik-local-replacer`, без README и `.gitignore`.
2. На странице репозитория: **Add file → Upload files**, перетащи всё содержимое папки `github_ready/` (включая скрытую `.github` и `.gitignore`).
3. Закоммить изменения в ветку `main`.
4. **Settings → General → Social preview → Edit** — загрузи `docs/social-preview.png`.
5. **Releases → Draft a new release**:
   - Tag: `v1.0.0` (создать новый тег);
   - Title: `Нахуй цензуру Спотик 1.0.0`;
   - Description — текст ниже;
   - Attach binaries: `release/Нахуй цензуру Спотик.exe`;
   - Publish release.
6. После публикации тега `v1.0.0` workflow `Build` (`.github/workflows/build.yml`) сам пересоберёт `.exe` на `windows-latest`, прогонит self-test и приложит файл к релизу.

## Вариант 2. Через git

Установи [Git for Windows](https://git-scm.com/download/win), затем:

```powershell
cd "D:\spotik sencorrr\github_ready"
git init -b main
git add .
git commit -m "Нахуй цензуру Спотик 1.0.0"
git remote add origin https://github.com/<USERNAME>/spotik-local-replacer.git
git push -u origin main
```

Тег для запуска релизной сборки:

```powershell
git tag v1.0.0
git push origin v1.0.0
```

## Описание репозитория (About)

Короткое (RU):

```text
Локальные замены треков для Spotify: поиск по F_ckCensor, SpotiDown, SoundCloud, SeFon и YouTube, MP3 с тегами и обложками, M3U8-плейлисты.
```

Английская версия:

```text
Local replacement tracks for Spotify: search across F_ckCensor, SpotiDown, SoundCloud, SeFon and YouTube, tagged MP3s with branded covers, M3U8 playlists and a universal playlist downloader.
```

Topics:

```text
spotify  spotify-playlist  local-files  music  mp3  m3u8  python  tkinter  windows  yt-dlp  ffmpeg  soundcloud  youtube-downloader  mutagen
```

## Текст релиза v1.0.0

```markdown
# Нахуй цензуру Спотик 1.0.0

Первый публичный релиз Windows-приложения для локальных замен треков в Spotify.

## Что внутри

- Поиск замен по базе F_ckCensor, SpotiDown, SoundCloud, SeFon и YouTube (плюс опциональный Internet Archive).
- Параллельный поиск с изоляцией ошибок: сбой одного источника не скрывает результаты остальных.
- Скачивание, конвертация в MP3 через FFmpeg, теги `— by Нахуй цензуру Спотик`, фирменные обложки, M3U8 и CSV-манифесты.
- Вкладка «Плейлист без Spotify»: ссылка Spotify / YouTube / SoundCloud, CSV или текстовый список → папка с пронумерованными MP3, M3U8 и CSV-отчётом.
- Обложки с фирменным знаком: варианты V4 «Оторванный угол» и V8 «Тиснение» чередуются по порядку треков (1-й — V4, 2-й — V8, 3-й — V4…).
- Тёплая «ночная» тема интерфейса и иконка-экслибрис.

## Требования

- Windows 10/11 x64.
- FFmpeg в `PATH` (например: `winget install Gyan.FFmpeg`).

## Запуск

Скачай `Нахуй цензуру Спотик.exe` из ассетов релиза и запусти. Установка не требуется.

## Проверено

- `py_compile` — ок.
- self-test встроенных зависимостей (`--self-test`) — `RESULT: OK`.
- Чередование стилей обложек: V4 → V8 → V4 → V8.
- Интеграция обложки: `track_cover_bytes` + APIC `image/jpeg` в MP3.

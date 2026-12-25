<div align="center">

<h1>beta-bd</h1>

<p>База замен зацензуренных треков для <strong>βeta Music</strong> (Desktop и Android).</p>

<p>
  <a href="https://github.com/valdr1210/beta-bd/issues/new">
    <img src="https://img.shields.io/badge/Предложить_трек-6750A4?style=for-the-badge&logo=github&logoColor=white" alt="Предложить трек">
  </a>
  <a href="https://github.com/valdr1210/beta-bd/blob/main/BetaBD.json">
    <img src="https://img.shields.io/badge/BetaBD.json-4F378B?style=for-the-badge&logo=json&logoColor=white" alt="BetaBD.json">
  </a>
  <a href="https://github.com/valdr1210/beta-bd/blob/main/index.json">
    <img src="https://img.shields.io/badge/index.json-381E72?style=for-the-badge&logo=json&logoColor=white" alt="index.json">
  </a>
</p>

</div>

---

## Как устроен репозиторий

| Путь | Назначение |
| --- | --- |
| `BetaBD.json` | Индекс треков, добавленных вручную и через Telegram-бота |
| `index.json` | Индекс поверх `FckCensorData/list.json` (обновляется автоматически) |
| `tracks/` | Аудиофайлы без расширения (ASCII-слаги без пробелов) |
| `tracks_map.json` | Метаданные треков для сборки `BetaBD.json` |
| `.github/scripts/` | Скрипты проверки заявок, приёма MP3, сборки и синка индекса |
| `.github/workflows/` | GitHub Actions, которые крутят всю автоматизацию |

---

## Предложить трек

1. Откройте [новую заявку](https://github.com/valdr1210/beta-bd/issues/new) — форма **«Добавить трек»** откроется сразу.
2. Заполните 4 поля:
   - название трека;
   - автор;
   - альбом, EP или `Сингл`;
   - ссылка на YouTube Music или YouTube.
3. Бот проверит метаданные через YouTube Data API v3, сверит дубликаты в `BetaBD.json` и `index.json`, оставит комментарий с меткой и отправит карточку трека в Telegram.

---

## Автоматизация

### 1. Приём MP3 из Telegram
`telegram-ingest.yml` запускается по расписанию (раз в ~10 минут) или вручную из вкладки **Actions**.

- Принимает `.mp3` только от владельца (`TELEGRAM_CHAT_ID`, до 20 МБ).
- Берёт метаданные из подписи (`Автор - Название`, `Автор - Название | Альбом` или ссылки на YouTube Music), тегов Telegram, ID3 или имени файла.
- Пропускает дубликаты, которые уже есть в `BetaBD.json` или `index.json`. Для принудительной перезаписи добавьте `!force` в подпись.
- Сохраняет файл в `tracks/<slug>`, обновляет `tracks_map.json`, пересобирает `BetaBD.json` и отвечает карточкой с обложкой 1:1.

### 2. Синхронизация `index.json`
`sync-fckcensor.yml` каждые 6 часов забирает свежий `list.json` из [`Hazzz895/FckCensorData`](https://github.com/Hazzz895/FckCensorData), подтягивает метаданные через `yandex-music` только для новых ID и обновляет `index.json` без дубликатов по `yandex_id` и нормализованному `artist|title`.

<details>
<summary><b>Формат записей в <code>BetaBD.json</code></b></summary>

<br>

Ключ — нормализованная строка `artist|title`:

```json
"крохи прячут ножи|кисы": {
  "id": "krohi-pryachut-nozhi-kisy",
  "artist": "крохи прячут ножи",
  "title": "кисы",
  "duration_sec": 146.3,
  "url": "https://raw.githubusercontent.com/valdr1210/beta-bd/refs/heads/main/tracks/krohi-pryachut-nozhi-kisy",
  "album": "скачи, кроха!"
}
```

</details>

<details>
<summary><b>Секреты GitHub Actions</b></summary>

<br>

Настраиваются в **Settings → Secrets and variables → Actions**:

| Секрет | Назначение |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Токен бота от `@BotFather` |
| `TELEGRAM_CHAT_ID` | Числовой ID чата владельца |
| `YOUTUBE_API_KEY` | Ключ YouTube Data API v3 (ограничен только этим API) |

</details>

<details>
<summary><b>Локальная пересборка <code>BetaBD.json</code></b></summary>

<br>

```bash
python .github/scripts/build_beta_bd.py
```

</details>

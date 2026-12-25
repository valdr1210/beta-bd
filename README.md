<div align="center">

<h1>beta-bd</h1>

<p>База замен зацензуренных треков для <strong>βeta Music</strong> (Desktop и Android).</p>

<p>
  <a href="https://valdr1210.github.io/beta-bd/">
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
| `BetaBD.json` | Дополнительный индекс треков |
| `index.json` | Индекс поверх `FckCensorData/list.json` (обновляется автоматически) |
| `tracks/` | Аудиофайлы без расширения (ASCII-слаги без пробелов) |
| `tracks_map.json` | Метаданные треков для сборки `BetaBD.json` |
| `.github/scripts/` | Скрипты проверки заявок, приёма MP3, сборки и синка индекса |
| `.github/workflows/` | GitHub Actions |

---

## Предложить трек

1. Откройте [новую заявку](https://valdr1210.github.io/beta-bd/) — форма **«Добавить трек»** откроется сразу.
2. Заполните 4 поля:
   - название трека;
   - автор;
   - альбом, EP или `Сингл`;
   - ссылка на YouTube Music или YouTube.
3. Бот проверит метаданные через YouTube Data API v3, сверит дубликаты в `BetaBD.json` и `index.json`, оставит комментарий с меткой и отправит карточку трека в Telegram.

---

<div align="center">
  <img src="https://raw.githubusercontent.com/valdr1210/beta-bd/main/.github/assets/gemini-banner.png" alt="Gemini" width="480">
</div>

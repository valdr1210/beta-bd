# beta-bd

Дополнительная база аудиофайлов для **βeta Music** (Desktop и Android), использующая тот же формат ключей `artist|title`, что и `FckCensorData`.

## Структура

- `BetaBD.json` — индекс треков (`"artist|title": { id, artist, title, duration_sec, url }`).
- `tracks/` — аудиофайлы без расширения (ASCII-слаги без пробелов).
- `tracks_map.json` — метаданные треков и длительности.
- `build_beta_bd.py` — скрипт пересборки `BetaBD.json`.

## Пересборка `BetaBD.json`

```bash
python build_beta_bd.py
```

# Релізи продукту

Історія змін для людей — у [CHANGELOG.md](../../CHANGELOG.md) (Keep a Changelog).
Протоколи приймання й мапа «що куди ввійшло» — файли в цій теці.

## Номери

| Що | Де | Приклад |
|---|---|---|
| Пакет | `pyproject.toml`, `adn.__version__` | `0.2.0a1` |
| Тег git / GitHub Release | `v` + SemVer | `v0.2.0a1` |
| Комплект ТЗ | `docs/tz/` | `ADN-TZ-1.2` |
| Схема профілю | `project.yaml` → `schema_version` | `2` |

Політика: [docs/tz/00-versii.md](../tz/00-versii.md). Поки мажор = 0, GitHub Release з `a` / `b` / `rc` ставимо як **prerelease**.

## Як випустити

1. Оновити `CHANGELOG.md` і додати `docs/releases/<версія>.md`.
2. Зрівняти рядок версії в `pyproject.toml` і `src/adn/__init__.py`.
3. Коміт на гілці релізу.
4. Тег і пуш:

```bash
git tag -a v0.2.0a1 -m "adn 0.2.0a1"
git push origin v0.2.0a1
```

5. Workflow [`.github/workflows/release.yml`](../../.github/workflows/release.yml) створює GitHub Release з нотатками з цього файла. Або вручну:

```bash
gh release create v0.2.0a1 \
  --title "0.2.0a1 — альфа за ТЗ ADN-TZ-1.2" \
  --notes-file docs/releases/0.2.0a1.md \
  --prerelease
```

Не класти в реліз сирі xlsx, `.env`, `projects/*/cache/`, `projects/*/var/`.

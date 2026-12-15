# Экспорт из ArcGIS CityEngine

Экспортёр сохраняет контуры, атрибуты объектов и подложку сцены CityEngine в ZIP с GeoJSON для сайта KhabCityMap.

## Что понадобится

- Windows и ArcGIS CityEngine с поддержкой Python. Экспорт проверен на CityEngine 2025.0.
- QGIS или OSGeo4W с библиотеками GDAL, Shapely, NumPy и pyproj. Сборка ZIP проверена с QGIS 4.4.0.
- Сцена CityEngine с географической привязкой в проекционной системе координат с единицами в метрах.

## Установка

1. Скачайте ZIP репозитория и распакуйте его. Назовите распакованную папку cityengine-export.
2. Откройте проект со сценой в CityEngine. В панели **Navigator** щёлкните правой кнопкой мыши по проекту и выберите **Show in File Manager**.
3. Скопируйте всю папку cityengine-export в папку scripts проекта. Убедитесь, что в scripts/cityengine-export находятся export_cityengine.py, export_config.json, build_package.py и terrain_basemap.py.
4. В CityEngine выберите **Scripts → Add Script…**. Откройте scripts/cityengine-export и выберите export_cityengine.py. В меню **Scripts** появится команда **export_cityengine**.

Скрипт находит конфигурацию и сборщик в своей папке. Путь к экспортёру указывать вручную не нужно.

## Настройки

Откройте файл scripts/cityengine-export/export_config.json внутри проекта CityEngine. Этот файл находится рядом с export_cityengine.py.

- **scope** — оставьте "selection", чтобы экспортировать выделенные объекты или слои. Для всей сцены, включая скрытые слои, укажите "scene".
- **basemap** — в комплекте задано имя terrain-слоя сцены Хабаровска. В другой сцене укажите точное имя слоя в terrainLayer. Для выгрузки без подложки замените всё значение basemap на null.
- **osgeoRoot** — оставьте null, чтобы скрипт нашёл стандартную установку QGIS или OSGeo4W. Если поиск не сработал, укажите папку установки, где находится bin/python.exe. Пример значения — "C:/Program Files/QGIS 4.4.0".
- **attributes** — список имён полей CityEngine для карточек объектов. Адрес, год постройки и описание уже включены как address, year_built и description.

## Запуск

1. Откройте сцену. В режиме "selection" выделите нужные объекты или слои.
2. Выберите **Scripts → export_cityengine** и дождитесь сообщения READY в консоли.
3. Возьмите ZIP в папке scripts/cityengine-export/exports. Она создаётся при первом экспорте.

Архив называется citymap-ГГГГ-ММ-ДД.zip. Дата берётся по местному времени при запуске. За день сохраняется последний успешно собранный ZIP, архивы предыдущих дней остаются в папке. Если сборка завершится ошибкой, промежуточные файлы и журналы останутся в папке citymap-… рядом с архивом.

Формат ZIP и порядок заполнения карточек описаны в файле FORMAT.md.

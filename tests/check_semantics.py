"""Небольшая проверка семантики на русских перефразировках и похожих отвлекающих текстах."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from news.db import Database
from news.engine import Semantics, article_input, passes_topic


CASES = [
    ('Искусственный интеллект для диагностики болезней по медицинским снимкам', [
        (True, 'Рентгенологам поможет программа, которая находит ранние признаки опухолей на томограммах.'),
        (True, 'Нейросеть заметила изменения в лёгких на компьютерной томографии раньше врача.'),
        (True, 'Клиника испытывает алгоритм, который отмечает подозрительные участки на маммограммах.'),
        (False, 'Поликлиника обновила оборудование кабинета и открыла запись на осмотр.'),
        (False, 'Школьники собрали робота с компьютерным зрением для соревнований.'),
        (False, 'Редактор автоматически улучшает освещение на фотографиях.'),
    ]),
    ('Городской общественный транспорт, открытие маршрутов автобусов и трамваев', [
        (True, 'С понедельника между вокзалом и новым микрорайоном начнут ходить муниципальные электробусы.'),
        (True, 'После ремонта рельсов жители смогут добраться от площади до набережной на новом трамвайном маршруте.'),
        (True, 'Перевозчик запустит регулярные рейсы от станции метро к больнице.'),
        (False, 'Частный перевозчик открыл ночные автобусные рейсы между Москвой и Казанью.'),
        (False, 'Город расширил бесплатную парковку для личных автомобилей.'),
        (False, 'Авиакомпания запустила маршрут в Стамбул.'),
    ]),
    ('Раздельный сбор, переработка бытового мусора и упаковки', [
        (True, 'Во дворах поставили синие баки для бумаги и пластика, содержимое отвозят на сортировку.'),
        (True, 'Сеть магазинов принимает использованные бутылки и отправляет их на завод для повторного использования.'),
        (True, 'Жителям предложили отдельно сдавать стекло, картон и алюминиевые банки.'),
        (False, 'Коммунальные службы убрали снег с тротуаров и вывезли его за город.'),
        (False, 'Завод изготавливает новую пластиковую упаковку из первичного сырья.'),
        (False, 'Волонтёры подсчитали птиц в заповеднике и обновили карту гнездовий.'),
    ]),
    ('Высадка и исследование Луны, беспилотные лунные миссии', [
        (True, 'Посадочный модуль доставил приборы на поверхность естественного спутника Земли.'),
        (True, 'Автоматический аппарат пробурил грунт возле лунного полюса.'),
        (True, 'Китайская станция вернула на Землю образцы породы с обратной стороны спутника.'),
        (False, 'Астрономы рассказали, из каких районов города будет видно полнолуние.'),
        (False, 'Марсоход сфотографировал скалы у кратера на Красной планете.'),
        (False, 'Оператор запустил спутник связи на геостационарную орбиту.'),
    ]),
]


def main():
    with TemporaryDirectory() as path:
        engine = Semantics(Database(Path(path) / 'check.sqlite3'), Path('data/model'))
        if not engine.load():
            raise SystemExit('Модель недоступна.')
        scores = []
        for topic, items in CASES:
            query = f'query: {topic}'
            passages = [f'passage: {text}' for _, text in items]
            vectors = engine.embed([query, *passages])
            for (expected, passage), text in zip(items, passages):
                scores.append((expected, float(vectors[query] @ vectors[text]), passage))
        for threshold in (.78, .80, .82, .84, .86):
            tp = sum(expected and score >= threshold for expected, score, _ in scores)
            fp = sum(not expected and score >= threshold for expected, score, _ in scores)
            fn = sum(expected and score < threshold for expected, score, _ in scores)
            print(f'{threshold:.2f}  TP={tp} FP={fp} FN={fn}  F1={2*tp/(2*tp+fp+fn):.3f}')
        for expected, score, text in scores:
            if expected != (score >= .82):
                print(f'{score:.3f} {"пропуск" if expected else "лишнее"}: {text}')
        check_public_news(engine)


def check_public_news(engine):
    groups = json.loads(Path(__file__).with_name('semantic_news.json').read_text(encoding='utf-8'))
    variants = {'Короткая тема': [], 'Описание темы': [], 'Описание и исключение': []}
    for group in groups:
        short, topic, excluded = [f'query: {group[key]}' for key in ('title', 'topic', 'exclude_topic')]
        items = group['items']
        documents = [article_input(item) for item in items]
        vectors = engine.embed([short, topic, excluded, *documents])
        for item, document in zip(items, documents):
            vector = vectors[document]
            score = float(vectors[topic] @ vector)
            excluded_score = float(vectors[excluded] @ vector)
            decisions = [passes_topic(float(vectors[short] @ vector), .82), passes_topic(score, .82),
                         passes_topic(score, .82, excluded_score)]
            for rows, predicted in zip(variants.values(), decisions):
                rows.append((item['relevant'], predicted))
    print('\n12 пересказов публикаций транспортного портала Москвы, Amtrak и NASA, порог 0.82')
    for variant, rows in variants.items():
        tp = sum(gold and predicted for gold, predicted in rows)
        fp = sum(not gold and predicted for gold, predicted in rows)
        fn = sum(gold and not predicted for gold, predicted in rows)
        print(f'{variant}: TP={tp} FP={fp} FN={fn} F1={2*tp/(2*tp+fp+fn):.3f}')


if __name__ == '__main__':
    main()

"""Небольшая проверка семантики на русских перефразировках и похожих отвлекающих текстах."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from news.db import Database
from news.engine import Semantics, article_input, matching_feed, passes_topic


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
        check_search(engine)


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
        print_metrics(variant, rows)


def print_metrics(label, rows):
    tp = sum(gold and predicted for gold, predicted in rows)
    fp = sum(not gold and predicted for gold, predicted in rows)
    fn = sum(gold and not predicted for gold, predicted in rows)
    precision = tp / (tp + fp) if tp + fp else 0
    recall = tp / (tp + fn) if tp + fn else 0
    f1 = 2 * tp / (2 * tp + fp + fn) if tp + fp + fn else 0
    print(f'{label}: TP={tp} FP={fp} FN={fn} precision={precision:.3f} recall={recall:.3f} F1={f1:.3f}')


def check_search(engine):
    groups = json.loads(Path(__file__).with_name('search_news.json').read_text(encoding='utf-8'))
    compare_search(engine, groups, 'Пересказы открытых публикаций')

    settings = json.loads(Path(__file__).with_name('topic_exclusions.json').read_text(encoding='utf-8'))
    by_title = {group['title']: group for group in groups}
    held_out = [{**by_title[group['title']], 'items': group['items']} for group in settings if group.get('items')]
    compare_search(engine, held_out, 'Дополнительные публикации с теми же словами и темами')
    check_topic_exclusions(engine, groups)


def compare_search(engine, groups, label):
    results = []
    for group in groups:
        items = group['items']
        rule = {'id': 1, 'title': group['title'], 'kind': 'keyword', 'mode': 'any',
                'terms': group['keywords'], 'excludes': []}
        keyword_matches = {item['source'] for item in matching_feed(items, [rule], engine)}
        query = f"query: {group['topic']}"
        passages = [article_input(item) for item in items]
        vectors = engine.embed([query, *passages])
        hybrid = {**rule, 'kind': 'hybrid', 'topic': group['topic'], 'threshold': .82}
        hybrid_matches = {item['source'] for item in matching_feed(items, [hybrid], engine)}
        results.extend((item, item['source'] in keyword_matches, float(vectors[query] @ vectors[passage]),
                        item['source'] in hybrid_matches)
                       for item, passage in zip(items, passages))

    print(f'\n{label}: {len(results)} материалов, {len(groups)} темы')
    print_metrics('По словам', [(item['relevant'], matched) for item, matched, _, _ in results])
    for threshold in (.80, .82, .84):
        print_metrics(f'По смыслу, порог {threshold:.2f}',
                      [(item['relevant'], passes_topic(score, threshold)) for item, _, score, _ in results])
    print_metrics('По смыслу и словам, порог 0.82',
                  [(item['relevant'], hybrid) for item, _, _, hybrid in results])

    semantic_only = next(((item, score) for item, matched, score, _ in results
                          if item['relevant'] and not matched and passes_topic(score, .82)), None)
    false_match = next(((item, score) for item, _, score, _ in results
                        if not item['relevant'] and passes_topic(score, .82) and not passes_topic(score, .84)), None)
    for label, example in [('Нашлось только по смыслу', semantic_only), ('Лишнее при пороге 0.82', false_match)]:
        if example:
            item, score = example
            print(f"{label}: {score:.3f} — {item['title']} ({item['source']})")


def check_topic_exclusions(engine, groups):
    settings = json.loads(Path(__file__).with_name('topic_exclusions.json').read_text(encoding='utf-8'))
    original = {group['title']: group for group in groups}
    comparisons = {'48 материалов для подбора исключений': ([], []), '16 новых материалов для проверки': ([], [])}
    original_urls = {item['source'] for group in groups for item in group['items']}
    for group in settings:
        title = group['title']
        rule = {'id': 1, 'title': title, 'kind': 'semantic', 'topic': original[title]['topic'],
                'threshold': .82, 'excludes': []}
        new_items = group.get('items', [])
        assert not any(item['source'] in original_urls for item in new_items)
        for items, (base_rows, exclusion_rows) in zip((original[title]['items'], new_items), comparisons.values()):
            for rows, candidate in ((base_rows, rule), (exclusion_rows, {**rule, 'exclude_topic': group['exclude_topic']})):
                shown = {item['source'] for item in matching_feed(items, [candidate], engine)}
                rows.extend((item['relevant'], item['source'] in shown) for item in items)
    for label, (base_rows, exclusion_rows) in comparisons.items():
        print(f'\n{label}, порог 0.82')
        print_metrics('Без исключений', base_rows)
        print_metrics('С исключениями', exclusion_rows)


if __name__ == '__main__':
    main()

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as XML

from fastapi.testclient import TestClient

from news.app import create_app
from news.db import Database
from news.engine import Semantics, matching_feed, preview_rule
from news.feeds import make_rss, parse_feed


EXTERNAL = b'''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<title>City Desk</title><entry><id>urn:demo:city</id><title>New bicycle route</title>
<updated>2026-01-05T07:00:00Z</updated><link href="/article"/>
<summary type="html">&lt;p&gt;A cycling route opens.&lt;/p&gt;</summary>
</entry><entry><id>urn:demo:tram</id><title>New tram schedule</title>
<updated>2026-01-05T08:00:00Z</updated>
</entry></feed>'''


def register(client, name):
    return client.post('/api/register', json={'name': name, 'password': 'p4ssword'})


def rule(client, **fields):
    return client.post('/api/rules', json={'title': 'Транспорт', 'kind': 'keyword',
                                          'terms': ['велосипед'], **fields})


def feed(client, **params):
    response = client.get('/api/feed', params=params)
    assert response.status_code == 200, response.text
    return response.json()['articles']


class Acceptance(unittest.TestCase):
    def test_profiles_publication_and_restart(self):
        version = 1

        async def sample_download(session, url, headers):
            if url == 'https://example.org/city.atom':
                etag = f'rev{version}'
                if headers.get('If-None-Match') == etag:
                    return None, url, {'ETag': etag}
                new_entry = (b'<entry><id>urn:demo:city-new</id><title>New bicycle lane</title>'
                             b'<updated>2026-01-06T07:00:00Z</updated></entry>')
                payload = EXTERNAL if version == 1 else EXTERNAL.replace(b'</feed>', new_entry + b'</feed>')
                return payload, url, {'ETag': etag}
            if url == 'https://example.org/empty':
                return b'<rss version="2.0"><channel><title>Empty RSS</title></channel></rss>', url, {}
            raise ValueError('Канал недоступен.')

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'NEWS_SEMANTIC': '0'}), patch(
            'news.feeds.download', side_effect=sample_download
        ):
            with TestClient(create_app(root)) as first:
                self.assertEqual(first.get('/api/feed').status_code, 401)
                self.assertEqual(register(first, 'Анна').status_code, 201)
                self.assertEqual(feed(first), [])
                response = rule(first, terms=['велосипед', 'парк'], excludes=['реклама'], mode='all')
                self.assertEqual(response.status_code, 201, response.text)
                rule_id = response.json()['id']
                personal = first.get('/api/test-channel').json()['url']
                self.assertEqual(first.get('/api/sources').json()[0]['articles'], 6)
                for title, body in [('Велосипеды в парке', 'Прокат откроется в субботу.'),
                                    ('Велосипеды в другом парке', 'Это реклама.'),
                                    ('Велосипеды в магазине', 'Сезон открыт.'),
                                    ('Парк для посетителей', 'Супервелосипед появился в каталоге.')]:
                    result = first.post('/api/test-channel/posts', json={'title': title, 'body': body})
                    self.assertEqual(result.status_code, 201, result.text)
                    outcome = result.json()
                    if title == 'Велосипеды в парке':
                        self.assertEqual(outcome['result'], 'matched')
                        self.assertEqual(outcome['filters'], ['Транспорт'])
                        personal_source = outcome['source_id']
                        self.assertEqual([item['title'] for item in feed(first, source_id=personal_source,
                                                                          article_id=outcome['article_id'])], [title])
                    else:
                        self.assertEqual(outcome['result'], 'no_match')
                articles = feed(first)
                self.assertEqual([item['title'] for item in articles], ['Велосипеды в парке'])
                hits = articles[0]['matches'][0]['hits']
                self.assertEqual({hit['text'] for hit in hits}, {'Велосипеды', 'парке'})
                rss = first.get(personal)
                self.assertEqual(rss.status_code, 200)
                self.assertEqual(len(XML.fromstring(rss.content).findall('./channel/item')), 4)
                source = first.post('/api/sources', json={'url': 'https://example.org/city.atom'})
                source_id = source.json()['id']
                rule(first, terms=['tram'])
                self.assertEqual([item['title'] for item in feed(first, source_id=source_id)], ['New tram schedule'])
                self.assertEqual(len(feed(first)), 2)
                self.assertEqual(first.post('/api/logout').status_code, 204)
                self.assertEqual(register(first, 'Борис').status_code, 201)
                rule(first, terms=['bicycle'])
                self.assertEqual(first.put(f'/api/rules/{rule_id}', json={'title': 'Пример', 'kind': 'keyword',
                                                                         'terms': ['парк']}).status_code, 404)
                self.assertEqual(feed(first), [])
                self.assertEqual(first.get('/api/feed', params={'source_id': personal_source}).status_code, 404)
                draft = {'kind': 'keyword', 'terms': ['BICYCLE'], 'source_id': personal_source}
                self.assertEqual(first.post('/api/rules/preview', json=draft).status_code, 404)
                source = first.post('/api/sources', json={'url': 'https://example.org/city.atom'})
                self.assertEqual(source.status_code, 201)
                self.assertIsNone(source.json()['error'])
                self.assertEqual(source.json()['id'], source_id)
                self.assertEqual(source.json()['entries'], 2)
                draft['source_id'] = source_id
                rules_before = first.get('/api/rules').json()
                preview = first.post('/api/rules/preview', json=draft).json()
                self.assertEqual((preview['checked'], preview['matched']), (2, 1))
                self.assertEqual(preview['accepted'][0]['title'], 'New bicycle route')
                self.assertEqual(preview['rejected'][0]['reason'], 'missing_words')
                rejected = first.post('/api/rules/preview', json={**draft, 'excludes': ['route']}).json()
                self.assertEqual(rejected['matched'], 0)
                self.assertEqual([item['reason'] for item in rejected['rejected']], ['missing_words', 'excluded_words'])
                pending = first.post('/api/rules/preview', json={**draft, 'kind': 'semantic', 'topic': 'Транспорт'}).json()
                self.assertEqual((pending['semantic'], pending['checked']), ('unavailable', 0))
                self.assertEqual(first.get('/api/rules').json(), rules_before)
                empty = first.post('/api/sources', json={'url': 'https://example.org/empty'}).json()
                self.assertEqual((empty['entries'], empty['error']), (0, None))
                broken = first.post('/api/sources', json={'url': 'https://example.org/broken'})
                self.assertTrue(broken.json()['error'])
                checked = first.post(f'/api/sources/{source_id}/refresh').json()
                self.assertEqual((checked['entries'], checked['articles']), (2, 2))
                preview = next(row for row in first.get('/api/sources?preview=true').json() if row['id'] == source_id)
                self.assertEqual([item['title'] for item in preview['preview']], ['New tram schedule', 'New bicycle route'])
                first.post('/api/refresh')
                self.assertEqual([item['title'] for item in feed(first, source_id=source_id)], ['New bicycle route'])
                self.assertEqual(feed(first)[0]['link'], 'https://example.org/article')
                self.assertEqual(first.get('/api/test-channel').json()['posts'], [])
                self.assertEqual(first.post('/api/logout').status_code, 204)
                self.assertEqual(first.post('/api/login', json={'name': 'Анна', 'password': 'p4ssword'}).status_code, 200)
                self.assertEqual(first.delete(f'/api/sources/{source_id}').status_code, 204)
                self.assertEqual(first.get('/api/feed', params={'source_id': source_id}).status_code, 404)

            version = 2
            with TestClient(create_app(root)) as restarted:
                self.assertEqual(restarted.post('/api/login', json={'name': 'анна', 'password': 'p4ssword'}).status_code, 200)
                self.assertEqual([item['title'] for item in feed(restarted)], ['Велосипеды в парке'])
                self.assertEqual(len(restarted.get('/api/sources').json()), 2)
                self.assertEqual(restarted.post(f'/api/sources/{source_id}/refresh').status_code, 404)
                restarted.post('/api/logout')
                self.assertEqual(restarted.post('/api/login', json={'name': 'Борис', 'password': 'p4ssword'}).status_code, 200)
                deadline = time.monotonic() + 3
                titles = [item['title'] for item in feed(restarted)]
                while 'New bicycle lane' not in titles and time.monotonic() < deadline:
                    time.sleep(.05)
                    titles = [item['title'] for item in feed(restarted)]
                self.assertEqual(titles, ['New bicycle lane', 'New bicycle route'])
                self.assertEqual(len(restarted.get('/api/sources').json()), 5)

    def test_xml_and_syndicated_text(self):
        posts = [{'id': 1, 'source_id': 2, 'title': 'Чай & кофе', 'body': 'Показ <b>текста</b> и A & B',
                  'published': '2026-01-01T10:00:00+00:00'}]
        _, items = parse_feed(make_rss('Тест', posts))
        self.assertEqual(items[0][1:3], ('Чай & кофе', 'Показ <b>текста</b> и A & B'))

    @unittest.skipUnless(Path('data/model/model_quantized.onnx').exists(), 'Сначала загрузите модель: python -m news.engine')
    def test_semantic_explanation(self):
        with tempfile.TemporaryDirectory() as root:
            engine = Semantics(Database(Path(root) / 'test.sqlite3'), Path('data/model'))
            self.assertTrue(engine.load())
            articles = [{'title': 'Врачи испытали метод диагностики по снимкам',
                         'body': 'Алгоритм машинного обучения помогает рентгенологам находить ранние признаки заболеваний на изображениях.'},
                        {'title': 'Школы получили комплект для занятий робототехникой',
                         'body': 'Старшеклассники будут собирать и программировать роботов.'}]
            matches = matching_feed(articles, [{'id': 1, 'title': 'ИИ в медицине', 'kind': 'semantic',
                                                'topic': 'Искусственный интеллект для диагностики болезней по медицинским снимкам',
                                                'threshold': 0.82, 'excludes': []}], engine)
            self.assertEqual([item['title'] for item in matches], [articles[0]['title']])
            self.assertGreater(matches[0]['matches'][0]['score'], 0.82)
            self.assertEqual(matches[0]['matches'][0]['engine'], 'multilingual-e5-small')

            groups = json.loads(Path(__file__).with_name('semantic_news.json').read_text(encoding='utf-8'))
            lunar = groups[1]
            topic = {'id': 2, 'title': lunar['title'], 'kind': 'semantic', 'topic': lunar['topic'],
                     'threshold': 0.82, 'excludes': []}
            baseline = matching_feed(lunar['items'], [topic], engine)
            filtered = matching_feed(lunar['items'], [{**topic, 'exclude_topic': lunar['exclude_topic']}], engine)
            self.assertLess(sum(not item['relevant'] for item in filtered),
                            sum(not item['relevant'] for item in baseline))
            self.assertEqual([item['title'] for item in filtered if item['relevant']],
                             [item['title'] for item in lunar['items'] if item['relevant']])
            self.assertEqual(filtered[0]['matches'][0]['exclusion']['topic'], lunar['exclude_topic'])
            preview = preview_rule(lunar['items'], {**topic, 'exclude_topic': lunar['exclude_topic']}, engine)
            self.assertEqual(preview['matched'], len(filtered))
            reasons = {item['reason'] for item in preview['rejected']}
            self.assertEqual(reasons, {'below_threshold', 'excluded_topic'})

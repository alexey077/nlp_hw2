import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as XML

from fastapi.testclient import TestClient

from news.app import create_app
from news.db import Database
from news.engine import Semantics, matching_feed
from news.feeds import make_rss, parse_feed


EXTERNAL = b'''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<title>City Desk</title><entry><id>urn:demo:city</id><title>New bicycle route</title>
<updated>2026-01-05T07:00:00Z</updated><link href="/article"/>
<summary type="html">&lt;p&gt;A cycling route opens.&lt;/p&gt;</summary>
</entry></feed>'''


def register(client, name):
    return client.post('/api/register', json={'name': name, 'password': 'p4ssword'})


def rule(client, **fields):
    return client.post('/api/rules', json={'title': 'Транспорт', 'kind': 'keyword',
                                          'terms': ['велосипед'], **fields})


def feed(client):
    response = client.get('/api/feed')
    assert response.status_code == 200, response.text
    return response.json()['articles']


class Acceptance(unittest.TestCase):
    def test_profiles_publication_and_restart(self):
        async def sample_download(session, url, headers):
            if url == 'https://example.org/city.atom':
                return EXTERNAL, url, {'ETag': 'rev1'}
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
                articles = feed(first)
                self.assertEqual([item['title'] for item in articles], ['Велосипеды в парке'])
                hits = articles[0]['matches'][0]['hits']
                self.assertEqual({hit['text'] for hit in hits}, {'Велосипеды', 'парке'})
                rss = first.get(personal)
                self.assertEqual(rss.status_code, 200)
                self.assertEqual(len(XML.fromstring(rss.content).findall('./channel/item')), 4)
                self.assertEqual(first.post('/api/logout').status_code, 204)
                self.assertEqual(register(first, 'Борис').status_code, 201)
                rule(first, terms=['bicycle'])
                self.assertEqual(first.put(f'/api/rules/{rule_id}', json={'title': 'Пример', 'kind': 'keyword',
                                                                         'terms': ['парк']}).status_code, 404)
                self.assertEqual(feed(first), [])
                source = first.post('/api/sources', json={'url': 'https://example.org/city.atom'})
                self.assertEqual(source.status_code, 201)
                self.assertIsNone(source.json()['error'])
                broken = first.post('/api/sources', json={'url': 'https://example.org/broken'})
                self.assertTrue(broken.json()['error'])
                first.post('/api/refresh')
                first.post('/api/refresh')
                self.assertEqual([item['title'] for item in feed(first)], ['New bicycle route'])
                self.assertEqual(feed(first)[0]['link'], 'https://example.org/article')
                self.assertEqual(first.get('/api/test-channel').json()['posts'], [])
                self.assertEqual(first.post('/api/logout').status_code, 204)

            with TestClient(create_app(root)) as restarted:
                self.assertEqual(restarted.post('/api/login', json={'name': 'анна', 'password': 'p4ssword'}).status_code, 200)
                self.assertEqual([item['title'] for item in feed(restarted)], ['Велосипеды в парке'])
                self.assertEqual(len(restarted.get('/api/sources').json()), 2)
                restarted.post('/api/logout')
                self.assertEqual(restarted.post('/api/login', json={'name': 'Борис', 'password': 'p4ssword'}).status_code, 200)
                self.assertEqual([item['title'] for item in feed(restarted)], ['New bicycle route'])
                self.assertEqual(len(restarted.get('/api/sources').json()), 4)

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

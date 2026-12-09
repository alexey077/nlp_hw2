import asyncio
import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from xml.etree import ElementTree as XML

from fastapi.testclient import TestClient

from news.app import create_app
from news.db import Database
from news.engine import Semantics, matching_feed, preview_rule
from news.feeds import InvalidFeed, PublicResolver, UnavailableFeed, make_rss, parse_feed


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
            return b'<html><title>Not a feed</title></html>', url, {}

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
                self.assertEqual(rss.headers['content-type'], 'application/rss+xml; charset=utf-8')
                self.assertEqual(len(XML.fromstring(rss.content).findall('./channel/item')), 4)
                self.assertIn('Велосипеды в парке', rss.text)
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
                self.assertEqual(broken.status_code, 422)
                self.assertEqual(broken.json()['detail'][0]['loc'], ['body', 'url'])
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
                self.assertEqual(len(restarted.get('/api/sources').json()), 4)

    def test_rss_alias_archive_and_retry(self):
        url = 'https://example.org/rss'
        raw = b'<rss><channel><title>News</title><item><title>Daily update</title><description>Morning</description></item><item><title>Daily update</title><description>Evening</description></item></channel></rss>'
        failing = False

        async def sample_download(session, address, headers):
            if failing or address == 'https://example.org/unavailable':
                raise UnavailableFeed('Источник ответил HTTP 503.')
            return raw, url, {}

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'NEWS_SEMANTIC': '0'}), patch(
            'news.feeds.download', side_effect=sample_download
        ):
            app = create_app(root)
            with TestClient(app) as client:
                register(client, 'Читатель')
                failed = client.post('/api/sources', json={'url': 'https://example.org/unavailable'})
                self.assertEqual(failed.status_code, 503)
                self.assertEqual(len(client.get('/api/sources').json()), 2)
                first = client.post('/api/sources', json={'url': 'https://EXAMPLE.org:443/alias#feed'})
                self.assertEqual(first.status_code, 201, first.text)
                source = first.json()
                source_id = source['id']
                self.assertEqual((source['url'], source['articles'], source['entries']), (url, 2, 2))
                direct = client.post('/api/sources', json={'url': url}).json()
                self.assertEqual(direct['id'], source_id)
                equivalent = client.post('/api/sources', json={'url': 'https://example.org/alias'}).json()
                self.assertEqual(equivalent['id'], source_id)
                self.assertEqual(len(client.get('/api/sources').json()), 3)
                rule(client, terms=['daily update'])
                original_ids = [item['id'] for item in feed(client, source_id=source_id)]
                self.assertEqual(len(original_ids), 2)

                failing = True
                refresh = f'/api/sources/{source_id}/refresh'
                stale = client.post(refresh).json()
                self.assertIn('503', stale['error'])
                self.assertEqual(stale['succeeded'], source['succeeded'])
                self.assertGreater(app.state.aggregator.retry[source_id][1], time.monotonic())
                self.assertEqual([item['id'] for item in feed(client, source_id=source_id)], original_ids)

                failing = False
                app.state.db.execute("UPDATE articles SET guid=title WHERE source_id=? AND body='Morning'", (source_id,))
                recovered = client.post(refresh).json()
                self.assertIsNone(recovered['error'])
                self.assertNotIn(source_id, app.state.aggregator.retry)
                self.assertEqual([item['id'] for item in feed(client, source_id=source_id)], original_ids)

    def test_feed_revalidation(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'NEWS_SEMANTIC': '0'}):
            with TestClient(create_app(root)) as client:
                register(client, 'Анна')
                self.assertEqual(rule(client, terms=['велосипед']).status_code, 201)
                first = client.get('/api/feed')
                cache = {'If-None-Match': first.headers['etag']}
                self.assertEqual(first.headers['cache-control'], 'private, no-cache')
                self.assertEqual(first.headers['vary'], 'Cookie')
                with patch('news.app.matching_feed', side_effect=AssertionError('Лента не менялась')):
                    self.assertEqual(client.get('/api/feed', headers=cache).status_code, 304)
                client.post('/api/test-channel/posts', json={'title': 'Новый велосипед', 'body': 'Описание статьи.'})
                changed = client.get('/api/feed', headers=cache)
                self.assertEqual(changed.status_code, 200)
                self.assertEqual(changed.json()['articles'][0]['title'], 'Новый велосипед')
                self.assertNotEqual(changed.headers['etag'], first.headers['etag'])
                self.assertEqual(rule(client, terms=['школа']).status_code, 201)
                changed_rule = client.get('/api/feed', headers={'If-None-Match': changed.headers['etag']})
                self.assertEqual(changed_rule.status_code, 200)
                client.post('/api/logout')
                register(client, 'Борис')
                other_profile = client.get('/api/feed', headers={'If-None-Match': changed_rule.headers['etag']})
                self.assertEqual(other_profile.status_code, 200)
                self.assertEqual(other_profile.json()['articles'], [])

    def test_feed_filter_selection(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'NEWS_SEMANTIC': '0'}):
            with TestClient(create_app(root)) as client:
                register(client, 'Анна')
                transport = rule(client, title='Транспорт', terms=['веломаршрут']).json()['id']
                school = rule(client, title='Школа', terms=['школа']).json()['id']
                post = client.post('/api/test-channel/posts', json={
                    'title': 'Школа открыла веломаршрут', 'body': 'Маршрут проходит вдоль парка.',
                }).json()
                personal = client.get('/api/test-channel').json()
                self.assertEqual(personal['source_id'], post['source_id'])
                self.assertTrue(personal['subscribed'])
                overview = client.get('/api/feed')
                self.assertEqual(overview.json()['rules'], [
                    {'id': transport, 'title': 'Транспорт'}, {'id': school, 'title': 'Школа'},
                ])
                self.assertGreater(len(overview.json()['articles']), 2)

                selected = client.get('/api/feed', params={'rule_id': school},
                                      headers={'If-None-Match': overview.headers['etag']})
                self.assertEqual(selected.status_code, 200)
                self.assertNotEqual(selected.headers['etag'], overview.headers['etag'])
                self.assertEqual(selected.json()['active_rules'], 1)
                self.assertEqual([item['title'] for item in selected.json()['articles']],
                                 ['Школа открыла веломаршрут', 'Школы получили комплект для занятий робототехникой'])
                self.assertEqual(client.get('/api/feed', params={'rule_id': school},
                                            headers={'If-None-Match': selected.headers['etag']}).status_code, 304)
                from_channel = feed(client, rule_id=school, source_id=personal['source_id'])
                self.assertEqual([item['id'] for item in from_channel], [post['article_id']])
                self.assertEqual([match['id'] for match in from_channel[0]['matches']], [school])

                payload = next(item for item in client.get('/api/rules').json() if item['id'] == school)
                self.assertTrue(payload['enabled'])
                self.assertEqual(client.put(f'/api/rules/{school}', json={**payload, 'enabled': False}).status_code, 200)
                self.assertEqual(client.get('/api/feed', params={'rule_id': school}).status_code, 404)
                self.assertEqual(client.get('/api/feed').json()['rules'], [{'id': transport, 'title': 'Транспорт'}])
                client.post('/api/logout')
                register(client, 'Борис')
                self.assertEqual(client.get('/api/feed', params={'rule_id': transport}).status_code, 404)

    @unittest.skipUnless(Path('data/model/model_quantized.onnx').exists(), 'Сначала загрузите модель: python -m news.engine')
    def test_hybrid_preview_validation_and_publication(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            'NEWS_OFFLINE': '1', 'NEWS_SEMANTIC': '1', 'NEWS_MODEL_DIR': str(Path('data/model').resolve()),
        }):
            app = create_app(root)
            with TestClient(app) as client:
                register(client, 'Редактор')
                draft = {'title': 'Диагностика со снимками', 'kind': 'hybrid',
                         'topic': 'Искусственный интеллект для диагностики болезней по медицинским снимкам',
                         'terms': ['снимок'], 'mode': 'all'}
                for changes, field in (({'terms': []}, 'terms'), ({'topic': '...'}, 'topic'),
                                       ({'excludes': ['снимки']}, 'excludes')):
                    for endpoint in ('/api/rules', '/api/rules/preview'):
                        invalid = client.post(endpoint, json={**draft, **changes})
                        self.assertEqual(invalid.status_code, 422)
                        self.assertEqual(invalid.json()['detail'][0]['loc'], ['body', field])

                deadline = time.monotonic() + 8
                while app.state.semantic.status == 'loading' and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertEqual(app.state.semantic.status, 'ready')
                preview = client.post('/api/rules/preview', json=draft).json()
                self.assertEqual(preview['matched'], 1)
                evidence = preview['accepted'][0]['evidence']
                self.assertEqual(evidence['hits'][0]['text'], 'снимкам')
                self.assertGreaterEqual(evidence['score'], .82)
                self.assertEqual(preview['rejected'][0]['reason'], 'missing_words')
                self.assertEqual(client.post('/api/rules', json=draft).status_code, 201)
                matches = feed(client)
                self.assertEqual([item['title'] for item in matches], ['Врачи испытали метод диагностики по снимкам'])
                self.assertEqual(matches[0]['matches'][0]['kind'], 'hybrid')
                result = client.post('/api/test-channel/posts', json={
                    'title': 'Снимки Луны после посадки', 'body': 'Астрономы получили фотографии лунного кратера.',
                })
                self.assertEqual(result.json()['result'], 'no_match')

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


class SourceResolution(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_system_answers_use_public_address(self):
        records = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('198.18.0.5', 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('178.248.237.68', 443)),
        ]
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=AsyncMock(return_value=records)), patch(
            'news.feeds.dns_answers', new_callable=AsyncMock
        ) as fallback:
            results = await PublicResolver().resolve('habr.com', 443)
        fallback.assert_not_awaited()
        self.assertEqual([row['host'] for row in results], ['178.248.237.68'])

    async def test_public_dns_for_synthetic_address(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('198.18.0.5', 443))]
        answer = MagicMock(status=200)
        answer.json = AsyncMock(return_value={'Status': 0, 'Answer': [
            {'type': 5, 'data': 'cdn.habr.com.'},
            {'type': 1, 'data': '178.248.237.68'},
            {'type': 1, 'data': '198.18.0.5'},
        ]})
        session = MagicMock()
        session.get.return_value.__aenter__.return_value = answer
        factory = MagicMock()
        factory.return_value.__aenter__.return_value = session
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=AsyncMock(return_value=records)), patch(
            'news.feeds.aiohttp.ClientSession', factory
        ):
            results = await PublicResolver().resolve('habr.com', 443, socket.AF_INET)
        self.assertEqual([row['host'] for row in results], ['178.248.237.68'])
        self.assertEqual(session.get.call_args.kwargs['params'], {'name': 'habr.com', 'type': 1})

    async def test_local_domain_is_not_sent_to_public_dns(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('192.168.1.1', 443))]
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=AsyncMock(return_value=records)), patch(
            'news.feeds.dns_answers', new_callable=AsyncMock
        ) as fallback:
            with self.assertRaises(InvalidFeed):
                await PublicResolver().resolve('rss.local', 443)
        fallback.assert_not_awaited()

const $ = id => document.getElementById(id);
const content = $('content');
const dialog = $('rule-dialog');
const ruleForm = $('rule-form');
const previewSource = $('preview-source');
const previewButton = $('preview-button');
const feedControls = $('feed-controls');
const feedRule = $('feed-rule');
const feedSource = $('feed-source');
let user = null;
let view = 'feed';
let authMode = 'register';
let editing = null;
let dialogVersion = 0;
let previewVersion = 0;
let ruleRows = [];
let epoch = 0;
let feedRequest = null;
let lastFeed = '';
let feedSelection = {};
let noticeTimer;

const pages = {
  feed: ['Ваша подборка', 'Лента', 'Новости из подписок, подобранные по вашим параметрам.'],
  rules: ['Настройки ленты', 'Параметры новостей', 'Настройте темы, по которым новости попадают в ленту.'],
  sources: ['Настройки ленты', 'Источники', 'Добавьте RSS или Atom. Новости проверяются автоматически.'],
  test: ['Проверка параметров', 'Тестовый канал', 'Опубликуйте статью в своём RSS и проверьте, как её обработает лента.'],
};

const examples = {
  keyword: {title: 'Городской транспорт', kind: 'keyword', terms: ['велосипед', 'веломаршрут'], mode: 'any'},
  semantic: {title: 'ИИ в медицине', kind: 'semantic', topic: 'Искусственный интеллект для диагностики болезней по медицинским снимкам', threshold: .82},
};

const ruleKinds = {keyword: 'По словам', semantic: 'По смыслу', hybrid: 'По смыслу и словам'};

function escape(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));
}

function when(value) {
  return value ? new Intl.DateTimeFormat('ru', {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'}).format(new Date(value)) : '';
}

async function api(path, method = 'GET', body) {
  const options = {method};
  if (body !== undefined) {
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(`/api/${path}`, options);
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const field = Array.isArray(data.detail) ? data.detail[0] : null;
    const message = typeof data.detail === 'string' ? data.detail : field?.type === 'value_error' ? field.msg : 'Проверьте заполнение поля и попробуйте ещё раз.';
    const error = new Error(message);
    error.status = response.status;
    error.field = field?.loc?.[1];
    throw error;
  }
  return data;
}

function notify(message, failed = false) {
  $('notice').textContent = message;
  $('notice').classList.toggle('failed', failed);
  $('notice').hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { $('notice').hidden = true; }, 5300);
}

function formError(target, error) {
  target.textContent = error?.message ?? '';
  target.hidden = !error;
}

function clearFieldError(form) {
  const input = form.querySelector('[aria-invalid="true"]');
  if (input) {
    $(input.getAttribute('aria-describedby'))?.remove();
    input.removeAttribute('aria-invalid');
    input.removeAttribute('aria-describedby');
  }
}

function showFormError(form, fallback, error) {
  clearFieldError(form);
  const input = form.elements[error.field];
  if (!(input instanceof HTMLElement) || input.closest('[hidden]')) {
    formError(fallback, error);
    return;
  }
  formError(fallback);
  const message = document.createElement('small');
  message.id = `${form.id}-field-error`;
  message.className = 'error';
  message.setAttribute('role', 'alert');
  message.textContent = error.message;
  input.after(message);
  input.setAttribute('aria-invalid', 'true');
  input.setAttribute('aria-describedby', message.id);
  input.focus();
}

async function busy(button, callback) {
  button.disabled = true;
  try { await callback(); }
  catch (error) { notify(error.message, true); }
  finally { button.disabled = false; }
}

function showAuth(mode) {
  authMode = mode;
  const register = mode === 'register';
  const label = register ? 'Создать профиль' : 'Войти';
  $('auth-title').textContent = label;
  $('auth-submit').textContent = label;
  $('password-help').hidden = !register;
  $('auth-form').elements.password.autocomplete = register ? 'new-password' : 'current-password';
  formError($('auth-error'));
  document.querySelectorAll('[data-auth]').forEach(button => {
    button.classList.toggle('current', button.dataset.auth === mode);
    button.setAttribute('aria-pressed', button.dataset.auth === mode);
  });
}

function session(profile) {
  user = profile;
  epoch++;
  $('welcome').hidden = !!profile;
  $('workspace').hidden = !profile;
  $('navigation').hidden = !profile;
  $('identity').hidden = !profile;
  $('user-name').textContent = profile?.name ?? '';
  $('auth-form').reset();
  $('notice').hidden = true;
  if (profile) showView('feed');
  else {
    content.innerHTML = '';
    showAuth('register');
  }
}

async function showView(name, {sourceId = null, ruleId = null, articleId = null, publication = null} = {}) {
  if (!user || !pages[name]) return;
  const ticket = ++epoch;
  view = name;
  if (name === 'feed') feedSelection = {sourceId, ruleId, articleId};
  feedControls.hidden = true;
  lastFeed = '';
  const [label, title, description] = pages[name];
  $('section-label').textContent = label;
  $('page-title').textContent = title;
  $('page-description').textContent = description;
  document.querySelectorAll('nav [data-view]').forEach(button => {
    if (button.dataset.view === name) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  });
  const actions = {
    feed: '<button class="secondary" data-action="refresh">Обновить</button>',
    rules: '<button class="primary" data-action="new-rule">Добавить параметр</button>',
    sources: '<button class="secondary" data-action="refresh">Проверить подключение к источникам</button>',
    test: '',
  };
  $('page-actions').innerHTML = actions[name];
  content.removeAttribute('aria-busy');
  content.innerHTML = '<div class="panel muted" role="status">Загрузка…</div>';
  try {
    if (name === 'feed') await renderFeed(ticket);
    if (name === 'rules') await renderRules(ticket);
    if (name === 'sources') await renderSources(ticket, sourceId);
    if (name === 'test') await renderTest(ticket, publication);
  } catch (error) {
    if (ticket === epoch) content.innerHTML = `<div class="panel error" role="alert">${escape(error.message)}</div>`;
  }
}

function explain(match, showName = true) {
  const name = showName ? `<strong>${escape(match.title)}</strong> · ` : '';
  const hits = match.hits?.map(hit => `«${escape(hit.text)}» (${hit.field === 'title' ? 'заголовок' : 'описание'})`).join(', ');
  if (match.kind !== 'keyword') {
    const exclusion = match.exclusion;
    const note = exclusion ? `<br>Сходство с исключаемой темой «${escape(exclusion.topic)}» ${exclusion.score.toFixed(3)}. Допуск между оценками ${exclusion.margin.toFixed(3)}.` : '';
    const words = match.kind === 'hybrid' ? `<br>Совпали слова: ${hits}.` : '';
    return `<li>${name}${ruleKinds[match.kind]}<br>Тема: ${escape(match.topic)}<br>Косинусное сходство ${match.score.toFixed(3)}, порог ${match.threshold.toFixed(3)}. Модель ${escape(match.engine)}.${words}${note}</li>`;
  }
  return `<li>${name}по словам<br>${hits}<br>${match.mode === 'all' ? 'Все слова' : 'Любое слово'} · совпало ${match.hit_count} из ${match.term_count}. ${escape(match.engine)}.</li>`;
}

function articleCard(item) {
  return `<article class="card panel">
    <div class="meta"><span>${escape(item.source)}</span><time datetime="${escape(item.published)}">${escape(when(item.published))}</time></div>
    <h2>${escape(item.title)}</h2>
    ${item.body ? `<p>${escape(item.body.length > 420 ? `${item.body.slice(0, 420)}…` : item.body)}</p>` : ''}
    <div class="row">${item.matches.map(match => `<span class="badge ${match.kind}">${escape(match.title)}</span>`).join('')}</div>
    <details class="explain" data-article="${item.id}"><summary>Почему показана</summary><ul>${item.matches.map(match => explain(match)).join('')}</ul></details>
    ${item.link ? `<a class="link" href="${escape(item.link)}" target="_blank" rel="noopener noreferrer">Читать в источнике ↗</a>` : ''}
  </article>`;
}

function feedEmpty(feed, sources, {sourceId, articleId, ruleId}) {
  if (!feed.active_rules) {
    return '<div class="empty panel"><h2>Лента пока пуста</h2><p>Добавьте параметр новостей, чтобы настроить подборку из подписок.</p><button class="secondary" data-view="rules">Открыть параметры новостей</button></div>';
  }
  if (articleId && !feed.scanned) {
    return '<div class="empty panel"><h2>Статья недоступна в этой ленте</h2></div>';
  }
  if (!feed.scanned) {
    const hasError = sources.some(source => source.error);
    const message = hasError ? 'Проверьте адрес RSS и повторите загрузку в разделе «Источники».' : 'Добавьте RSS с публикациями или напишите статью в тестовый канал.';
    return `<div class="empty panel"><h2>${sourceId ? 'В источнике пока нет новостей' : 'В подписках пока нет новостей'}</h2><p>${message}</p><div class="row"><button class="secondary" data-view="sources">Открыть источники</button><button class="secondary" data-view="test">Тестовый канал</button></div></div>`;
  }
  if (feed.active_topics === feed.active_rules && feed.semantic === 'loading') {
    return '<div class="empty panel" role="status"><h2>Семантическая модель загружается</h2><p>Лента обновится автоматически, когда модель будет готова.</p></div>';
  }
  if (feed.active_topics === feed.active_rules && feed.semantic === 'unavailable') {
    return '<div class="empty panel"><h2>Семантическая модель недоступна</h2><p>Подбор новостей по словам работает без модели.</p><button class="secondary" data-view="rules">Открыть параметры новостей</button></div>';
  }
  return `<div class="empty panel"><h2>${ruleId ? 'По этому параметру пока нет новостей' : 'По текущим параметрам пока нет новостей'}</h2><p>Приложение проверило ${feed.scanned} статей.</p><div class="row"><button class="secondary" data-view="sources">Посмотреть заголовки</button><button class="secondary" data-view="rules">Открыть параметры новостей</button></div></div>`;
}

function updateFeedSelect(select, items, selected) {
  const options = items.map(({id, title}) => [String(id), title]);
  const existing = Array.from(select.options).slice(1).map(option => [option.value, option.textContent]);
  if (JSON.stringify(existing) !== JSON.stringify(options)) {
    select.replaceChildren(select.options[0], ...options.map(([id, title]) => new Option(title, id)));
  }
  select.value = selected === null ? '' : String(selected);
}

async function renderFeed(ticket, polling = false) {
  if (polling && feedRequest === ticket) return;
  feedRequest = ticket;
  const selection = feedSelection;
  const {sourceId, ruleId, articleId} = selection;
  try {
    const params = new URLSearchParams();
    if (sourceId) params.set('source_id', sourceId);
    if (ruleId) params.set('rule_id', ruleId);
    if (articleId) params.set('article_id', articleId);
    const [feed, subscriptions] = await Promise.all([api(params.size ? `feed?${params}` : 'feed'), api('sources')]);
    if (ticket !== epoch || view !== 'feed') return;
    updateFeedSelect(feedRule, feed.rules, ruleId);
    updateFeedSelect(feedSource, subscriptions, sourceId);
    feedControls.hidden = false;
    const sources = sourceId ? subscriptions.filter(source => source.id === sourceId) : subscriptions;
    const snapshot = JSON.stringify([feed, sources.map(({id, title, error}) => [id, title, error])]);
    if (snapshot === lastFeed) return;
    const firstRender = !lastFeed;
    lastFeed = snapshot;
    const opened = new Set([...content.querySelectorAll('details[open]')].map(node => node.dataset.article));
    const status = {ready: 'Готова', loading: 'Загружается', unavailable: 'Недоступна'}[feed.semantic];
    const items = feed.articles.map(articleCard).join('');
    const failedSource = sources.find(source => source.error);
    content.innerHTML = `<div class="layout"><div class="stack">${items || feedEmpty(feed, sources, selection)}</div>
      <aside class="panel summary"><span class="live">Автообновление</span><h2>Лента сейчас</h2>
        ${articleId ? `<button class="secondary" data-action="source-feed" data-id="${sourceId}">Весь канал</button>` : ''}
        <dl><div><dt>Источники</dt><dd>${sources.length}</dd></div><div><dt>Параметры новостей</dt><dd>${feed.active_rules}</dd></div><div><dt>В ленте</dt><dd>${feed.articles.length}</dd></div></dl>
        <small>Семантическая модель: ${status}</small>
        ${failedSource ? `<button class="secondary" data-action="source-error" data-id="${failedSource.id}">Посмотреть ошибки подключения</button>` : ''}
      </aside></div>`;
    content.querySelectorAll('details').forEach(node => {
      node.open = opened.has(node.dataset.article) || (firstRender && Number(node.dataset.article) === articleId);
    });
  } catch (error) {
    if (ticket === epoch && error.status === 404 && (sourceId || ruleId)) {
      notify(error.message);
      return showView('feed');
    }
    throw error;
  } finally {
    if (feedRequest === ticket) feedRequest = null;
  }
}

async function renderRules(ticket) {
  const list = await api('rules');
  if (ticket !== epoch) return;
  ruleRows = list;
  const cards = list.map(rule => `<article class="panel card">
    <div class="row"><span class="badge ${rule.kind}">${ruleKinds[rule.kind]}</span><span class="badge ${rule.enabled ? '' : 'off'}">${rule.enabled ? 'Используется в ленте' : 'На паузе'}</span></div>
    <h2>${escape(rule.title)}</h2><p>${escape(rule.kind === 'keyword' ? rule.terms.join(', ') : rule.topic)}</p>
    <small>${rule.kind === 'hybrid' ? `Слова (${rule.mode === 'all' ? 'все' : 'любое'}): ${escape(rule.terms.join(', '))} · ` : ''}${rule.kind === 'keyword' ? (rule.mode === 'all' ? 'Совпадают все' : 'Совпадает любое') : `Порог ${rule.threshold.toFixed(2)}`}${rule.exclude_topic ? ` · похожая тема для исключения: ${escape(rule.exclude_topic)}` : ''}${rule.excludes.length ? ` · исключить слова: ${escape(rule.excludes.join(', '))}` : ''}</small>
    <div class="row"><button class="secondary" data-action="edit-rule" data-id="${rule.id}">Изменить</button><button class="secondary" data-action="toggle-rule" data-id="${rule.id}">${rule.enabled ? 'Поставить на паузу' : 'Использовать в ленте'}</button><button class="danger" data-action="delete-rule" data-id="${rule.id}">Удалить</button></div>
  </article>`).join('');
  content.innerHTML = `<div class="stack">${cards || '<div class="panel empty"><h2>Пока нет параметров новостей</h2><p>Попробуйте готовый пример.</p><div class="row"><button class="secondary" data-action="example-keyword">По словам</button><button class="secondary" data-action="example-semantic">По смыслу</button></div></div>'}</div>`;
}

function sourceStatus(source) {
  if (source.error) return ['Ошибка загрузки', 'error'];
  if (source.entries === 0) return ['Канал пуст', 'off'];
  if (source.entries > 0) return ['Загружен', ''];
  if (source.kind === 'personal' && !source.articles) return ['Пока нет публикаций', 'off'];
  return [source.checked ? 'Проверен' : 'Ожидает проверки', 'off'];
}

function sourceCard(source, active) {
  const [status, style] = sourceStatus(source);
  const count = source.error || source.entries === null ? `В архиве: ${source.articles}` : `Записей в RSS: ${source.entries}`;
  const titles = source.preview.map(item => `<li>${item.link ? `<a class="link" href="${escape(item.link)}" target="_blank" rel="noopener noreferrer">${escape(item.title)}</a>` : escape(item.title)}</li>`).join('');
  return `<article class="panel card source-card" id="source-${source.id}" tabindex="-1">
    <div class="row between"><span class="badge ${style}">${status}</span><small>${count}</small></div>
    <h2>${escape(source.title)}</h2>${source.url ? `<p class="source-url">${escape(source.url)}</p>` : ''}
    ${source.error ? `<p class="error">${escape(source.error)}</p>` : ''}
    ${titles ? `<details class="explain" ${active ? 'open' : ''}><summary>${source.error || source.entries === 0 ? 'Последние сохранённые заголовки' : 'Последние заголовки'}</summary><ul class="source-titles">${titles}</ul></details>` : ''}
    <div class="row between source-detail"><small>${source.succeeded ? `Последняя успешная проверка ${escape(when(source.succeeded))}` : ''}</small><div class="row"><button class="secondary" data-action="source-feed" data-id="${source.id}">Показать в ленте</button>${source.kind === 'external' ? `<button class="secondary" data-action="refresh-source" data-id="${source.id}">Проверить</button>` : ''}<button class="danger" data-action="remove-source" data-id="${source.id}">Отписаться</button></div></div>
  </article>`;
}

async function renderSources(ticket, focusSource) {
  const sources = await api('sources?preview=true');
  if (ticket !== epoch) return;
  const list = sources.map(source => sourceCard(source, source.id === focusSource)).join('');
  content.innerHTML = `<div class="layout"><div class="stack">${list || '<div class="panel empty"><h2>Нет подписок</h2><p>Добавьте RSS-канал по ссылке.</p></div>'}</div>
  <div class="panel section-panel source-form-panel"><h2>Добавить подписку</h2><form id="source-form"><label>Ссылка на RSS или Atom<input name="url" type="url" placeholder="https://example.org/rss.xml" maxlength="2048" required></label><p class="error" role="alert" hidden></p><button class="primary">Подписаться</button></form><button class="secondary" data-view="feed">Перейти в ленту</button></div></div>`;
  if (focusSource) $(`source-${focusSource}`)?.focus();
}

function notifySource(source) {
  if (source.error) return notify(source.error, true);
  if (source.entries === 0) return notify('Канал подключён. В RSS пока нет записей.');
  notify(`Канал проверен. Записей в RSS: ${source.entries ?? source.articles}.`);
}

function publicationResult(publication) {
  if (!publication) return '';
  const descriptions = {
    matched: 'Статья подходит по параметрам ' + (publication.filters ?? []).map(title => `«${title}»`).join(', ') + '.',
    no_match: 'Статья не подходит по текущим параметрам новостей.',
    no_rules: 'Добавьте параметр новостей, чтобы увидеть статью в ленте.',
    unsubscribed: 'Подпишитесь на тестовый канал, чтобы увидеть его статьи в ленте.',
    not_indexed: 'Лента пока не получила статью из RSS.',
    semantic_loading: 'Семантическая модель загружается. Результат появится в ленте.',
    semantic_unavailable: 'Семантическая модель недоступна. Проверьте статус в ленте.',
  };
  const link = publication.article_id ? `<button class="secondary" data-action="source-feed" data-id="${publication.source_id}" data-article="${publication.article_id}">Открыть в ленте</button>` : '';
  return `<div class="hint publication-result"><p role="status"><strong>Статья опубликована в RSS.</strong><br>${escape(descriptions[publication.result])}</p>${link}</div>`;
}

async function renderTest(ticket, publication) {
  const data = await api('test-channel');
  if (ticket !== epoch) return;
  const posts = data.posts.map(post => `<article class="panel card"><small>${escape(when(post.published))}</small><h3>${escape(post.title)}</h3><p>${escape(post.body)}</p></article>`).join('');
  content.innerHTML = `<div class="layout"><div class="stack"><div class="panel section-panel"><h2>Новая статья</h2><form id="post-form">
    <label>Заголовок<input name="title" minlength="3" maxlength="300" required></label>
    <label>Текст<textarea name="body" rows="6" minlength="3" maxlength="8000" required></textarea></label>
    <p class="error" role="alert" hidden></p><div class="row"><button class="primary">Опубликовать</button><button type="button" class="secondary" data-action="fill-post">Заполнить примером</button></div></form>${publicationResult(publication)}</div>
    ${posts ? `<section class="stack" aria-labelledby="test-publications-title"><h2 id="test-publications-title">Публикации</h2>${posts}</section>` : ''}</div>
    <aside class="panel section-panel"><h2>Адрес RSS</h2><label>Ссылка<input class="rss-url" id="rss-url" value="${escape(data.url)}" readonly></label>
    <div class="row"><button class="secondary" data-action="copy-rss">Скопировать RSS-ссылку</button>
    ${posts && data.subscribed ? `<button class="secondary" data-action="source-feed" data-id="${data.source_id}">К публикациям</button>` : ''}</div>
    ${data.subscribed ? '<small>Канал есть в ваших подписках.</small>' : '<button class="primary" data-action="subscribe-personal">Подписаться на свой RSS</button>'}</aside></div>`;
}

function showFields() {
  const kind = ruleForm.elements.kind.value;
  const keyword = kind !== 'semantic';
  const semantic = kind !== 'keyword';
  $('keyword-fields').hidden = !keyword;
  $('semantic-fields').hidden = !semantic;
  ruleForm.elements.terms.required = keyword;
  ruleForm.elements.topic.required = semantic;
  $('threshold-value').textContent = Number(ruleForm.elements.threshold.value).toFixed(2);
}

function openRule(rule = {}, edit = false) {
  const version = ++dialogVersion;
  editing = edit ? rule : null;
  $('rule-title').textContent = edit ? 'Изменить параметр новостей' : 'Новый параметр новостей';
  ruleForm.reset();
  clearFieldError(ruleForm);
  for (const [field, value] of Object.entries(rule)) {
    const input = ruleForm.elements[field];
    if (!input) continue;
    input.value = Array.isArray(value) ? value.join(', ') : value;
  }
  previewSource.replaceChildren(new Option('Все подписки', ''));
  clearPreview();
  showFields();
  formError($('rule-error'));
  dialog.showModal();
  api('sources').then(sources => {
    if (!dialog.open || version !== dialogVersion) return;
    for (const source of sources) previewSource.add(new Option(source.title, source.id));
  }).catch(() => {});
}

function splitTerms(text) {
  return text.split(/[,;\n]+/).map(term => term.trim()).filter(Boolean);
}

function rulePayload() {
  const fields = ruleForm.elements;
  const kind = fields.kind.value;
  return {title: fields.title.value, kind, terms: kind === 'semantic' ? [] : splitTerms(fields.terms.value),
    excludes: splitTerms(fields.excludes.value), mode: fields.mode.value, topic: kind === 'keyword' ? '' : fields.topic.value,
    exclude_topic: kind === 'keyword' ? '' : fields.exclude_topic.value,
    threshold: Number(fields.threshold.value), enabled: editing?.enabled ?? true};
}

function previewStatus(message, failed = false) {
  const status = $('preview-status');
  status.textContent = message;
  status.hidden = !message;
  status.classList.toggle('error', failed);
}

function clearPreview(message = '') {
  previewVersion++;
  previewButton.disabled = false;
  $('preview-results').replaceChildren();
  previewStatus(message);
}

function rejectionReason({reason, evidence}) {
  if (reason === 'excluded_words') {
    return `<li>Найдены исключения: ${evidence.hits.map(hit => `«${escape(hit.text)}»`).join(', ')}.</li>`;
  }
  if (reason === 'missing_words') {
    const missing = evidence.missing.map(term => `«${escape(term)}»`).join(', ');
    return `<li>Совпало ${evidence.hit_count} из ${evidence.term_count}. Не найдены ${missing}.</li>`;
  }
  const scores = `Сходство ${evidence.score.toFixed(3)}, порог ${evidence.threshold.toFixed(3)}.`;
  if (reason === 'excluded_topic') {
    return `<li>${scores} Тема «${escape(evidence.exclusion.topic)}» ближе (${evidence.exclusion.score.toFixed(3)}).</li>`;
  }
  return `<li>${scores} Сходство ниже порога.</li>`;
}

function previewGroup(title, articles) {
  if (!articles.length) return '';
  return `<div class="preview-group"><h4>${title}</h4>${articles.map(item => `<article class="preview-item"><strong>${escape(item.title)}</strong><small>${escape(item.source)}</small><ul>${item.reason ? rejectionReason(item) : explain(item.evidence, false)}</ul></article>`).join('')}</div>`;
}

previewButton.addEventListener('click', async () => {
  const payload = rulePayload();
  clearPreview();
  clearFieldError(ruleForm);
  const version = previewVersion;
  previewButton.disabled = true;
  previewStatus('Проверяем последние новости…');
  try {
    const result = await api('rules/preview', 'POST', {...payload, title: 'Предпросмотр', source_id: Number(previewSource.value) || null});
    if (!dialog.open || version !== previewVersion) return;
    if (payload.kind !== 'keyword' && result.semantic !== 'ready') {
      previewStatus(result.semantic === 'loading' ? 'Модель ещё загружается. Повторите проверку чуть позже.' : 'Семантическая модель недоступна.');
    } else if (!result.checked) {
      previewStatus('Пока нет статей для проверки. Добавьте RSS или опубликуйте статью в тестовом канале.');
    } else {
      previewStatus(`Проверено ${result.checked} · Подошло ${result.matched}`);
      $('preview-results').innerHTML = previewGroup('Примеры совпадений', result.accepted) + previewGroup('Примеры отсеянных новостей', result.rejected);
    }
  } catch (error) {
    if (dialog.open && version === previewVersion) {
      if (error.field) {
        previewStatus('');
        showFormError(ruleForm, $('rule-error'), error);
      } else previewStatus(error.message, true);
    }
  } finally {
    if (version === previewVersion) previewButton.disabled = false;
  }
});

$('auth-form').addEventListener('submit', event => {
  event.preventDefault();
  busy($('auth-submit'), async () => {
    formError($('auth-error'));
    try { session(await api(authMode, 'POST', Object.fromEntries(new FormData(event.target)))); }
    catch (error) { formError($('auth-error'), error); }
  });
});

$('logout').addEventListener('click', event => busy(event.currentTarget, async () => {
  await api('logout', 'POST');
  session(null);
  showAuth('login');
}));

feedControls.addEventListener('change', async () => {
  const ticket = ++epoch;
  feedSelection = {ruleId: Number(feedRule.value) || null, sourceId: Number(feedSource.value) || null, articleId: null};
  lastFeed = '';
  content.setAttribute('aria-busy', 'true');
  try { await renderFeed(ticket); }
  catch (error) { if (ticket === epoch) notify(error.message, true); }
  finally { if (ticket === epoch) content.removeAttribute('aria-busy'); }
});

ruleForm.addEventListener('input', event => {
  showFields();
  clearFieldError(ruleForm);
  formError($('rule-error'));
  if (event.target.name !== 'title' && $('preview-status').textContent) {
    clearPreview('Настройки изменились. Проверьте параметр снова.');
  }
});
ruleForm.addEventListener('submit', event => {
  event.preventDefault();
  busy(ruleForm.querySelector('[type=submit]'), async () => {
    try {
      await api(editing ? `rules/${editing.id}` : 'rules', editing ? 'PUT' : 'POST', rulePayload());
      dialog.close();
      notify('Параметр новостей сохранён.');
      await showView(view, view === 'feed' ? feedSelection : {});
    } catch (error) { showFormError(ruleForm, $('rule-error'), error); }
  });
});

dialog.querySelectorAll('.close').forEach(button => button.addEventListener('click', () => dialog.close()));

content.addEventListener('submit', event => {
  const form = event.target;
  if (!['source-form', 'post-form'].includes(form.id)) return;
  event.preventDefault();
  const button = form.querySelector('button.primary');
  busy(button, async () => {
    const post = form.id === 'post-form';
    const ticket = epoch;
    const errorBox = form.querySelector('.error');
    formError(errorBox);
    clearFieldError(form);
    if (!post) button.textContent = 'Проверяем канал…';
    try {
      const result = await api(post ? 'test-channel/posts' : 'sources', 'POST', Object.fromEntries(new FormData(form)));
      if (ticket !== epoch) return;
      if (post) await showView('test', {publication: result});
      else {
        notifySource(result);
        await showView('sources', {sourceId: result.id});
      }
    } catch (error) { showFormError(form, errorBox, error); }
    finally { if (!post) button.textContent = 'Подписаться'; }
  });
});

document.addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button) return;
  if (button.dataset.auth) showAuth(button.dataset.auth);
  if (button.dataset.view) showView(button.dataset.view);
  const {action, id} = button.dataset;
  if (!action) return;
  const rule = ruleRows.find(row => row.id === Number(id));
  if (action === 'new-rule') return openRule();
  if (action === 'example-keyword') return openRule(examples.keyword);
  if (action === 'example-semantic') return openRule(examples.semantic);
  if (action === 'edit-rule' && rule) return openRule(rule, true);
  if (action === 'source-feed') {
    return showView('feed', {sourceId: Number(id), articleId: Number(button.dataset.article) || null});
  }
  if (action === 'source-error') return showView('sources', {sourceId: Number(id)});
  if (action === 'fill-post') {
    $('post-form').elements.title.value = 'Велосипедисты получили новую дорожку';
    $('post-form').elements.body.value = 'У парка открыли безопасный веломаршрут. Он соединяет набережную и жилой квартал.';
    return;
  }
  busy(button, async () => {
    const ticket = epoch;
    if (action === 'toggle-rule' && rule) await api(`rules/${id}`, 'PUT', {...rule, enabled: !rule.enabled});
    if (action === 'delete-rule') {
      if (!confirm('Удалить этот параметр новостей?')) return;
      await api(`rules/${id}`, 'DELETE');
    }
    if (action === 'remove-source') await api(`sources/${id}`, 'DELETE');
    if (action === 'refresh-source') {
      const source = await api(`sources/${id}/refresh`, 'POST');
      if (ticket !== epoch) return;
      notifySource(source);
      return showView('sources', {sourceId: source.id});
    }
    if (action === 'refresh') {
      if (view === 'feed' && feedSelection.sourceId) {
        const source = await api(`sources/${feedSelection.sourceId}/refresh`, 'POST');
        if (ticket === epoch) notifySource(source);
      } else {
        await api('refresh', 'POST');
        if (ticket === epoch) notify('Проверка подключения завершена.');
      }
    }
    if (action === 'subscribe-personal') await api('sources', 'POST', {url: $('rss-url').value});
    if (action === 'copy-rss') {
      const input = $('rss-url');
      try {
        await navigator.clipboard.writeText(input.value);
        notify('Ссылка скопирована.');
      } catch {
        input.focus();
        input.select();
        notify('Ссылка выделена. Скопируйте её.');
      }
      return;
    }
    if (ticket === epoch) await showView(view, view === 'feed' ? feedSelection : {});
  });
});

setInterval(() => {
  if (user && view === 'feed' && document.visibilityState === 'visible') renderFeed(epoch, true).catch(() => {});
}, 5000);
api('me').then(session).catch(() => session(null));

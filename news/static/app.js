const $ = id => document.getElementById(id);
const content = $('content');
const dialog = $('rule-dialog');
const ruleForm = $('rule-form');
let user = null;
let view = 'feed';
let authMode = 'register';
let editing = null;
let ruleRows = [];
let epoch = 0;
let feedBusy = false;
let lastFeed = '';
let noticeTimer;

const pages = {
  feed: ['Ваша подборка', 'Лента', 'Новости из подписок, которые прошли ваши фильтры.'],
  rules: ['Настройки ленты', 'Фильтры', 'Выберите слова или опишите тему своими словами.'],
  sources: ['Настройки ленты', 'Источники', 'Добавьте RSS или Atom. Новости проверяются автоматически.'],
  test: ['Проверка фильтров', 'Тестовый канал', 'Опубликуйте статью в своём RSS и проверьте, как её обработает лента.'],
};

const examples = {
  keyword: {title: 'Городской транспорт', kind: 'keyword', terms: ['велосипед', 'веломаршрут'], mode: 'any'},
  semantic: {title: 'ИИ в медицине', kind: 'semantic', topic: 'Искусственный интеллект для диагностики болезней по медицинским снимкам', threshold: .82},
};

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
    const message = typeof data.detail === 'string' ? data.detail : 'Проверьте заполнение полей и попробуйте ещё раз.';
    throw new Error(message);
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

async function showView(name) {
  if (!user || !pages[name]) return;
  const ticket = ++epoch;
  view = name;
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
    feed: '<div class="row"><button class="secondary" data-action="refresh">Обновить</button><button class="primary" data-action="new-rule">Добавить фильтр</button></div>',
    rules: '<button class="primary" data-action="new-rule">Добавить фильтр</button>',
    sources: '<button class="secondary" data-action="refresh">Проверить источники</button>',
    test: '',
  };
  $('page-actions').innerHTML = actions[name];
  content.innerHTML = '<div class="panel muted" role="status">Загрузка…</div>';
  try {
    if (name === 'feed') await renderFeed(ticket);
    if (name === 'rules') await renderRules(ticket);
    if (name === 'sources') await renderSources(ticket);
    if (name === 'test') await renderTest(ticket);
  } catch (error) {
    if (ticket === epoch) content.innerHTML = `<div class="panel error" role="alert">${escape(error.message)}</div>`;
  }
}

function explain(match) {
  if (match.kind === 'semantic') {
    return `<li><strong>${escape(match.title)}</strong> · по смыслу<br>Тема: ${escape(match.topic)}<br>Косинусное сходство ${match.score.toFixed(3)}, порог ${match.threshold.toFixed(3)}. Модель ${escape(match.engine)}.</li>`;
  }
  const hits = match.hits.map(hit => `«${escape(hit.text)}» (${hit.field === 'title' ? 'заголовок' : 'описание'})`).join(', ');
  return `<li><strong>${escape(match.title)}</strong> · по словам<br>${hits}<br>${match.mode === 'all' ? 'Все слова' : 'Любое слово'} · совпало ${match.hit_count} из ${match.term_count}. ${escape(match.engine)}.</li>`;
}

function articleCard(item) {
  return `<article class="card panel">
    <div class="meta"><span>${escape(item.source)}</span><time datetime="${escape(item.published)}">${escape(when(item.published))}</time></div>
    <h2>${escape(item.title)}</h2>
    ${item.body ? `<p>${escape(item.body.length > 420 ? `${item.body.slice(0, 420)}…` : item.body)}</p>` : ''}
    <div class="row">${item.matches.map(match => `<span class="badge ${match.kind}">${escape(match.title)}</span>`).join('')}</div>
    <details class="explain" data-article="${item.id}"><summary>Почему показана</summary><ul>${item.matches.map(explain).join('')}</ul></details>
    ${item.link ? `<a class="link" href="${escape(item.link)}" target="_blank" rel="noopener noreferrer">Читать в источнике ↗</a>` : ''}
  </article>`;
}

async function renderFeed(ticket, polling = false) {
  if (polling && feedBusy) return;
  feedBusy = true;
  try {
    const [feed, sources] = await Promise.all([api('feed'), api('sources')]);
    if (ticket !== epoch || view !== 'feed') return;
    const snapshot = JSON.stringify([feed, sources.map(({id, error}) => [id, error])]);
    if (snapshot === lastFeed) return;
    lastFeed = snapshot;
    const opened = new Set([...content.querySelectorAll('details[open]')].map(node => node.dataset.article));
    const status = {ready: 'Готова', loading: 'Загружается', unavailable: 'Недоступна'}[feed.semantic];
    const items = feed.articles.map(articleCard).join('');
    const empty = feed.active_rules ? `<div class="empty panel"><h2>Пока нет совпадений</h2><p>Проверьте подписки или измените фильтр. Свою статью можно опубликовать через тестовый канал.</p><button class="secondary" data-view="test">Тестовый канал</button></div>`
      : `<div class="empty panel"><h2>Добавьте первый фильтр</h2><p>Для быстрой проверки уже подключены учебная лента и ваш тестовый канал. Попробуйте готовый фильтр или создайте свой.</p><div class="row"><button class="secondary" data-action="example-keyword">Пример по словам</button><button class="secondary" data-action="example-semantic">Пример по смыслу</button></div></div>`;
    content.innerHTML = `<div class="layout"><div class="stack">${items || empty}</div>
      <aside class="panel summary"><span class="live">Автообновление</span><h2>Настройки ленты</h2>
        <dl><div><dt>Источники</dt><dd>${sources.length}</dd></div><div><dt>Фильтры</dt><dd>${feed.active_rules}</dd></div><div><dt>В ленте</dt><dd>${feed.articles.length}</dd></div></dl>
        <small>Семантическая модель: ${status}</small>
        ${sources.some(source => source.error) ? '<button class="secondary" data-view="sources">Проверить ошибки источников</button>' : ''}
      </aside></div>`;
    content.querySelectorAll('details').forEach(node => { node.open = opened.has(node.dataset.article); });
  } finally { feedBusy = false; }
}

async function renderRules(ticket) {
  const list = await api('rules');
  if (ticket !== epoch) return;
  ruleRows = list;
  const cards = list.map(rule => `<article class="panel card">
    <div class="row"><span class="badge ${rule.kind}">${rule.kind === 'keyword' ? 'По словам' : 'По смыслу'}</span>${rule.enabled ? '' : '<span class="badge off">Отключён</span>'}</div>
    <h2>${escape(rule.title)}</h2><p>${escape(rule.kind === 'keyword' ? rule.terms.join(', ') : rule.topic)}</p>
    <small>${rule.kind === 'keyword' ? (rule.mode === 'all' ? 'Совпадают все' : 'Совпадает любое') : `Порог ${rule.threshold.toFixed(2)}`}${rule.excludes.length ? ` · исключения: ${escape(rule.excludes.join(', '))}` : ''}</small>
    <div class="row"><button class="secondary" data-action="edit-rule" data-id="${rule.id}">Изменить</button><button class="secondary" data-action="toggle-rule" data-id="${rule.id}">${rule.enabled ? 'Отключить' : 'Включить'}</button><button class="danger" data-action="delete-rule" data-id="${rule.id}">Удалить</button></div>
  </article>`).join('');
  content.innerHTML = `<div class="stack">${cards || '<div class="panel empty"><h2>Пока нет фильтров</h2><p>Попробуйте готовый пример.</p><div class="row"><button class="secondary" data-action="example-keyword">По словам</button><button class="secondary" data-action="example-semantic">По смыслу</button></div></div>'}</div>`;
}

async function renderSources(ticket) {
  const sources = await api('sources');
  if (ticket !== epoch) return;
  content.innerHTML = `<div class="layout"><div class="stack">${sources.map(source => `<article class="panel card">
    <div class="row between"><span class="badge${source.error ? ' error' : ''}">${source.error ? 'Ошибка загрузки' : source.kind === 'external' ? 'Подписка' : source.kind === 'personal' ? 'Ваш RSS' : 'Учебный канал'}</span><small>${source.articles} в архиве</small></div>
    <h2>${escape(source.title)}</h2>${source.url ? `<p class="source-url">${escape(source.url)}</p>` : ''}
    ${source.error ? `<p class="error">${escape(source.error)}</p>` : ''}
    <div class="row between source-detail"><small>${source.checked ? `Проверено ${escape(when(source.checked))}` : 'Ожидает проверки'}</small><button class="danger" data-action="remove-source" data-id="${source.id}">Отписаться</button></div>
  </article>`).join('') || '<div class="panel empty"><h2>Нет подписок</h2><p>Добавьте RSS-канал по ссылке.</p></div>'}</div>
  <div class="panel section-panel"><h2>Добавить подписку</h2><form id="source-form"><label>Ссылка на RSS<input name="url" type="url" placeholder="https://example.org/rss.xml" maxlength="2048" required></label><p class="error" role="alert" hidden></p><button class="primary">Подписаться</button></form></div></div>`;
}

async function renderTest(ticket) {
  const data = await api('test-channel');
  if (ticket !== epoch) return;
  content.innerHTML = `<div class="layout"><div class="stack"><div class="panel section-panel"><h2>Новая статья</h2><form id="post-form">
    <label>Заголовок<input name="title" minlength="3" maxlength="300" required></label>
    <label>Текст<textarea name="body" rows="6" minlength="3" maxlength="8000" required></textarea></label>
    <p class="error" role="alert" hidden></p><div class="row"><button class="primary">Опубликовать</button><button type="button" class="secondary" data-action="fill-post">Заполнить примером</button></div></form></div>
    ${data.posts.map(post => `<article class="panel card"><small>${escape(when(post.published))}</small><h3>${escape(post.title)}</h3><p>${escape(post.body)}</p></article>`).join('')}</div>
    <aside class="panel section-panel"><h2>Адрес RSS</h2><label>Ссылка<input class="rss-url" id="rss-url" value="${escape(data.url)}" readonly></label>
    <div class="row"><button class="secondary" data-action="copy-rss">Копировать</button><a class="link" href="${escape(data.url)}" target="_blank" rel="noopener">Открыть RSS ↗</a></div>
    ${data.subscribed ? '<small>Канал есть в ваших подписках.</small>' : '<button class="primary" data-action="subscribe-personal">Подписаться на свой RSS</button>'}</aside></div>`;
}

function showFields() {
  const semantic = ruleForm.elements.kind.value === 'semantic';
  $('keyword-fields').hidden = semantic;
  $('semantic-fields').hidden = !semantic;
  ruleForm.elements.terms.required = !semantic;
  ruleForm.elements.topic.required = semantic;
  $('threshold-value').textContent = Number(ruleForm.elements.threshold.value).toFixed(2);
}

function openRule(rule = {}, edit = false) {
  editing = edit ? rule.id : null;
  $('rule-title').textContent = edit ? 'Изменить фильтр' : 'Новый фильтр';
  ruleForm.reset();
  for (const [field, value] of Object.entries(rule)) {
    const input = ruleForm.elements[field];
    if (!input) continue;
    if (field === 'enabled') input.checked = value;
    else input.value = Array.isArray(value) ? value.join(', ') : value;
  }
  showFields();
  formError($('rule-error'));
  dialog.showModal();
}

function splitTerms(text) {
  return text.split(/[,;\n]+/).map(term => term.trim()).filter(Boolean);
}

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

ruleForm.addEventListener('input', showFields);
ruleForm.addEventListener('submit', event => {
  event.preventDefault();
  busy(ruleForm.querySelector('[type=submit]'), async () => {
    const fields = ruleForm.elements;
    const payload = {title: fields.title.value, kind: fields.kind.value, terms: splitTerms(fields.terms.value),
      excludes: splitTerms(fields.excludes.value), mode: fields.mode.value, topic: fields.topic.value,
      threshold: Number(fields.threshold.value), enabled: fields.enabled.checked};
    try {
      await api(editing ? `rules/${editing}` : 'rules', editing ? 'PUT' : 'POST', payload);
      dialog.close();
      notify('Фильтр сохранён.');
      await showView(view);
    } catch (error) { formError($('rule-error'), error); }
  });
});

dialog.querySelectorAll('.close').forEach(button => button.addEventListener('click', () => dialog.close()));

content.addEventListener('submit', event => {
  const form = event.target;
  if (!['source-form', 'post-form'].includes(form.id)) return;
  event.preventDefault();
  busy(form.querySelector('button.primary'), async () => {
    const post = form.id === 'post-form';
    const errorBox = form.querySelector('.error');
    formError(errorBox);
    try {
      const result = await api(post ? 'test-channel/posts' : 'sources', 'POST', Object.fromEntries(new FormData(form)));
      notify(post ? 'Статья опубликована в RSS.' : result.error ? result.error : 'Подписка добавлена.', !!result.error);
      await showView(post ? 'test' : 'sources');
    } catch (error) { formError(errorBox, error); }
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
  if (action === 'fill-post') {
    $('post-form').elements.title.value = 'Велосипедисты получили новую дорожку';
    $('post-form').elements.body.value = 'У парка открыли безопасный веломаршрут. Он соединяет набережную и жилой квартал.';
    return;
  }
  busy(button, async () => {
    if (action === 'toggle-rule' && rule) await api(`rules/${id}`, 'PUT', {...rule, enabled: !rule.enabled});
    if (action === 'delete-rule') {
      if (!confirm('Удалить этот фильтр?')) return;
      await api(`rules/${id}`, 'DELETE');
    }
    if (action === 'remove-source') await api(`sources/${id}`, 'DELETE');
    if (action === 'refresh') { await api('refresh', 'POST'); notify('Источники проверены.'); }
    if (action === 'subscribe-personal') await api('sources', 'POST', {url: $('rss-url').value});
    if (action === 'copy-rss') {
      if (navigator.clipboard) {
        await navigator.clipboard.writeText($('rss-url').value);
        notify('Ссылка скопирована.');
      } else {
        $('rss-url').select();
        notify('Ссылка выделена. Скопируйте её.');
      }
      return;
    }
    await showView(view);
  });
});

setInterval(() => {
  if (user && view === 'feed' && document.visibilityState === 'visible') renderFeed(epoch, true).catch(() => {});
}, 5000);
api('me').then(session).catch(() => session(null));
